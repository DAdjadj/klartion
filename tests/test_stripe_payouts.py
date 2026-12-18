"""Stripe payouts show in Notion before they reach the bank, and only once.

Klartion adds what Stripe is paying out as Notion pages for the bank Stripe pays
into, dated the day it arrives. When that bank's deposit comes in, it takes the
same page over (app.sync._claim_payout_row), so it is never doubled.

plan_upcoming is checked on Stripe-shaped data; the rest runs the real sync code
against a stand-in Notion and a stand-in bank.

Run from the repo root: python -m unittest discover -s tests
"""
import datetime
import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DB_PATH", tempfile.NamedTemporaryFile(suffix=".db", delete=False).name)

from app import db, diag, notion, sync, enablebanking  # noqa: E402
from app.providers.stripe_payouts import plan_upcoming, StripePayoutsProvider, StripeKeyError  # noqa: E402

db.init()

UTC = datetime.timezone.utc
TODAY = datetime.date(2026, 12, 3)  # a Thursday


def ts(y, m, d):
    return int(datetime.datetime(y, m, d, tzinfo=UTC).timestamp())


def payout(pid, cents, arrives, status="in_transit", created=None, automatic=True):
    return {"id": pid, "amount": cents, "currency": "eur", "status": status,
            "arrival_date": ts(*arrives), "created": ts(*(created or arrives)),
            "automatic": automatic}


def sale(net_cents, created, available, status="pending", kind="charge"):
    return {"id": f"txn_{net_cents}_{created}", "net": net_cents, "currency": "eur",
            "status": status, "type": kind, "created": ts(*created),
            "available_on": ts(*available)}


HISTORY = [payout(f"po_old{i}", 2831, (2026, 11, 10 + i), status="paid",
                  created=(2026, 11, 8 + i)) for i in range(3)]  # 2 days, every time


class PlanTest(unittest.TestCase):
    def plan(self, payouts=(), txns=(), available=0):
        balance = {"available": [{"amount": available, "currency": "eur"}], "pending": []}
        return plan_upcoming(list(payouts), balance, list(txns), TODAY)

    def test_payout_on_its_way_is_a_row_with_its_exact_day(self):
        [row] = self.plan([payout("po_1", 2834, (2026, 12, 5))])
        self.assertEqual(row["kind"], "payout")
        self.assertEqual(row["amount"], Decimal("28.34"))
        self.assertEqual(row["date"], datetime.date(2026, 12, 5))
        self.assertEqual(row["note"], "Stripe payout on its way, arrives Sat 5 Dec")

    def test_paid_payout_that_already_arrived_is_left_to_the_bank(self):
        self.assertEqual(self.plan([payout("po_1", 2834, (2026, 12, 1), status="paid")]), [])

    def test_failed_payout_is_reported_gone(self):
        [row] = self.plan([payout("po_1", 2834, (2026, 12, 5), status="failed")])
        self.assertEqual(row["kind"], "gone")

    def test_pending_sales_become_one_estimate_per_arrival_day(self):
        rows = self.plan(HISTORY, [
            sale(2831, (2026, 12, 2), (2026, 12, 4)),
            sale(2831, (2026, 12, 3), (2026, 12, 4)),
            sale(-500, (2026, 12, 3), (2026, 12, 4), kind="refund"),
        ])
        [est] = rows
        self.assertEqual(est["kind"], "estimate")
        self.assertEqual(est["amount"], Decimal("51.62"))
        # available Fri 4 Dec + 2 days = Sun 6 Dec, which moves to Monday
        self.assertEqual(est["date"], datetime.date(2026, 12, 7))
        self.assertEqual(est["key"], "est:2026-12-07")
        self.assertEqual(est["note"], "Stripe estimate: 2 sales on 2 Dec, 3 Dec, expected Mon 7 Dec")

    def test_no_estimates_for_rare_manual_payouts(self):
        manual = [dict(p, automatic=False) for p in HISTORY[:2]]
        self.assertEqual(self.plan(manual, [sale(2831, (2026, 12, 2), (2026, 12, 4))]), [])

    def test_regular_payouts_by_hand_get_estimates_too(self):
        # Paid out by hand every few days, arriving the same day it is made.
        by_hand = [payout(f"po_h{i}", 2880, (2026, 11, 20 + 3 * i), status="paid",
                          created=(2026, 11, 20 + 3 * i), automatic=False) for i in range(3)]
        balance = {"available": [{"amount": 0, "currency": "eur"}], "pending": []}
        [est] = plan_upcoming([], balance, [sale(2880, (2026, 12, 2), (2026, 12, 8)),
                                            sale(2831, (2026, 12, 3), (2026, 12, 8))],
                              TODAY, recent=by_hand)
        self.assertEqual(est["amount"], Decimal("57.11"))
        self.assertEqual(est["date"], datetime.date(2026, 12, 8))  # same-day lag

    def test_payouts_by_hand_are_dated_the_available_day_even_a_weekend(self):
        # Slow payouts by hand don't move the date: it's the day the person can pay out.
        by_hand = [payout(f"po_h{i}", 2880, (2026, 11, 22 + 3 * i), status="paid",
                          created=(2026, 11, 20 + 3 * i), automatic=False) for i in range(3)]
        balance = {"available": [{"amount": 1000, "currency": "eur"}], "pending": []}
        rows = plan_upcoming([], balance, [sale(2880, (2026, 12, 2), (2026, 12, 5))], TODAY, recent=by_hand)
        self.assertEqual([(r["date"], r["amount"]) for r in rows],
                         [(TODAY, Decimal("10.00")), (datetime.date(2026, 12, 5), Decimal("28.80"))])

    def test_two_payouts_by_hand_are_not_regular(self):
        by_hand = [payout(f"po_h{i}", 2880, (2026, 11, 25 + i), status="paid",
                          created=(2026, 11, 25 + i), automatic=False) for i in range(2)]
        balance = {"available": [], "pending": []}
        self.assertEqual(plan_upcoming([], balance, [sale(2880, (2026, 12, 2), (2026, 12, 8))],
                                       TODAY, recent=by_hand), [])

    def test_payouts_by_hand_long_ago_are_not_regular(self):
        old = [payout(f"po_o{i}", 2880, (2026, 10, 1 + i), status="paid",
                      created=(2026, 10, 1 + i), automatic=False) for i in range(5)]
        balance = {"available": [], "pending": []}
        self.assertEqual(plan_upcoming([], balance, [sale(2880, (2026, 12, 2), (2026, 12, 8))],
                                       TODAY, recent=old), [])

    def test_no_estimates_before_stripe_ever_paid_out(self):
        self.assertEqual(self.plan([], [sale(2831, (2026, 12, 2), (2026, 12, 4))], available=1000), [])

    def test_manual_payout_history_outside_the_window_still_counts(self):
        manual = [dict(p, automatic=False) for p in HISTORY[:2]]
        balance = {"available": [{"amount": 1000, "currency": "eur"}]}
        self.assertEqual(plan_upcoming([], balance, [], TODAY, recent=manual), [])

    def test_money_already_available_goes_with_the_next_payout(self):
        [est] = self.plan(HISTORY, available=1000)
        self.assertEqual(est["amount"], Decimal("10.00"))
        self.assertEqual(est["date"], datetime.date(2026, 12, 7))  # Sat 5 -> Mon 7


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class KeyTest(unittest.TestCase):
    def provider(self, refuse_path=None, status=403):
        class Http:
            def get(_, url, params=None, auth=None, timeout=None):
                if refuse_path and url.endswith(refuse_path):
                    return FakeResponse(status, {"error": {"message": "does not have the required permissions"}})
                return FakeResponse(200, {"data": [], "has_more": False, "available": []})
        return StripePayoutsProvider(session=Http())

    def test_a_good_key_validates(self):
        self.assertTrue(self.provider().validate_credentials({"api_key": "rk_live_x"}))

    def test_missing_payouts_permission_says_which(self):
        with self.assertRaises(StripeKeyError) as e:
            self.provider("/payouts").validate_credentials({"api_key": "rk_live_x"})
        self.assertIn("set Payouts to Read", str(e.exception))

    def test_not_a_key(self):
        with self.assertRaises(StripeKeyError):
            self.provider().validate_credentials({"api_key": "hello"})

    def test_keys_never_reach_the_support_log(self):
        out = diag.redact_basic("using rk_live_51AbCdEfGh and sk_test_9ZyX")
        self.assertNotIn("51AbCdEfGh", out)
        self.assertNotIn("9ZyX", out)
        self.assertIn("rk_live_", out)

    def test_rows_carry_the_payout_currency(self):
        balance = {"available": [], "pending": []}
        [row] = plan_upcoming([payout("po_1", 2834, (2026, 12, 5))], balance, [], TODAY)
        self.assertEqual(row["currency"], "EUR")


class FakeNotion:
    """Pages kept in a dict, with the calls sync makes."""

    def __init__(self):
        self.pages, self.n = {}, 0

    def write_transaction(self, tx):
        self.n += 1
        pid = f"page{self.n}"
        amount = abs(tx.get("amount", 0)) * (-1 if tx.get("direction") == "out" else 1)
        self.pages[pid] = {"Merchant": tx.get("merchant"), "Date": tx.get("date"), "Amount": amount,
                           "Currency": tx.get("currency"), "Category": tx.get("category"),
                           "Reference": tx.get("reference", ""), "Direction": tx.get("direction"),
                           "Status": tx.get("status"), "Transaction ID": tx.get("tx_id", ""),
                           "Bank": tx.get("bank_name", ""), "archived": False}
        return pid

    def update_page(self, pid, props):
        if self.pages[pid]["archived"]:
            raise RuntimeError("Can't edit block that is archived")
        page = self.pages[pid]
        for name, value in props.items():
            kind = next(iter(value))
            v = value[kind]
            if kind == "date":
                v = v["start"]
            elif kind == "select":
                v = v["name"]
            elif kind == "rich_text":
                v = "".join(p["text"]["content"] for p in v)
            page[name] = v

    def update_transaction_status(self, pid, status, amount=None):
        self.pages[pid]["Status"] = status

    def archive_page(self, pid):
        self.pages[pid]["archived"] = True

    def _as_api(self, pid):
        p = self.pages[pid]
        return {"id": pid, "properties": {
            "Merchant": {"title": [{"plain_text": p["Merchant"] or ""}]},
            "Reference": {"rich_text": [{"plain_text": p["Reference"] or ""}]},
            "Direction": {"select": {"name": p["Direction"]}}}}

    def page_is_live(self, pid):
        if pid not in self.pages or self.pages[pid]["archived"]:
            return None
        return self._as_api(pid)

    def find_money_in(self, amount, date_from, date_to, bank=""):
        return [self._as_api(pid) for pid, p in self.pages.items()
                if not p["archived"] and p["Amount"] == abs(amount) and date_from <= p["Date"] <= date_to]

    def live(self):
        return {pid: p for pid, p in self.pages.items() if not p["archived"]}


def deposit(ref, amount, day, status="BOOK", name="STRIPE", indicator="CRDT"):
    return {"entry_reference": ref, "status": status, "booking_date": f"2026-12-{day:02d}",
            "transaction_amount": {"amount": f"{amount:.2f}", "currency": "EUR"},
            "credit_debit_indicator": indicator, "debtor": {"name": name}, "creditor": {"name": name},
            "remittance_information": ["Payment from Stripe"]}


class PayoutRowsTest(unittest.TestCase):
    def setUp(self):
        conn = db.get_conn()
        for table in ("tokens", "transactions", "payout_rows"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
        conn.close()
        self.bank_id = db.save_tokens("sess", "uid-1", "novobanco · Account ····4471", "PT", "2027-03-01")
        db.update_token_fields(self.bank_id, start_sync_date="2026-11-01")
        self.stripe_id = db.save_payout_token("Stripe", "stripe", "x", self.bank_id)
        self.notion = FakeNotion()
        self.upcoming = []
        self.lines = []
        self.today = TODAY
        outer = self

        class FakeProvider:
            display_name = "Stripe"
            def upcoming(_, credentials):
                return list(outer.upcoming)

        class FixedDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.combine(outer.today, datetime.time(9), tzinfo=tz)

        n = self.notion
        patches = [
            patch.object(notion, "write_transaction", n.write_transaction),
            patch.object(notion, "update_page", n.update_page),
            patch.object(notion, "update_transaction_status", n.update_transaction_status),
            patch.object(notion, "archive_page", n.archive_page),
            patch.object(notion, "page_is_live", n.page_is_live),
            patch.object(notion, "find_money_in", n.find_money_in),
            patch("app.providers.get_provider", return_value=FakeProvider()),
            patch.object(sync.crypto, "decrypt_credentials", return_value={"api_key": "rk_test"}),
            patch.object(sync, "datetime", FixedDatetime),
            patch.object(enablebanking, "get_session_status", return_value={}),
            patch.object(enablebanking, "get_transactions", side_effect=lambda *a: list(self.lines)),
            patch.object(enablebanking, "get_balances", return_value=[]),
            patch.object(sync.email_notify, "send_token_expiry_warning"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def stripe(self, *rows, rules=None):
        self.upcoming = list(rows)
        ok, _, msg = sync._sync_payouts_token(db.get_token_by_id(self.stripe_id), rules or {})
        self.assertTrue(ok, msg)

    def bank(self, *lines):
        self.lines = list(lines)
        written, errors, _ = sync._sync_enablebanking_token(db.get_token_by_id(self.bank_id), {})
        self.assertEqual(errors, [])
        return written

    @staticmethod
    def po(key, amount, day, kind="payout"):
        d = datetime.date(2026, 12, day)
        note = (f"Stripe payout on its way, arrives {d.day} Dec" if kind == "payout"
                else f"Stripe estimate: 1 sale, expected {d.day} Dec")
        return {"key": key, "kind": kind, "date": d, "amount": Decimal(str(amount)),
                "currency": "EUR", "status": kind, "note": note}

    def test_payout_then_bank_deposit_is_one_page(self):
        self.stripe(self.po("po_1", 312.40, 4))
        [(pid, page)] = self.notion.live().items()
        self.assertEqual((page["Merchant"], page["Status"], page["Bank"], page["Date"]),
                         ("Stripe", "Expected", "novobanco · Account ····4471", "2026-12-04"))
        page["Category"] = "Sales"  # the person picks a category meanwhile
        self.bank(deposit("REF1", 312.40, 5))
        self.assertEqual(list(self.notion.live()), [pid])
        self.assertEqual(page["Merchant"], "Stripe")
        self.assertEqual(page["Category"], "Sales")
        self.assertEqual(page["Status"], "Cleared")
        self.assertEqual(page["Date"], "2026-12-05")
        self.assertIn("STRIPE", page["Reference"])
        self.assertEqual(page["Transaction ID"], "REF1")
        # The deposit is known now: the next bank sync and the next Stripe sync add nothing.
        self.assertEqual(self.bank(deposit("REF1", 312.40, 5)), 0)
        self.today = datetime.date(2026, 12, 6)
        self.stripe()
        self.assertEqual(list(self.notion.live()), [pid])

    def test_pending_deposit_takes_over_then_books(self):
        self.stripe(self.po("po_1", 50, 4))
        self.bank(deposit("REF1", 50, 4, status="PDNG"))
        [page] = self.notion.live().values()
        self.assertEqual(page["Status"], "Pending")
        self.bank(deposit("REF1", 50, 4, status="BOOK"))
        self.assertEqual(len(self.notion.live()), 1)
        self.assertEqual(page["Status"], "Cleared")

    def test_running_twice_adds_nothing(self):
        self.stripe(self.po("po_1", 10, 4), self.po("est:2026-12-08", 5, 8, "estimate"))
        self.stripe(self.po("po_1", 10, 4), self.po("est:2026-12-08", 5, 8, "estimate"))
        self.assertEqual(len(self.notion.live()), 2)
        self.assertEqual(sorted(p["Status"] for p in self.notion.live().values()), ["Estimate", "Expected"])

    def test_estimate_turns_into_its_payout_on_the_same_page(self):
        self.stripe(self.po("est:2026-12-08", 28.31, 8, "estimate"), rules={"Stripe": "Sales"})
        [(pid, page)] = self.notion.live().items()
        self.assertEqual(page["Category"], "Sales")
        self.stripe(self.po("po_9", 28.12, 7))
        self.assertEqual(list(self.notion.live()), [pid])
        self.assertEqual((page["Status"], page["Amount"], page["Date"], page["Transaction ID"]),
                         ("Expected", 28.12, "2026-12-07", "po_9"))

    def test_estimate_that_comes_to_nothing_is_removed(self):
        self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        self.stripe()
        self.assertEqual(self.notion.live(), {})

    def test_failed_payout_is_removed(self):
        self.stripe(self.po("po_1", 10, 4))
        gone = dict(self.po("po_1", 10, 4), kind="gone")
        self.stripe(gone)
        self.assertEqual(self.notion.live(), {})

    def test_a_page_the_person_deleted_is_not_added_back(self):
        self.stripe(self.po("po_1", 10, 4))
        [pid] = self.notion.live()
        self.notion.archive_page(pid)
        self.stripe(self.po("po_1", 10, 4))
        self.assertEqual(self.notion.live(), {})

    def test_a_deposit_already_in_notion_is_not_added(self):
        self.bank(deposit("REF1", 312.40, 4))
        self.stripe(self.po("po_1", 312.40, 4))
        self.assertEqual(len(self.notion.live()), 1)

    def test_a_stripe_payment_typed_by_hand_stands(self):
        self.notion.write_transaction({"merchant": "Stripe", "date": "2026-12-08", "amount": 5,
                                       "direction": "in", "status": "Cleared"})
        self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        self.assertEqual(len(self.notion.live()), 1)

    def test_amount_or_day_change_updates_the_page(self):
        self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        self.stripe(self.po("est:2026-12-08", 7.5, 8, "estimate"))
        [page] = self.notion.live().values()
        self.assertEqual(page["Amount"], 7.5)

    def test_reference_the_person_wrote_is_kept(self):
        self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        [page] = self.notion.live().values()
        page["Reference"] = "December course sales"
        self.stripe(self.po("est:2026-12-08", 7.5, 8, "estimate"))
        self.assertEqual((page["Amount"], page["Reference"]), (7.5, "December course sales"))

    def test_the_deposit_that_says_stripe_takes_the_row(self):
        self.stripe(self.po("po_1", 20, 4))
        [pid] = self.notion.live()
        self.bank(deposit("REF_A", 20, 4, name="Ana Silva"), deposit("REF_B", 20, 4, name="STRIPE"))
        self.assertEqual(len(self.notion.live()), 2)
        self.assertEqual(self.notion.pages[pid]["Transaction ID"], "REF_B")

    def test_money_out_and_far_off_deposits_do_not_take_the_row(self):
        self.stripe(self.po("po_1", 20, 4))
        [pid] = self.notion.live()
        self.bank(deposit("OUT", 20, 4, indicator="DBIT"), deposit("FAR", 20, 12))
        self.assertEqual(self.notion.pages[pid]["Status"], "Expected")
        self.assertEqual(len(self.notion.live()), 3)

    def test_another_bank_does_not_take_the_row(self):
        other = db.save_tokens("s2", "uid-2", "Revolut", "LT", "2027-03-01")
        self.stripe(self.po("po_1", 20, 4))
        [pid] = self.notion.live()
        self.lines = [deposit("REF1", 20, 4)]
        sync._sync_enablebanking_token(db.get_token_by_id(other), {})
        self.assertEqual(self.notion.pages[pid]["Status"], "Expected")

    def test_disconnect_takes_rows_no_deposit_took_over(self):
        self.stripe(self.po("po_1", 10, 4), self.po("po_2", 30, 7))
        self.bank(deposit("REF1", 10, 4))
        self.assertEqual(sync.remove_payout_rows(self.stripe_id), 1)
        self.assertEqual([p["Amount"] for p in self.notion.live().values()], [10])

    def test_landing_bank_gone_says_so(self):
        db.clear_token_by_id(self.bank_id)
        ok, _, msg = sync._sync_payouts_token(db.get_token_by_id(self.stripe_id), {})
        self.assertFalse(ok)
        self.assertIn("isn't connected any more", msg)

    def test_an_arrived_payout_another_bank_added_is_removed(self):
        # Stripe paid into another connected bank than the one chosen: that bank
        # can't take the row over, but once its deposit is in Notion the row
        # would count the money twice.
        other = db.save_tokens("s2", "uid-2", "Revolut", "LT", "2027-03-01")
        self.stripe(self.po("po_1", 10, 4))
        [pid] = self.notion.live()
        self.lines = [deposit("REF1", 10, 4)]
        sync._sync_enablebanking_token(db.get_token_by_id(other), {})
        self.today = datetime.date(2026, 12, 6)
        self.stripe()
        self.assertTrue(self.notion.pages[pid]["archived"])
        self.assertEqual(len(self.notion.live()), 1)

    def test_a_simplefin_deposit_takes_the_row_over(self):
        sf = db.save_simplefin_token("Chase Checking", "US", "ACT-1", "x", start_sync_date="2026-11-01")
        db.update_token_fields(self.stripe_id, target_token_id=sf)
        self.stripe(dict(self.po("po_1", 99.5, 4), currency="USD"))
        [pid] = self.notion.live()
        posted = int(datetime.datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp())
        url = "https://user:pw@bridge.example/simplefin"
        sf_data = {sync._simplefin_access_url_hash(url): {"ok": True, "account_set": {"accounts": [
            {"id": "ACT-1", "currency": "USD", "balance": "1000.00", "transactions": [
                {"id": "T1", "amount": "99.50", "posted": posted, "description": "STRIPE TRANSFER"}]}]}}}
        with patch.object(sync, "_simplefin_decrypt_access_url", return_value=url):
            written, errors, _ = sync._sync_simplefin_token(db.get_token_by_id(sf), {}, sf_data)
        self.assertEqual(errors, [])
        self.assertEqual(list(self.notion.live()), [pid])
        self.assertEqual(self.notion.pages[pid]["Status"], "Cleared")
        self.assertEqual(self.notion.pages[pid]["Merchant"], "Stripe")

    def test_a_deposit_whose_stripe_page_was_deleted_is_still_written(self):
        self.stripe(self.po("po_1", 20, 4))
        [pid] = self.notion.live()
        self.notion.archive_page(pid)  # deleted in Notion, Stripe not synced since
        self.bank(deposit("REF1", 20, 4))
        [page] = self.notion.live().values()
        self.assertEqual((page["Merchant"], page["Transaction ID"]), ("STRIPE", "REF1"))
        self.assertTrue(db.get_payout_rows(self.stripe_id)[0]["done"])

    def test_a_deposit_is_written_when_notion_refuses_the_takeover(self):
        self.stripe(self.po("po_1", 20, 4))
        with patch.object(notion, "update_page", side_effect=RuntimeError("Notion down")):
            self.bank(deposit("REF1", 20, 4))
        self.assertEqual(len(self.notion.live()), 2)

    def test_a_reference_the_person_wrote_is_not_rewritten_every_sync(self):
        self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        [page] = self.notion.live().values()
        page["Reference"] = "December course sales"
        with patch.object(notion, "update_page", wraps=self.notion.update_page) as update:
            self.stripe(self.po("est:2026-12-08", 5, 8, "estimate"))
        update.assert_not_called()

    def test_one_page_in_notion_answers_for_one_payout_only(self):
        self.notion.write_transaction({"merchant": "STRIPE", "date": "2026-12-04", "amount": 20,
                                       "direction": "in", "status": "Cleared"})
        self.stripe(self.po("po_1", 20, 4), self.po("po_2", 20, 4))
        self.assertEqual(len(self.notion.live()), 2)

    def test_deposit_that_took_over_the_estimate_is_the_payout(self):
        """Banks sync before Stripe, so a same-day payout's deposit can take over
        the estimate before Stripe is seen to have made the payout."""
        self.stripe(self.po("est:2026-12-04", 38.49, 4, "estimate"))
        self.bank(deposit("REF1", 38.49, 4))
        [pid] = self.notion.live()
        self.stripe(self.po("po_1", 38.49, 4))
        self.assertEqual(list(self.notion.live()), [pid])
        # That page now stands for po_1: a second equal payout gets its own, and
        # so does a new estimate.
        self.stripe(self.po("po_1", 38.49, 4), self.po("po_2", 38.49, 5),
                    self.po("est:2026-12-06", 38.49, 6, "estimate"))
        self.assertEqual(len(self.notion.live()), 3)

    def test_a_new_estimate_of_the_same_amount_still_shows(self):
        self.stripe(self.po("est:2026-12-04", 38.49, 4, "estimate"))
        self.bank(deposit("REF1", 38.49, 4))
        self.stripe(self.po("est:2026-12-06", 38.49, 6, "estimate"))
        self.assertEqual(len(self.notion.live()), 2)

    def test_a_double_left_by_an_earlier_version_is_removed(self):
        self.stripe(self.po("est:2026-12-04", 38.49, 4, "estimate"))
        self.bank(deposit("REF1", 38.49, 4))
        [pid] = self.notion.live()
        extra = self.notion.write_transaction({"merchant": "Stripe", "date": "2026-12-04",
                                               "amount": 38.49, "direction": "in", "status": "Expected",
                                               "reference": "Stripe payout on its way, arrives 4 Dec"})
        db.save_payout_row(self.stripe_id, "po_1", extra, "2026-12-04", Decimal("38.49"), "EUR")
        self.today = datetime.date(2026, 12, 6)
        self.stripe()
        self.assertEqual(list(self.notion.live()), [pid])


class NotionCallsTest(unittest.TestCase):
    """The Notion calls Stripe payouts adds, through a stand-in client."""

    def setUp(self):
        from unittest.mock import MagicMock
        import httpx
        from notion_client.errors import HTTPResponseError
        self.client = MagicMock()
        self.HTTPResponseError, self.httpx = HTTPResponseError, httpx
        for p in (patch.object(notion, "_client", return_value=self.client),
                  patch.object(notion, "_MIN_GAP_SECONDS", 0),
                  patch.object(notion.config, "NOTION_DATABASE_ID", "db1", create=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_page_is_live(self):
        self.client.pages.retrieve.return_value = {"id": "p", "archived": False}
        self.assertEqual(notion.page_is_live("p")["id"], "p")
        self.client.pages.retrieve.return_value = {"id": "p", "in_trash": True}
        self.assertIsNone(notion.page_is_live("p"))
        response = self.httpx.Response(404, text="{}", request=self.httpx.Request("GET", "https://api.notion.com"))
        self.client.pages.retrieve.side_effect = self.HTTPResponseError(response)
        self.assertIsNone(notion.page_is_live("p"))

    def test_find_money_in_asks_for_the_amount_and_days(self):
        self.client.databases.query.return_value = {"results": [{"id": "p"}]}
        self.assertEqual(notion.find_money_in(-312.4, "2026-12-01", "2026-12-07"), [{"id": "p"}])
        kwargs = self.client.databases.query.call_args.kwargs
        self.assertEqual(kwargs["database_id"], "db1")
        self.assertEqual(kwargs["filter"], {"and": [
            {"property": "Amount", "number": {"equals": 312.4}},
            {"property": "Date", "date": {"on_or_after": "2026-12-01"}},
            {"property": "Date", "date": {"on_or_before": "2026-12-07"}}]})

    def test_update_and_archive(self):
        notion.update_page("p", {"Status": {"select": {"name": "Cleared"}}})
        self.client.pages.update.assert_called_with(page_id="p", properties={"Status": {"select": {"name": "Cleared"}}})
        notion.archive_page("p")
        self.client.pages.update.assert_called_with(page_id="p", archived=True)


class RunOrderTest(unittest.TestCase):
    def test_banks_sync_before_stripe_and_stripe_never_reaches_enable_banking(self):
        calls = []
        tokens = [{"id": 2, "sync_mode": "payouts", "provider": "stripe", "bank_name": "Stripe"},
                  {"id": 1, "sync_mode": "transactions", "provider": "enablebanking", "bank_name": "Bank"}]
        with patch.object(sync.licence, "validate", return_value={"valid": True}), \
             patch.object(sync.licence, "sync_bank_seats", return_value={"ok": True}), \
             patch.object(sync.db, "get_all_tokens", return_value=tokens), \
             patch.object(sync.notion, "ensure_schema", return_value=""), \
             patch.object(sync.notion, "fetch_category_rules", return_value={}), \
             patch.object(sync, "_sync_enablebanking_token",
                          side_effect=lambda t, r: calls.append(("bank", t["id"])) or (0, [], [])), \
             patch.object(sync, "_sync_payouts_token",
                          side_effect=lambda t, r: calls.append(("stripe", t["id"])) or (True, 0, "OK")), \
             patch.object(sync.time, "sleep"), patch.object(sync, "_check_for_update"), \
             patch.object(sync.email_notify, "send_success"), patch.object(sync.db, "log_sync"):
            sync._run_impl("manual")
        self.assertEqual(calls, [("bank", 1), ("stripe", 2)])


if __name__ == "__main__":
    unittest.main()
