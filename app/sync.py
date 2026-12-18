import hashlib
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from . import config, db, diag, enablebanking, notion, email_notify, licence, crypto, simplefin

logger = logging.getLogger(__name__)

_sync_lock = threading.Lock()
# Counts for the Diagnostics "Done" line: transactions the banks sent, and how many were new.
_stats = {"fetched": 0, "new": 0}
# A bank can correct a booking's date after we stored it. The fingerprint holds
# the date, so the corrected booking looks new. A stored booking up to this many
# days away is taken as the same one when nothing else in the fetch explains it,
# and every sync re-checks this many days so the correction is seen.
REDATE_WINDOW_DAYS = 3
_TRIGGERS = {"scheduled": "schedule", "manual": "manual", "catch-up": "catch-up after a restart",
             "post-auth": "after connecting a bank"}

def _is_booked_status(status: str) -> bool:
    return (status or "").upper() in {"BOOK", "BOOKED"}

def _scoped_tx_id(account_uid: str, tx: dict) -> str:
    return f"{account_uid}:{_get_tx_id(tx)}"

def run(trigger: str = "unknown"):
    """
    Main sync orchestrator. Called by the scheduler daily.
    Uses a lock to prevent duplicate concurrent syncs (e.g. catch-up + post-auth
    sync both firing at the same time, which wastes Enable Banking API calls).
    Returns (success: bool, tx_count: int, message: str)
    """
    if not _sync_lock.acquire(blocking=False):
        logger.info("Sync already in progress, skipping duplicate run. (trigger=%s)", trigger)
        return True, 0, "Skipped (already running)"
    try:
        return _run_impl(trigger)
    finally:
        _sync_lock.release()


def _run_impl(trigger: str):
    """Internal sync implementation — callers must hold _sync_lock."""
    logger.info("Starting sync run... (trigger=%s)", trigger)
    started = time.monotonic()
    _stats.update(fetched=0, new=0)
    notion.reset_counts()
    diag.note("sync", f"Started ({_TRIGGERS.get(trigger, trigger)})")

    # 1. Licence check
    result = licence.validate()
    if not result["valid"]:
        msg = result["error"] if result.get("offline_expired") else f"License invalid: {result['error']}"
        logger.error(msg)
        diag.note("sync", "Stopped: the license isn't valid" if not result.get("offline_expired")
                  else "Stopped: the license server hasn't been reached for 30 days", error=True)
        db.log_sync("failure", message=msg)
        email_notify.send_failure(msg)
        return False, 0, msg

    # 2. Load all connected bank accounts
    all_tokens = db.get_all_tokens()
    if not all_tokens:
        msg = "No bank connection found. Please connect your bank."
        logger.error(msg)
        diag.note("sync", "Stopped: no bank connected", error=True)
        db.log_sync("failure", message=msg)
        email_notify.send_failure(msg)
        return False, 0, msg

    seat_result = licence.sync_bank_seats(all_tokens)
    if not seat_result.get("ok"):
        if seat_result.get("network"):
            logger.warning("Bank seat verification skipped: %s", seat_result.get("error"))
        else:
            msg = seat_result.get("error") or "Bank account limit reached for this license."
            logger.error(msg)
            diag.note("sync", "Stopped: the license's bank account limit is reached", error=True)
            db.set_setting("license_bank_limit_error", msg)
            db.log_sync("failure", message=msg)
            email_notify.send_failure(msg)
            return False, 0, msg
    else:
        db.set_setting("license_bank_limit_error", "")

    # 2b. Ensure the Notion database has every column Klartion writes
    try:
        schema_error = notion.ensure_schema()
    except Exception as e:
        schema_error = ""
        # A signed-in token Notion no longer accepts gets one forced renewal.
        from . import notion_auth
        if getattr(e, "code", "") == "unauthorized" and notion_auth.refresh(force=True):
            try:
                schema_error = notion.ensure_schema()
            except Exception as e2:
                logger.warning("Could not check Notion columns: %s", e2)
        else:
            logger.warning("Could not check Notion columns: %s", e)
    if schema_error:
        logger.warning("Notion schema: %s", schema_error)

    # 2c. Learn category rules from Notion (user's manual edits)
    try:
        learned_rules = notion.fetch_category_rules()
        if learned_rules:
            db.save_category_rules(learned_rules)
    except Exception as e:
        logger.warning("Could not refresh category rules: %s", e)
    category_rules = db.get_category_rules()

    total_written = 0
    errors = []
    balance_lines = []
    failed_accounts = 0

    sf_data = _prefetch_simplefin_data(all_tokens) if any(t.get("provider") == "simplefin" for t in all_tokens) else {}

    # Stripe payouts go last: a deposit the banks just sent takes its Stripe row
    # over first, so what's left to plan is what is still on its way.
    payout_tokens = [t for t in all_tokens if t.get("sync_mode") == "payouts"]
    bank_tokens = [t for t in all_tokens if t.get("sync_mode") != "payouts"]
    for i, tokens in enumerate(bank_tokens):
        if i > 0:
            time.sleep(2)
        sync_mode = tokens.get("sync_mode")
        provider = tokens.get("provider")
        if sync_mode == "balance":
            success, count, label = _sync_balance_token(tokens)
            if success:
                total_written += count
                balance_lines.append(label)
            else:
                errors.append(label)
                failed_accounts += 1
            continue
        if provider == "simplefin":
            written, token_errors, token_balance_lines = _sync_simplefin_token(tokens, category_rules, sf_data)
        else:
            written, token_errors, token_balance_lines = _sync_enablebanking_token(tokens, category_rules)
        total_written += written
        errors.extend(token_errors)
        balance_lines.extend(token_balance_lines)
        if token_errors:
            failed_accounts += 1

    for tokens in payout_tokens:
        success, count, message = _sync_payouts_token(tokens, category_rules)
        total_written += count
        if not success:
            errors.append(message)
            failed_accounts += 1

    # 11. Log and notify
    if errors:
        msg = f"{total_written} transactions written. Errors: {'; '.join(errors)}"
        db.log_sync("partial" if total_written > 0 else "failure", tx_count=total_written, message=msg)
        if total_written > 0:
            email_notify.send_partial(total_written, balance_lines, errors)
        else:
            email_notify.send_failure(msg, errors=errors)
    else:
        db.log_sync("success", tx_count=total_written)
        email_notify.send_success(total_written, balance_lines=balance_lines)

    logger.info("Sync complete. %d transactions written.", total_written)
    _note_done(len(all_tokens), failed_accounts, total_written, time.monotonic() - started)

    # 12. Check for updates silently
    try:
        _check_for_update()
    except Exception as e:
        diag.note("update", f"Check failed ({diag.error_name(e)})")

    return len(errors) == 0, total_written, "OK"


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def _note_done(accounts, failed, written, seconds):
    """The Diagnostics lines that close a sync: counts and time, nothing else."""
    try:
        seconds = int(round(seconds))
        db.set_setting("diag_last_sync_seconds", str(seconds))
        matched = max(0, _stats["fetched"] - _stats["new"])
        counts = f"{_plural(accounts, 'account', 'accounts')}, {written} new, {matched} matched, {seconds} s"
        if failed:
            diag.note("sync", f"Finished with problems: {failed} of {counts.split(',', 1)[0]} failed,"
                              f"{counts.split(',', 1)[1]}", error=True)
        else:
            diag.note("sync", f"Done: {counts}")
        added, updated, failed_writes = notion.counts()
        if added or updated or failed_writes:
            line = f"Added {_plural(added, 'page', 'pages')}, updated {updated}"
            diag.note("notion", line + (f", {failed_writes} failed" if failed_writes else ""),
                      error=bool(failed_writes))
    except Exception:
        pass


def _sync_balance_token(tokens: dict):
    """
    Sync a balance-only provider token. Fetches the portfolio value,
    archives the previous Notion row for this provider, and creates a
    new row with today's balance. This keeps one row per provider in the
    Notion database representing the current portfolio value.
    Returns (success: bool, tx_count: int, label: str).
    """
    from .providers import get_provider, PROVIDERS
    provider_name = tokens.get("provider", "")
    bank_label = tokens.get("bank_name", provider_name)
    token_id = tokens["id"]

    if provider_name not in PROVIDERS:
        return False, 0, f"{bank_label}: Unknown provider '{provider_name}'"

    try:
        provider = get_provider(provider_name)
    except Exception as e:
        return False, 0, f"{bank_label}: {e}"

    try:
        credentials = crypto.decrypt_credentials(tokens.get("provider_credentials", ""))
    except Exception as e:
        logger.error("Failed to decrypt credentials for %s: %s", bank_label, e)
        return False, 0, f"{bank_label}: Could not decrypt credentials"

    try:
        balance = provider.get_balance(credentials)
        currency = provider.get_currency(credentials)
    except Exception as e:
        logger.error("Failed to fetch balance from %s: %s", bank_label, e)
        return False, 0, f"{bank_label}: {e}"

    balance_float = float(balance)
    logger.info("%s balance: %s %s", bank_label, balance_float, currency)

    # Archive the previous balance row in Notion for this provider
    tx_id_prefix = f"provider:{provider_name}:"
    known = db.get_known_tx_ids(tx_id_prefix=tx_id_prefix)
    for old_tx_id in known:
        conn = db.get_conn()
        row = conn.execute(
            "SELECT notion_page_id FROM transactions WHERE tx_id = ?", (old_tx_id,)
        ).fetchone()
        conn.close()
        if row and row["notion_page_id"]:
            try:
                from notion_client import Client
                client = Client(auth=config.NOTION_API_KEY)
                client.pages.update(page_id=row["notion_page_id"], archived=True)
            except Exception as e:
                logger.warning("Could not archive old balance page %s: %s", row["notion_page_id"], e)
        conn = db.get_conn()
        conn.execute("DELETE FROM transactions WHERE tx_id = ?", (old_tx_id,))
        conn.commit()
        conn.close()

    # Write a single row to Notion with the current portfolio value
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tx_id = f"provider:{provider_name}:{today}"
    tx_count = 0
    if balance_float != 0:
        tx = {
            "tx_id": tx_id,
            "date": today,
            "amount": balance_float,
            "currency": currency,
            "merchant": provider.display_name,
            "category": "Investment",
            "reference": f"{provider.display_name} portfolio value",
            "direction": "in",
            "status": "Cleared",
            "bank_name": provider.display_name,
            "balance": balance_float,
        }
        try:
            notion_page_id = notion.write_transaction(tx)
            db.upsert_transaction(tx_id=tx_id, notion_page_id=notion_page_id, status="cleared")
            tx_count = 1
        except Exception as e:
            logger.error("Failed to write balance to Notion for %s: %s", bank_label, e)
            return False, 0, f"{bank_label}: Failed to write to Notion: {e}"

    db.update_token_fields(token_id, last_balance=str(balance_float), last_balance_currency=currency)
    db.update_token_fields(token_id, last_sync_at=datetime.now(timezone.utc).isoformat())

    label = f"{bank_label}: {balance_float:,.2f} {currency}"
    logger.info("Synced %s", label)
    return True, tx_count, label


def _sync_enablebanking_token(tokens: dict, category_rules: dict) -> tuple[int, list, list]:
    """Sync one Enable Banking token (one row per linked account).
    Returns (written, errors, balance_lines)."""
    written = 0
    errors: list = []
    balance_lines: list = []

    bank_label = f"{tokens.get('bank_name', 'Unknown')} ({tokens.get('bank_country', '')})"
    token_id = tokens["id"]
    session_id = tokens["session_id"]
    account_uid = tokens.get("access_token")

    if tokens.get("expires_at"):
        try:
            expires = datetime.fromisoformat(tokens["expires_at"].replace("Z", "+00:00"))
            days_left = max(0, (expires - datetime.now(timezone.utc)).days)
            if days_left <= 14:
                email_notify.send_token_expiry_warning(tokens.get("bank_name", "your bank"), days_left)
        except Exception:
            pass

    if not account_uid:
        errors.append(f"{bank_label}: No account UID found")
        return written, errors, balance_lines

    last_sync_at = tokens.get("last_sync_at")
    start_sync_date = tokens.get("start_sync_date") or db.get_setting("start_sync_date")
    if last_sync_at:
        parsed_last_sync = datetime.fromisoformat(last_sync_at.replace("Z", "+00:00") if "Z" in last_sync_at else last_sync_at)
        date_from = (parsed_last_sync - timedelta(days=REDATE_WINDOW_DAYS)).strftime("%Y-%m-%d")
        if start_sync_date and start_sync_date[:10] > date_from:
            date_from = start_sync_date[:10]
    elif start_sync_date:
        date_from = start_sync_date
    else:
        date_from = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    date_to = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    logger.info("Syncing %s: %s to %s", bank_label, date_from, date_to)
    session_state = enablebanking.get_session_status(session_id)
    logger.info("EB session probe %s: %s", bank_label, session_state)
    # Log time since authorization — key diagnostic for Comdirect failures
    auth_time_str = session_state.get("authorized") or ""
    if auth_time_str:
        try:
            auth_dt = datetime.fromisoformat(auth_time_str.replace("Z", "+00:00"))
            secs_since_auth = int((datetime.now(timezone.utc) - auth_dt).total_seconds())
            logger.info("Time since authorization: %ds (%dm %ds)", secs_since_auth, secs_since_auth // 60, secs_since_auth % 60)
        except Exception:
            pass

    try:
        all_transactions = enablebanking.get_transactions(session_id, account_uid, date_from, date_to)
    except Exception as e:
        import re
        err = re.sub(r" for url: https?://\S+", "", str(e))
        errors.append(f"{bank_label}: {err}")
        logger.error("Failed to fetch transactions for %s: %s", bank_label, err)
        diag.note("bank", f"{diag.bank_label(tokens)}: could not get transactions ({diag.error_name(e)})", error=True)
        return written, errors, balance_lines

    logger.info("Fetched %d transactions from %s", len(all_transactions), bank_label)
    _stats["fetched"] += len(all_transactions)

    tx_prefix = f"{account_uid}:"
    known_ids = db.get_known_tx_ids(tx_id_prefix=tx_prefix)
    # Re-authorization gives a new account_uid, which changes the scoped prefix.
    # Also check raw tx_ids across all EB transactions so previously-synced
    # transactions aren't re-imported as duplicates.
    all_known = db.get_known_tx_ids()
    # The comparison pool must NOT reach across banks: two banks can carry
    # genuinely distinct transactions with the same date, amount and merchant
    # (two Netflix subscriptions, say), and matching them would silently drop
    # real data. Compare only against this bank's own accounts — which is what
    # makes a bank like Novo Banco, that returns the same feed on every card,
    # collapse to one row — plus any account UID no token owns any more, left
    # behind when this bank was re-authorised under a new UID.
    eb_tokens = [
        t for t in db.get_all_tokens()
        if t.get("provider") != "simplefin" and t.get("sync_mode") != "balance"
    ]
    live_uids = {t.get("access_token") for t in eb_tokens if t.get("access_token")}
    same_bank_uids = {
        t.get("access_token") for t in eb_tokens
        if t.get("access_token") and _bank_key(t) == _bank_key(tokens)
    }
    known_raw_tx_ids = set()
    stored_by_raw = {}
    for kid in all_known:
        if kid.startswith(("simplefin:", "provider:")):
            continue
        colon = kid.find(":")
        if colon <= 0:
            continue
        owner, raw = kid[:colon], kid[colon + 1:]
        if owner in same_bank_uids or owner not in live_uids:
            known_raw_tx_ids.add(raw)
            stored_by_raw.setdefault(raw, []).append(kid)

    def _already_known(t: dict) -> bool:
        # Primary key is the content fingerprint (stable across pending->booked
        # and across re-auth). Legacy keys are still checked so transactions
        # imported before this change are not re-imported as duplicates.
        canonical = _canonical_tx_id(t)
        legacy = _get_tx_id(t)
        return (
            f"{account_uid}:{canonical}" in known_ids
            or canonical in known_raw_tx_ids
            or f"{account_uid}:{legacy}" in known_ids
            or legacy in known_raw_tx_ids
        )

    new_transactions = [t for t in all_transactions if not _already_known(t)]
    new_transactions = _move_redated_bookings(account_uid, all_transactions, new_transactions,
                                              stored_by_raw, bank_label)
    if tokens.get("skip_pending"):
        before = len(new_transactions)
        new_transactions = [t for t in new_transactions if _is_booked_status(t.get("status"))]
        if before != len(new_transactions):
            logger.info("Skipped %d pending transactions (skip_pending enabled)", before - len(new_transactions))
    logger.info("%d new transactions after deduplication", len(new_transactions))
    _stats["new"] += len(new_transactions)
    diag.detail("bank", f"{diag.bank_label(tokens)}: {len(all_transactions)} from the bank, {len(new_transactions)} new")

    _reconcile_pending(account_uid, all_transactions)

    current_balance = None
    current_balance_currency = None
    try:
        balances = enablebanking.get_balances(session_id, account_uid)
        current_balance, current_balance_currency = _extract_balance(balances)
        if current_balance is not None:
            db.update_token_fields(token_id, last_balance=str(current_balance), last_balance_currency=current_balance_currency)
            balance_lines.append(f"{tokens.get('bank_name', 'Unknown')}: {current_balance:,.2f} {current_balance_currency}")
            logger.info("Balance for %s: %s %s", bank_label, current_balance, current_balance_currency)
    except Exception as e:
        logger.warning("Could not fetch balance for %s: %s", bank_label, e)

    for tx in _stripe_first(new_transactions, _counterparty_name):
        try:
            normalised = _normalise(tx, category_rules=category_rules)
            if not normalised["date"]:
                logger.warning(
                    "Skipping transaction with no date (likely an unposted card pre-authorisation): %s",
                    _get_tx_id(tx),
                )
                continue
            normalised["bank_name"] = tokens.get("bank_name", "")
            if current_balance is not None:
                normalised["balance"] = current_balance
            notion_page_id = (_claim_payout_row(token_id, normalised)
                              or notion.write_transaction(normalised))
            db.upsert_transaction(
                tx_id=_scoped_canonical_tx_id(account_uid, tx),
                notion_page_id=notion_page_id,
                status=normalised["status"].lower(),
            )
            written += 1
        except Exception as e:
            logger.error("Failed to write transaction %s: %s", _get_tx_id(tx), e)

    db.update_token_fields(token_id, last_sync_at=datetime.now(timezone.utc).isoformat())
    logger.info("Synced %d transactions from %s", written, bank_label)
    diag.detail("notion", f"{diag.bank_label(tokens)}: {_plural(written, 'page', 'pages')} added")

    return written, errors, balance_lines


# ---------------------------------------------------------------------------
# Stripe payouts
# ---------------------------------------------------------------------------
# A Stripe connection adds what Stripe is paying out to Notion ahead of the
# bank, as pages for the bank it pays into. When that bank sends the deposit,
# the deposit takes the same page over (_claim_payout_row) instead of adding a
# second one. payout_rows remembers each page until then.

PAYOUT_STATUS = {"payout": "Expected", "estimate": "Estimate"}
PAYOUT_NOTE_PREFIXES = ("Stripe payout on its way", "Stripe estimate:")
PAYOUT_MERCHANT = "Stripe"
# A deposit this many days from a row's date, of exactly its amount, takes it over.
PAYOUT_MATCH_DAYS = 3
# How far apart a reused page may be: an estimate turning into its payout.
PAYOUT_REUSE_DAYS = 4
# A row no deposit took over (its bank isn't synced, say) stops being looked
# after this long after its day; the page stays in Notion as it is.
PAYOUT_FORGET_DAYS = 30


def _stripe_first(transactions, describe):
    """Deposits that say Stripe first, so they take a Stripe row before an
    unrelated credit of the same amount could."""
    return sorted(transactions, key=lambda t: 0 if "stripe" in (describe(t) or "").lower() else 1)


def _cents(amount) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal(1)))


def _day(value):
    return datetime.strptime(value[:10], "%Y-%m-%d").date()


def _claim_payout_row(landing_token_id, tx: dict):
    """Let a bank deposit take over the Stripe row waiting for it.

    tx is a normalised bank transaction about to be written. When it is money
    in, in the row's currency, of exactly the row's amount and within
    PAYOUT_MATCH_DAYS of its date, the Stripe page is updated in place (bank
    date, status, wording in Reference and Transaction ID; Merchant stays
    Stripe and the Category stays as it is) and its id returned. None otherwise.
    """
    if tx.get("direction") != "in" or not tx.get("date"):
        return None
    stripe_ids = {t["id"] for t in db.get_all_tokens()
                  if t.get("sync_mode") == "payouts" and t.get("target_token_id") == landing_token_id}
    if not stripe_ids:
        return None
    try:
        day, cents = _day(tx["date"]), _cents(tx.get("amount", 0))
    except (ValueError, InvalidOperation):
        return None
    currency = (tx.get("currency") or "").upper()
    candidates = []
    for row in db.get_payout_rows():
        if row["token_id"] not in stripe_ids or row["done"] or not row["notion_page_id"]:
            continue
        if (row["currency"] or "").upper() != currency or _cents(row["amount"]) != cents:
            continue
        distance = abs((_day(row["date"]) - day).days)
        if distance <= PAYOUT_MATCH_DAYS:
            candidates.append((distance, row))
    for _, row in sorted(candidates, key=lambda c: c[0]):
        try:
            if notion.page_is_live(row["notion_page_id"]):
                return _take_over(row, tx)
        except Exception as e:
            # Never at the deposit's cost: it is written as its own page instead.
            logger.warning("Could not take over Stripe row %s: %s", row["key"], diag.error_name(e))
            return None
        # Deleted in Notion: that row is done, try the next one.
        db.save_payout_row(row["token_id"], row["key"], row["notion_page_id"], row["date"],
                           row["amount"], row["currency"], done=True)
    return None


def _take_over(row, tx):
    wording = tx.get("merchant") or ""
    if tx.get("reference") and tx["reference"] != wording:
        wording = f"{wording} · {tx['reference']}" if wording else tx["reference"]
    props = {
        "Date": {"date": {"start": tx["date"]}},
        "Status": {"select": {"name": tx.get("status", "Cleared")}},
        "Reference": {"rich_text": [{"text": {"content": wording[:1900]}}]},
        "Transaction ID": {"rich_text": [{"text": {"content": tx.get("tx_id", "")}}]},
        "Bank": {"rich_text": [{"text": {"content": tx.get("bank_name", "")}}]},
    }
    if tx.get("balance") is not None:
        props["Balance"] = {"number": tx["balance"]}
    notion.update_page(row["notion_page_id"], props)
    db.save_payout_row(row["token_id"], row["key"], row["notion_page_id"], tx["date"],
                       row["amount"], row["currency"], done=True)
    logger.info("A deposit took over Stripe row %s", row["key"])
    return row["notion_page_id"]


def _payout_props(u, bank_name):
    return {
        "Date": {"date": {"start": u["date"].isoformat()}},
        "Amount": {"number": float(u["amount"])},
        "Status": {"select": {"name": PAYOUT_STATUS[u["kind"]]}},
        "Reference": {"rich_text": [{"text": {"content": u["note"]}}]},
        "Transaction ID": {"rich_text": [{"text": {"content": u["key"] if u["kind"] == "payout" else ""}}]},
        "Bank": {"rich_text": [{"text": {"content": bank_name}}]},
    }


def _page_text(page, column):
    prop = (page or {}).get("properties", {}).get(column) or {}
    parts = prop.get("rich_text") or prop.get("title") or []
    return "".join((p.get("plain_text") or (p.get("text") or {}).get("content") or "") for p in parts)


def _already_in_notion(u, own_pages, any_merchant):
    """A page for this money that Klartion did not add as a Stripe row: the bank
    deposit synced before Stripe was connected, or one typed by hand."""
    lo = (u["date"] - timedelta(days=PAYOUT_MATCH_DAYS)).isoformat()
    hi = (u["date"] + timedelta(days=PAYOUT_MATCH_DAYS)).isoformat()
    for page in notion.find_money_in(float(u["amount"]), lo, hi):
        if page.get("id") in own_pages:
            continue
        if (page.get("properties", {}).get("Direction", {}).get("select") or {}).get("name") == "out":
            continue
        if any_merchant or "stripe" in _page_text(page, "Merchant").lower():
            return page
    return None


def _apply_payout_rows(token_id, bank_name, upcoming, today, category):
    """Make one Stripe connection's Notion pages match what Stripe says is coming.

    Rows a deposit took over, or that were deleted in Notion, are done and
    never touched again. Returns (added, changed, removed).
    """
    rows = {r["key"]: r for r in db.get_payout_rows(token_id)}
    pages = {}
    for key, row in rows.items():
        if row["done"]:
            continue
        page = notion.page_is_live(row["notion_page_id"]) if row["notion_page_id"] else None
        if not page:
            row["done"] = 1
            db.save_payout_row(token_id, key, row["notion_page_id"], row["date"], row["amount"],
                               row["currency"], done=True)
        else:
            pages[key] = page if isinstance(page, dict) else {}
    own_pages = {r["notion_page_id"] for r in rows.values() if r["notion_page_id"]}
    # Pages that already stand for a payout. An estimate a deposit took over
    # does not yet: banks sync first, so the deposit can arrive before Stripe is
    # seen to have made the payout, and that payout must find its page.
    paid_out = {r["notion_page_id"] for k, r in rows.items()
                if r["notion_page_id"] and not (k.startswith("est:") and r["done"])}

    added = changed = removed = 0
    wanted = {u["key"]: u for u in upcoming if u["kind"] != "gone"}
    gone = {u["key"] for u in upcoming if u["kind"] == "gone"}
    # Rows whose entry vanished: an estimate that became a payout, or moved day.
    spare = [k for k, r in rows.items()
             if not r["done"] and k not in wanted and (k.startswith("est:") or k in gone)]

    for key, u in sorted(wanted.items(), key=lambda kv: kv[1]["date"]):
        row = rows.get(key)
        if row and row["done"]:
            continue
        page_id = row["notion_page_id"] if row else None
        page = pages.get(key)
        reused = None
        if page_id is None and spare:
            near = min(spare, key=lambda k: abs((_day(rows[k]["date"]) - u["date"]).days))
            if abs((_day(rows[near]["date"]) - u["date"]).days) <= PAYOUT_REUSE_DAYS:
                spare.remove(near)
                reused = near
                page_id, page = rows[near]["notion_page_id"], pages.get(near)
                row = {"date": None, "amount": None, "currency": None}
        if page_id is None:
            is_payout = u["kind"] == "payout"
            match = _already_in_notion(u, paid_out if is_payout else own_pages, any_merchant=is_payout)
            if match is not None:
                own_pages.add(match["id"])
                paid_out.add(match["id"])
                db.save_payout_row(token_id, key, match["id"], u["date"].isoformat(), u["amount"],
                                   u["currency"], done=True)
                continue
            page_id = notion.write_transaction({
                "tx_id": key if u["kind"] == "payout" else "",
                "date": u["date"].isoformat(),
                "amount": float(u["amount"]),
                "currency": u["currency"],
                "merchant": PAYOUT_MERCHANT,
                "category": category,
                "reference": u["note"],
                "direction": "in",
                "status": PAYOUT_STATUS[u["kind"]],
                "bank_name": bank_name,
            })
            # Saved straight away: Notion has no transactions, and a page made
            # but not remembered would get a twin on the next sync.
            db.save_payout_row(token_id, key, page_id, u["date"].isoformat(), u["amount"], u["currency"])
            own_pages.add(page_id)
            paid_out.add(page_id)
            added += 1
            continue
        reference = _page_text(page, "Reference")
        theirs = bool(reference) and not reference.startswith(PAYOUT_NOTE_PREFIXES)
        same = (not reused and row.get("date") == u["date"].isoformat()
                and row.get("amount") is not None and _cents(row["amount"]) == _cents(u["amount"])
                and (theirs or reference == u["note"]))
        if not same:
            props = _payout_props(u, bank_name)
            if theirs:
                props.pop("Reference")  # the person wrote their own
            notion.update_page(page_id, props)
            changed += 1
        db.save_payout_row(token_id, key, page_id, u["date"].isoformat(), u["amount"], u["currency"])
        if reused:
            db.delete_payout_row(token_id, reused)
            rows.pop(reused)

    # What's left: estimates that came to nothing (a refund) and payouts that
    # failed or were canceled. Payouts merely too old to be read stay.
    for key in spare:
        notion.archive_page(rows[key]["notion_page_id"])
        db.delete_payout_row(token_id, key)
        rows.pop(key)
        removed += 1

    # A payout that has arrived but that no deposit took over (the deposit was
    # further off than the match allows, or came in two parts): when the bank's
    # own page for it is there, this row would count the money twice.
    for row in db.get_payout_rows(token_id):
        key = row["key"]
        if row["done"] or key in wanted or key.startswith("est:") or not row["notion_page_id"]:
            continue
        if _day(row["date"]) >= today:
            continue
        u = {"amount": Decimal(row["amount"]), "date": _day(row["date"])}
        deposit = _already_in_notion(u, paid_out, any_merchant=True)
        if deposit is not None:
            paid_out.add(deposit["id"])
            notion.archive_page(row["notion_page_id"])
            db.save_payout_row(token_id, key, deposit["id"], row["date"], row["amount"],
                               row["currency"], done=True)
            removed += 1

    cutoff = (today - timedelta(days=PAYOUT_FORGET_DAYS)).isoformat()
    for row in db.get_payout_rows(token_id):
        if (row["date"] or "") < cutoff:
            db.delete_payout_row(token_id, row["key"])
    return added, changed, removed


def remove_payout_rows(token_id) -> int:
    """Take a Stripe connection's rows that no deposit took over out of Notion.

    For Disconnect, and before pointing it at another bank: left behind they
    would be money that never comes. Rows a deposit took over stay, and so does
    a row whose Reference the person rewrote. Returns how many were removed.
    """
    removed = 0
    for row in db.get_payout_rows(token_id):
        if row["done"] or not row["notion_page_id"]:
            continue
        try:
            page = notion.page_is_live(row["notion_page_id"])
            if page and _page_text(page, "Reference").startswith(PAYOUT_NOTE_PREFIXES):
                notion.archive_page(row["notion_page_id"])
                removed += 1
        except Exception as e:
            logger.warning("Could not remove Stripe row %s: %s", row["key"], diag.error_name(e))
    for row in db.get_payout_rows(token_id):
        db.delete_payout_row(token_id, row["key"])
    return removed


def _sync_payouts_token(tokens: dict, category_rules: dict):
    """Add what Stripe is paying out to Notion, for the bank it pays into.
    Returns (success, pages added or changed, message)."""
    from .providers import get_provider

    token_id = tokens["id"]
    label = tokens.get("bank_name") or "Stripe"
    target = db.get_token_by_id(tokens.get("target_token_id")) if tokens.get("target_token_id") else None
    if not target or target.get("sync_mode") in ("balance", "payouts"):
        msg = (f"{label}: the bank Stripe pays into isn't connected any more. "
               "Choose another one on the Bank page.")
        diag.note("bank", "Stripe: the bank it pays into isn't connected", error=True)
        return False, 0, msg
    provider = get_provider(tokens.get("provider") or "stripe")
    try:
        credentials = crypto.decrypt_credentials(tokens.get("provider_credentials", ""))
    except Exception as e:
        logger.error("Failed to decrypt credentials for %s: %s", label, e)
        return False, 0, f"{label}: Could not decrypt credentials"
    try:
        upcoming = provider.upcoming(credentials)
    except Exception as e:
        logger.error("Could not read payouts from %s: %s", label, diag.redact_basic(str(e)))
        diag.note("bank", f"Stripe: payouts not read ({diag.error_name(e)})", error=True)
        return False, 0, f"{label}: Could not read payouts from Stripe: {diag.redact_basic(str(e))}"
    diag.note("bank", f"Stripe: {sum(u['kind'] == 'payout' for u in upcoming)} payouts, "
                      f"{sum(u['kind'] == 'estimate' for u in upcoming)} estimates")
    today = datetime.now(timezone.utc).date()
    category = (category_rules or {}).get(PAYOUT_MERCHANT, "Uncategorised")
    try:
        added, changed, removed = _apply_payout_rows(token_id, target.get("bank_name", ""),
                                                     upcoming, today, category)
    except Exception as e:
        logger.error("Could not write Stripe payouts to Notion: %s", e)
        diag.note("notion", f"Stripe: could not write payouts ({diag.error_name(e)})", error=True)
        return False, 0, f"{label}: Could not write to Notion: {e}"
    db.update_token_fields(token_id, last_sync_at=datetime.now(timezone.utc).isoformat())
    logger.info("Stripe payouts: %d added, %d changed, %d removed", added, changed, removed)
    diag.note("notion", f"Stripe: {added} added, {changed} changed, {removed} removed")
    _stats["new"] += added
    return True, added + changed, "OK"


def _simplefin_access_url_hash(access_url: str) -> str:
    return hashlib.sha256(access_url.encode()).hexdigest()[:16]


def _simplefin_decrypt_access_url(token: dict) -> str:
    creds = crypto.decrypt_credentials(token.get("provider_credentials") or "")
    return creds.get("access_url", "") if isinstance(creds, dict) else ""


def _simplefin_token_date_from(token: dict) -> datetime:
    """Compute the date_from cutoff for a SimpleFIN token using the same
    rules as EB: last_sync_at - 2 days, else start_sync_date, else 30 days ago."""
    last_sync_at = token.get("last_sync_at")
    if last_sync_at:
        parsed = datetime.fromisoformat(last_sync_at.replace("Z", "+00:00") if "Z" in last_sync_at else last_sync_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed - timedelta(days=2)
    start_sync_date = token.get("start_sync_date") or db.get_setting("start_sync_date")
    if start_sync_date:
        try:
            return datetime.strptime(start_sync_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return datetime.now(timezone.utc) - timedelta(days=30)


def _prefetch_simplefin_data(all_tokens: list) -> dict:
    """For each unique SimpleFIN access URL, make one fetch_accounts_chunked
    call covering the widest date range any sibling token needs. Returns
    {url_hash: {ok: bool, account_set?: dict, error?: str, msg?: str}}."""
    groups: dict = {}
    for token in all_tokens:
        if token.get("provider") != "simplefin":
            continue
        try:
            access_url = _simplefin_decrypt_access_url(token)
        except Exception as e:
            logger.error("SimpleFIN prefetch: could not decrypt token %s: %s", token.get("id"), e)
            continue
        if not access_url:
            continue
        url_hash = _simplefin_access_url_hash(access_url)
        groups.setdefault(url_hash, {"access_url": access_url, "tokens": []})
        groups[url_hash]["tokens"].append(token)

    results: dict = {}
    for url_hash, group in groups.items():
        access_url = group["access_url"]
        tokens_in_group = group["tokens"]
        earliest_from = min(_simplefin_token_date_from(t) for t in tokens_in_group)
        # Push end-date 7 days into the future. Some institutions (Capital One,
        # Chase) post pre-authorization transactions with a `posted` timestamp
        # in the future; a "now" cutoff would skip them on the day they're
        # authorized and have to wait for them to drift back below now.
        date_to_dt = datetime.now(timezone.utc) + timedelta(days=7)
        try:
            account_set = simplefin.fetch_accounts_chunked(
                access_url,
                start_epoch=int(earliest_from.timestamp()),
                end_epoch=int(date_to_dt.timestamp()),
            )
            results[url_hash] = {"ok": True, "account_set": account_set}
        except simplefin.SimpleFinSubscriptionLapsed as e:
            diag.note("bank", "SimpleFIN: subscription not active (HTTP 402)", error=True)
            db.set_setting("simplefin_subscription_lapsed", "1")
            results[url_hash] = {"ok": False, "error": "subscription_lapsed", "msg": str(e)}
        except simplefin.SimpleFinAccessRevoked as e:
            diag.note("bank", "SimpleFIN: access revoked (HTTP 403)", error=True)
            # When a shared access URL is revoked, EVERY sibling token is
            # affected. Persist the full set as a comma-separated list so
            # the UI badges all of them, not just the last one written.
            existing = (db.get_setting("simplefin_access_revoked") or "").strip()
            revoked_ids = {x for x in existing.split(",") if x}
            for t in tokens_in_group:
                revoked_ids.add(str(t["id"]))
            db.set_setting("simplefin_access_revoked", ",".join(sorted(revoked_ids)))
            results[url_hash] = {"ok": False, "error": "access_revoked", "msg": str(e)}
        except Exception as e:
            # Scrub defensively in case any non-SimpleFinError escape ever
            # carries an embedded access URL through str(e).
            safe_msg = simplefin.strip_credentials(str(e))
            logger.error("SimpleFIN prefetch failed for %s: %s", url_hash, safe_msg)
            diag.note("bank", f"SimpleFIN: could not get accounts ({diag.error_name(e)})", error=True)
            results[url_hash] = {"ok": False, "error": "other", "msg": safe_msg}
    if groups and len(results) == len(groups) and all(r.get("ok") for r in results.values()):
        db.set_setting("simplefin_subscription_lapsed", "")
    return results


def _reconcile_pending_simplefin(prefix: str, account: dict):
    """SimpleFIN-aware version of _reconcile_pending. The "booked" predicate
    is `pending != True`; tx IDs are namespaced via the supplied prefix."""
    pending = db.get_pending_transactions(tx_id_prefix=prefix)
    if not pending:
        return
    transactions = account.get("transactions", [])
    fetched_ids = {f"{prefix}{t.get('id')}" for t in transactions if t.get("id")}
    booked_ids = {f"{prefix}{t.get('id')}" for t in transactions if t.get("id") and not t.get("pending")}

    for record in pending:
        tx_id = record["tx_id"]
        notion_page_id = record["notion_page_id"]
        if tx_id in booked_ids:
            notion.update_transaction_status(notion_page_id, "Cleared")
            db.upsert_transaction(tx_id, notion_page_id, "cleared")
            logger.info("Marked transaction %s as Cleared", tx_id)
        elif tx_id not in fetched_ids:
            notion.update_transaction_status(notion_page_id, "Cancelled")
            db.upsert_transaction(tx_id, notion_page_id, "cancelled")
            logger.info("Marked transaction %s as Cancelled", tx_id)


def _sync_simplefin_token(tokens: dict, category_rules: dict, sf_data: dict) -> tuple[int, list, list]:
    """Sync one SimpleFIN account token. Pulls its account+transactions from
    the pre-fetched sf_data dict (one /accounts call per access URL per run)."""
    written = 0
    errors: list = []
    balance_lines: list = []

    bank_label = tokens.get("bank_name", "Unknown")
    token_id = tokens["id"]
    account_id = (tokens.get("provider_account_id") or "").strip()

    if not account_id:
        errors.append(f"{bank_label}: SimpleFIN account ID missing.")
        return written, errors, balance_lines

    try:
        access_url = _simplefin_decrypt_access_url(tokens)
    except Exception as e:
        logger.error("SimpleFIN: failed to decrypt credentials for %s: %s", bank_label, e)
        errors.append(f"{bank_label}: could not decrypt SimpleFIN credentials.")
        return written, errors, balance_lines

    if not access_url:
        errors.append(f"{bank_label}: SimpleFIN access URL missing.")
        return written, errors, balance_lines

    url_hash = _simplefin_access_url_hash(access_url)
    group_result = sf_data.get(url_hash)
    if not group_result:
        errors.append(f"{bank_label}: SimpleFIN data not prefetched.")
        return written, errors, balance_lines

    if not group_result.get("ok"):
        err_kind = group_result.get("error", "other")
        msg = group_result.get("msg", "")
        if err_kind == "subscription_lapsed":
            errors.append(f"{bank_label}: SimpleFIN subscription lapsed. Renew at bridge.simplefin.org.")
        elif err_kind == "access_revoked":
            errors.append(f"{bank_label}: SimpleFIN access revoked. Regenerate a setup token at bridge.simplefin.org.")
        else:
            errors.append(f"{bank_label}: SimpleFIN: {msg}")
        return written, errors, balance_lines

    account_set = group_result["account_set"]
    account = next((a for a in account_set.get("accounts", []) if a.get("id") == account_id), None)
    if account is None:
        errors.append(f"{bank_label}: SimpleFIN account {account_id} not in response.")
        return written, errors, balance_lines

    # Surface errlist entries that mention this account or its connection.
    # The current spec uses dict entries with `code` / `msg` / `account_id` /
    # `conn_id`. The deprecated v1 format uses bare strings ("Connection to X
    # may need attention", "Payment required.") — substring-match those
    # against the bank label so the right account gets the right warning.
    conn_id = account.get("conn_id") or "default"
    for err in account_set.get("errlist", []) or []:
        if isinstance(err, dict):
            if err.get("account_id") == account_id or err.get("conn_id") == conn_id:
                sanitized = (err.get("msg") or err.get("code") or "")[:200]
                if sanitized:
                    errors.append(f"{bank_label}: {sanitized}")
        elif isinstance(err, str):
            lowered = err.lower()
            if (
                bank_label.lower() in lowered
                or "needs attention" in lowered
                or "may need attention" in lowered
            ):
                errors.append(f"{bank_label}: {err.strip()[:200]}")

    stored_namespace_conn_id = (tokens.get("provider_connection_id") or "").strip()
    namespace_conn_id = stored_namespace_conn_id or db.get_simplefin_connection_id_from_transactions(account_id)
    if not namespace_conn_id:
        namespace_conn_id = conn_id
    if namespace_conn_id and not stored_namespace_conn_id:
        db.update_token_fields(token_id, provider_connection_id=namespace_conn_id)
    prefix = f"simplefin:{namespace_conn_id}:{account_id}:"

    # Filter transactions to this token's date range — the prefetch may have
    # used a wider window covering a sibling token's earlier start date.
    # Per spec, `posted` may be 0 for pending transactions; never filter those
    # out by date. Use transacted_at as a fallback when present.
    date_from_dt = _simplefin_token_date_from(tokens)
    date_from_epoch = int(date_from_dt.timestamp())
    raw_transactions = []
    for t in account.get("transactions", []) or []:
        posted = t.get("posted")
        transacted_at = t.get("transacted_at")
        if isinstance(posted, (int, float)) and posted > 0:
            if posted >= date_from_epoch:
                raw_transactions.append(t)
        elif isinstance(transacted_at, (int, float)) and transacted_at > 0:
            if transacted_at >= date_from_epoch:
                raw_transactions.append(t)
        else:
            # No usable timestamp — pending/unknown date. Keep it; downstream
            # dedup by tx id will prevent duplicates on later syncs.
            raw_transactions.append(t)

    logger.info("SimpleFIN %s: %d transactions in window since %s", bank_label, len(raw_transactions), date_from_dt.date())

    known_ids = db.get_known_tx_ids(tx_id_prefix=prefix)
    new_transactions = [
        t for t in raw_transactions
        if t.get("id") and f"{prefix}{t['id']}" not in known_ids
    ]
    if tokens.get("skip_pending"):
        before = len(new_transactions)
        new_transactions = [t for t in new_transactions if not t.get("pending")]
        if before != len(new_transactions):
            logger.info("Skipped %d pending SimpleFIN transactions (skip_pending enabled)", before - len(new_transactions))
    logger.info("%d new SimpleFIN transactions for %s after dedup", len(new_transactions), bank_label)
    _stats["fetched"] += len(raw_transactions)
    _stats["new"] += len(new_transactions)
    diag.detail("bank", f"{diag.bank_label(tokens)}: {len(raw_transactions)} from SimpleFIN, {len(new_transactions)} new")

    _reconcile_pending_simplefin(prefix, account)

    # Balance — skip entirely for custom-currency accounts (URL-style currency
    # like points/miles). They're already filtered at pick time, but be
    # defensive in case one slipped through. Writing a custom-currency balance
    # as if it were USD would mislead users.
    current_balance = None
    raw_currency = account.get("currency") or "USD"
    if raw_currency.startswith("http"):
        logger.info("SimpleFIN %s: skipping balance display for custom-currency account", bank_label)
    else:
        current_balance_currency = raw_currency
        balance_str = account.get("balance")
        if balance_str is not None:
            try:
                current_balance = float(Decimal(str(balance_str)))
                db.update_token_fields(
                    token_id,
                    last_balance=str(current_balance),
                    last_balance_currency=current_balance_currency,
                )
                balance_lines.append(f"{bank_label}: {current_balance:,.2f} {current_balance_currency}")
            except (InvalidOperation, ValueError, TypeError):
                current_balance = None

    for tx in _stripe_first(new_transactions, lambda t: t.get("description") or ""):
        try:
            normalised = _normalise_simplefin(tx, account, category_rules=category_rules)
            normalised["bank_name"] = bank_label
            if current_balance is not None:
                normalised["balance"] = current_balance
            scoped = f"{prefix}{tx['id']}"
            normalised["tx_id"] = scoped
            notion_page_id = (_claim_payout_row(token_id, normalised)
                              or notion.write_transaction(normalised))
            db.upsert_transaction(
                tx_id=scoped,
                notion_page_id=notion_page_id,
                status=normalised["status"].lower(),
            )
            written += 1
        except Exception as e:
            logger.error("Failed to write SimpleFIN tx %s: %s", tx.get("id"), e)

    db.update_token_fields(token_id, last_sync_at=datetime.now(timezone.utc).isoformat())
    logger.info("Synced %d SimpleFIN transactions from %s", written, bank_label)
    diag.detail("notion", f"{diag.bank_label(tokens)}: {_plural(written, 'page', 'pages')} added")

    return written, errors, balance_lines


def _reconcile_pending(account_uid: str, all_transactions: list):
    """
    Check previously imported pending transactions against the new batch.
    Update Notion rows that have been cleared or cancelled.
    """
    pending = db.get_pending_transactions(tx_id_prefix=f"{account_uid}:")
    if not pending:
        return

    # Match pending rows stored under either the new fingerprint key or the
    # legacy id, so reconciliation keeps working across the id-scheme change.
    booked_ids = set()
    fetched_ids = set()
    for t in all_transactions:
        ids = (_scoped_canonical_tx_id(account_uid, t), _scoped_tx_id(account_uid, t))
        fetched_ids.update(ids)
        if _is_booked_status(t.get("status")):
            booked_ids.update(ids)

    for record in pending:
        tx_id          = record["tx_id"]
        notion_page_id = record["notion_page_id"]

        if tx_id in booked_ids:
            # Transaction has settled
            notion.update_transaction_status(notion_page_id, "Cleared")
            db.upsert_transaction(tx_id, notion_page_id, "cleared")
            logger.info("Marked transaction %s as Cleared", tx_id)
        elif tx_id not in fetched_ids:
            # Transaction disappeared (declined/cancelled)
            notion.update_transaction_status(notion_page_id, "Cancelled")
            db.upsert_transaction(tx_id, notion_page_id, "cancelled")
            logger.info("Marked transaction %s as Cancelled", tx_id)


def _get_tx_id(tx: dict) -> str:
    return (
        tx.get("transaction_id")
        or tx.get("entry_reference")
        or tx.get("reference")
        or f"{tx.get('booking_date', '')}-{tx.get('transaction_amount', {}).get('amount', '')}"
    )


def _display_tx_id(tx: dict) -> str:
    """The id shown in Notion's "Transaction ID" column. Use the bank's own
    stable reference when present; otherwise leave it blank rather than
    synthesising a date+amount string, which looked inconsistent to users and
    changed once the transaction booked."""
    return tx.get("transaction_id") or tx.get("entry_reference") or ""


def _tx_date(tx: dict) -> str:
    """When the transaction actually happened. Enable Banking's
    transaction_date is the purchase/operation date; booking_date is when the
    bank posted it (often a day or two later, or effectively 'today' for a
    freshly-posted batch), which is why card transactions were all landing on
    today's date. Prefer the real transaction date, then value, then booking."""
    return tx.get("transaction_date") or tx.get("value_date") or tx.get("booking_date") or ""


def _counterparty_name(tx: dict) -> str:
    """Merchant (for debits) or sender (for credits), with remittance fallback."""
    indicator = tx.get("credit_debit_indicator", "DBIT")
    if indicator == "DBIT":
        party = (tx.get("creditor") or {}).get("name") or tx.get("creditor_name")
    else:
        party = (tx.get("debtor") or {}).get("name") or tx.get("debtor_name")
    return (
        party
        or (tx.get("remittance_information") or [None])[0]
        or tx.get("remittance_information_unstructured")
        or "Unknown"
    )


def _content_fingerprint(tx: dict) -> str:
    """Stable dedup identity that does NOT change between a transaction's
    pending and booked states, nor when the bank omits its reference on some
    fetches. Novo Banco returns the same purchase once with a 12-digit
    reference and once without (falling back to a date+amount id), and the old
    scheme treated those as two different rows — the duplicates users saw.
    Keying on the transaction's own content collapses them to one.

    Trade-off: two genuinely distinct transactions sharing an identical date,
    amount, currency, direction and counterparty hash to the same id and the
    later one is skipped. That is rarer than the old date+amount collision,
    which ignored the counterparty entirely."""
    amount_obj = tx.get("transaction_amount") or {}
    parts = [
        _tx_date(tx),
        str(amount_obj.get("amount", "")),
        (amount_obj.get("currency", "") or "").upper(),
        tx.get("credit_debit_indicator", "") or "",
        _counterparty_name(tx).strip().lower(),
    ]
    return "fp_" + hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:20]


def _fingerprint_on(tx: dict, day: str) -> str:
    """The fingerprint tx would have had if its date were day."""
    return _content_fingerprint({**tx, "transaction_date": day})


def _find_redated_copy(tx, account_uid, fetched_fps, fetch_start, stored_by_raw, claimed):
    """The stored booking a bank-corrected tx used to be, or None.

    Enable Banking passes on corrections: a bank can fix a booking's date after
    the fact (their November 2026 changelog). The fingerprint holds the date,
    so the corrected booking looks new and used to be written to Notion a
    second time. Look for a stored, cleared booking with the same amount,
    currency, direction and counterparty up to REDATE_WINDOW_DAYS away, nearest
    first. Skip a day the fetch did not reach (its booking may just be outside
    the window) or where the fetch still has that booking (it is its own: a
    repeat purchase). Each stored booking is taken once."""
    if not _is_booked_status(tx.get("status")):
        return None
    try:
        day = datetime.strptime(_tx_date(tx)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    for distance in range(1, REDATE_WINDOW_DAYS + 1):
        for sign in (-1, 1):
            other = (day + timedelta(days=sign * distance)).isoformat()
            if fetch_start is None or other < fetch_start:
                continue
            fp = _fingerprint_on(tx, other)
            if fp in fetched_fps:
                continue
            ids = [f"{account_uid}:{fp}"] + [k for k in stored_by_raw.get(fp, [])
                                             if k != f"{account_uid}:{fp}"]
            for kid in ids:
                if kid in claimed:
                    continue
                row = db.get_transaction(kid)
                if row and row.get("status") == "cleared" and row.get("notion_page_id"):
                    return row
    return None


def _move_redated_bookings(account_uid, all_transactions, new_transactions, stored_by_raw, bank_label):
    """Move stored bookings whose date the bank corrected instead of writing
    them again; returns the transactions still new."""
    if not new_transactions:
        return new_transactions
    fetched_fps = {_canonical_tx_id(t) for t in all_transactions}
    days = [_tx_date(t)[:10] for t in all_transactions if _tx_date(t)]
    fetch_start = min(days) if days else None
    claimed = set()
    still_new = []
    for tx in new_transactions:
        row = _find_redated_copy(tx, account_uid, fetched_fps, fetch_start, stored_by_raw, claimed)
        if row is None:
            still_new.append(tx)
            continue
        new_day = _tx_date(tx)[:10]
        try:
            notion.update_page(row["notion_page_id"], {"Date": {"date": {"start": new_day}}})
        except Exception as e:
            logger.warning("%s: could not move a corrected booking to %s: %s", bank_label, new_day, e)
            still_new.append(tx)
            continue
        claimed.add(row["tx_id"])
        db.rekey_transaction(row["tx_id"], _scoped_canonical_tx_id(account_uid, tx))
        logger.info("%s: bank corrected a booking's date to %s; moved the existing page",
                    bank_label, new_day)
    return still_new


def _canonical_tx_id(tx: dict) -> str:
    return _content_fingerprint(tx)


def _bank_key(token: dict) -> str:
    """Group the accounts that belong to the same bank. Per-account names look
    like 'novobanco · Card ····6170', so strip the account label off the end."""
    name = (token.get("bank_name") or "").split(" · ")[0].strip().lower()
    country = (token.get("bank_country") or "").strip().lower()
    return f"{name}|{country}"


def _scoped_canonical_tx_id(account_uid: str, tx: dict) -> str:
    return f"{account_uid}:{_canonical_tx_id(tx)}"


def _normalise(tx: dict, category_rules: dict = None) -> dict:
    """
    Normalise an Enable Banking transaction into Klartion's internal format.
    """
    amount_obj = tx.get("transaction_amount") or {}
    amount     = float(amount_obj.get("amount", 0) or 0)
    currency   = amount_obj.get("currency", "EUR")
    indicator  = tx.get("credit_debit_indicator", "DBIT")
    direction  = "in" if indicator == "CRDT" else "out"
    amount     = abs(amount)

    # Direction: DBIT = debit (money out), CRDT = credit (money in)
    merchant = _counterparty_name(tx)

    reference = tx.get("remittance_information_unstructured") or tx.get("end_to_end_id") or ""
    bank_category = (tx.get("bank_transaction_code") or {}).get("code") or tx.get("proprietary_bank_transaction_code") or ""

    # Smart categorisation: use learned rules from user's Notion edits,
    # fall back to bank code, then "Uncategorised"
    if category_rules and merchant in category_rules:
        category = category_rules[merchant]
    else:
        category = bank_category or "Uncategorised"

    date      = _tx_date(tx)
    status    = "Cleared" if _is_booked_status(tx.get("status")) else "Pending"

    return {
        "tx_id":     _display_tx_id(tx),
        "date":      date,
        "amount":    amount,
        "currency":  currency,
        "merchant":  merchant,
        "category":  category,
        "reference": reference,
        "direction": direction,
        "status":    status,
    }


def _normalise_simplefin(tx: dict, account: dict, category_rules: dict = None) -> dict:
    """Normalise a SimpleFIN transaction into Klartion's internal format.
    Mirrors _normalise() but reads SimpleFIN's signed-string amounts,
    epoch-second posted timestamps, and single description field."""
    amount_str = tx.get("amount", "0")
    try:
        amount_dec = Decimal(amount_str)
    except (InvalidOperation, TypeError, ValueError):
        # Some institutions emit malformed amounts with thousand separators
        # like "1,234.56" — strip and retry once before giving up.
        try:
            amount_dec = Decimal(str(amount_str).replace(",", ""))
        except (InvalidOperation, TypeError, ValueError, AttributeError):
            amount_dec = Decimal(0)
    direction = "in" if amount_dec >= 0 else "out"
    amount = float(abs(amount_dec))

    # Use the account's currency, falling back to USD if absent (Chime is
    # known to emit empty currency). Custom currencies (URL-style) shouldn't
    # reach here — they're filtered at pick time — but be defensive: if a
    # URL slips through, label as USD rather than write a URL into Notion.
    raw_currency = account.get("currency") or "USD"
    currency = "USD" if raw_currency.startswith("http") else raw_currency

    description = (tx.get("description") or "").strip() or "Unknown"
    merchant = description[:200]

    bank_category = ""
    extra = tx.get("extra")
    if isinstance(extra, dict):
        bank_category = extra.get("category") or ""

    if category_rules and merchant in category_rules:
        category = category_rules[merchant]
    else:
        category = bank_category or "Uncategorised"

    # Per spec, `posted` may be 0 for pending transactions. Fall back to
    # `transacted_at` (the actual occurrence time) when posted is missing
    # or zero, so pending transactions still get a meaningful date.
    posted = tx.get("posted")
    transacted_at = tx.get("transacted_at")
    if isinstance(posted, (int, float)) and posted > 0:
        ts = posted
    elif isinstance(transacted_at, (int, float)) and transacted_at > 0:
        ts = transacted_at
    else:
        ts = None
    date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d") if ts is not None else ""

    # Pending detection: if the explicit `pending` field is present (true OR
    # false), trust it. Otherwise fall back to "posted == 0 means pending".
    # Some institutions emit pending=false on cleared transactions while
    # also sending posted=0; treating that as pending would mark legitimately
    # cleared transactions as pending in Notion.
    if "pending" in tx:
        is_pending = bool(tx.get("pending"))
    else:
        is_pending = isinstance(posted, (int, float)) and posted == 0
    status = "Pending" if is_pending else "Cleared"

    return {
        "tx_id":     tx.get("id", ""),
        "date":      date,
        "amount":    amount,
        "currency":  currency,
        "merchant":  merchant,
        "category":  category,
        "reference": "",
        "direction": direction,
        "status":    status,
    }


def _extract_balance(balances: list) -> tuple:
    """
    Pick the most useful balance from the list returned by Enable Banking.
    Prefers closing booked (CLBD), then expected (XPCD), then any available.
    Returns (amount, currency) or (None, None).
    """
    if not balances:
        return None, None
    preferred_types = ["CLBD", "closingBooked", "XPCD", "expected", "ITAV", "interimAvailable"]
    for btype in preferred_types:
        for b in balances:
            if b.get("balance_type") == btype:
                amt = b.get("balance_amount", {})
                return float(amt.get("amount", 0)), amt.get("currency", "EUR")
    # Fallback: first balance
    amt = balances[0].get("balance_amount", {})
    return float(amt.get("amount", 0)), amt.get("currency", "EUR")


def _check_for_update():
    """Check Docker Hub for a newer image and store result in DB."""
    import subprocess, os, requests as _req
    if not os.path.exists("/var/run/docker.sock"):
        return
    repo = "daalves/klartion"
    tag = "latest"
    token_resp = _req.get(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull", timeout=5)
    token = token_resp.json().get("token", "")
    manifest_resp = _req.head(
        f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.docker.distribution.manifest.v2+json"},
        timeout=5
    )
    remote_digest = manifest_resp.headers.get("Docker-Content-Digest", "")
    local_digest = subprocess.run(
        ["docker", "inspect", "--format", "{{index .RepoDigests 0}}", f"{repo}:{tag}"],
        capture_output=True, text=True, timeout=10
    ).stdout.strip()
    local_sha = local_digest.split("@")[-1] if "@" in local_digest else ""
    update_available = remote_digest != local_sha and remote_digest != ""
    db.set_setting("update_available", "1" if update_available else "0")
    diag.detail("update", f"Docker Hub answered HTTP {manifest_resp.status_code}")
    diag.note("update", "Checked: a new version is available" if update_available
              else "Checked: up to date" if remote_digest else "Checked: Docker Hub gave no answer")
    if update_available:
        logger.info("Update available for %s", repo)
