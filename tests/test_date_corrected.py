"""A bank correcting a booking's date keeps one Notion page.

Enable Banking passes on corrections: a bank can fix a booking's date after the
fact (their November 2026 changelog). Klartion's fingerprint holds the date, so
the corrected booking looked new and was written a second time. These run the
real sync code against a stand-in Notion and a stand-in bank.

Run from the repo root: python -m unittest discover -s tests
"""
import datetime
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("DB_PATH", tempfile.NamedTemporaryFile(suffix=".db", delete=False).name)

from app import db, notion, sync, enablebanking  # noqa: E402
from test_stripe_payouts import FakeNotion  # noqa: E402

db.init()


def line(amount, day, name, status="BOOK", ref=None):
    return {"entry_reference": ref or f"2026-12-{day:02d}-{name}", "status": status,
            "booking_date": f"2026-12-{day:02d}",
            "transaction_amount": {"amount": f"{abs(amount):.2f}", "currency": "EUR"},
            "credit_debit_indicator": "DBIT" if amount < 0 else "CRDT",
            "creditor": {"name": name}, "debtor": {"name": name}}


class DateCorrectedTest(unittest.TestCase):
    def setUp(self):
        conn = db.get_conn()
        for table in ("tokens", "transactions", "payout_rows"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
        conn.close()
        self.bank_id = db.save_tokens("sess", "uid-1", "Swedbank", "EE", "2027-03-01")
        db.update_token_fields(self.bank_id, start_sync_date="2026-12-01")
        self.notion = FakeNotion()
        self.lines = []
        self.today = datetime.date(2026, 12, 8)
        self.asked_from = None
        outer = self

        class FixedDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.datetime.combine(outer.today, datetime.time(9), tzinfo=tz)

        def get_transactions(session, uid, date_from, date_to):
            outer.asked_from = date_from
            return list(outer.lines)

        n = self.notion
        for p in (
            patch.object(notion, "write_transaction", n.write_transaction),
            patch.object(notion, "update_page", n.update_page),
            patch.object(notion, "update_transaction_status", n.update_transaction_status),
            patch.object(notion, "archive_page", n.archive_page),
            patch.object(notion, "page_is_live", n.page_is_live),
            patch.object(notion, "find_money_in", n.find_money_in),
            patch.object(sync, "datetime", FixedDatetime),
            patch.object(enablebanking, "get_session_status", return_value={}),
            patch.object(enablebanking, "get_transactions", side_effect=get_transactions),
            patch.object(enablebanking, "get_balances", return_value=[]),
            patch.object(sync.email_notify, "send_token_expiry_warning"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def bank(self, *lines):
        self.lines = list(lines)
        written, errors, _ = sync._sync_enablebanking_token(db.get_token_by_id(self.bank_id), {})
        self.assertEqual(errors, [])
        return written

    def pages(self):
        return sorted(self.notion.live().values(), key=lambda p: (p["Date"], p["Merchant"]))

    def test_a_corrected_date_moves_the_page(self):
        self.bank(line(-12.50, 4, "MAXIMA"), line(-3.00, 4, "NARVESEN"))

        self.assertEqual(self.bank(line(-12.50, 5, "MAXIMA"), line(-3.00, 4, "NARVESEN")), 0)

        pages = self.pages()
        self.assertEqual([(p["Merchant"], p["Date"]) for p in pages],
                         [("NARVESEN", "2026-12-04"), ("MAXIMA", "2026-12-05")])
        # A later sync with the same feed adds nothing and moves nothing.
        self.assertEqual(self.bank(line(-12.50, 5, "MAXIMA"), line(-3.00, 4, "NARVESEN")), 0)
        self.assertEqual(len(self.pages()), 2)

    def test_a_date_moved_back_a_day_moves_the_page(self):
        self.bank(line(-3.00, 2, "NARVESEN"), line(-12.50, 5, "MAXIMA"))

        self.bank(line(-3.00, 2, "NARVESEN"), line(-12.50, 4, "MAXIMA"))

        self.assertEqual([p["Date"] for p in self.pages() if p["Merchant"] == "MAXIMA"],
                         ["2026-12-04"])

    def test_a_repeat_purchase_next_day_is_still_added(self):
        self.bank(line(-2.50, 4, "CAFE"))

        self.assertEqual(self.bank(line(-2.50, 4, "CAFE"), line(-2.50, 5, "CAFE")), 1)

        self.assertEqual(len(self.pages()), 2)

    def test_a_day_outside_the_fetch_is_not_taken(self):
        """Yesterday's coffee is missing only because the fetch started today."""
        self.bank(line(-2.50, 4, "CAFE"))

        self.assertEqual(self.bank(line(-2.50, 5, "CAFE")), 1)

        self.assertEqual(len(self.pages()), 2)

    def test_more_than_three_days_away_is_a_new_page(self):
        self.bank(line(-1.00, 1, "OTHER"), line(-12.50, 1, "MAXIMA"))

        self.assertEqual(self.bank(line(-1.00, 1, "OTHER"), line(-12.50, 5, "MAXIMA")), 1)

    def test_a_pending_page_is_not_moved(self):
        self.bank(line(-1.00, 3, "OTHER"), line(-12.50, 4, "MAXIMA", status="PDNG"))

        self.bank(line(-1.00, 3, "OTHER"), line(-12.50, 5, "MAXIMA"))

        self.assertEqual(len([p for p in self.pages() if p["Merchant"] == "MAXIMA"]), 2)

    def test_later_syncs_recheck_three_days_but_not_before_the_start(self):
        self.bank(line(-1.00, 3, "OTHER"))
        self.assertEqual(self.asked_from, "2026-12-01")

        self.bank(line(-1.00, 3, "OTHER"))
        self.assertEqual(self.asked_from, "2026-12-05")

        db.update_token_fields(self.bank_id, start_sync_date="2026-12-07")
        self.bank()
        self.assertEqual(self.asked_from, "2026-12-07")


if __name__ == "__main__":
    unittest.main()
