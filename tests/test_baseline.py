"""Existing baseline tests (happy path only — demonstrates why defects escaped)."""
from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from checkout.api import submit_refund_request
from ledger.db import connect_ledger, init_ledger
from provider_sim.simulator import ProviderSimulator
from worker.refund_worker import RefundWorker


class TestBaselineHappyPath(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_db = Path(self.tmp.name) / "ledger.db"
        self.provider_db = Path(self.tmp.name) / "provider.db"
        init_ledger(self.ledger_db)
        conn = connect_ledger(self.ledger_db)
        try:
            conn.execute(
                "INSERT INTO customers (customer_id, full_name, email) VALUES (?, ?, ?)",
                ("cust_001", "Alice Test", "alice@example.test"),
            )
            conn.execute(
                "INSERT INTO orders (order_id, customer_id, original_amount_cents, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                ("ord_001", "cust_001", 12500, "USD", "2026-10-10T10:00:00+00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        self.provider = ProviderSimulator(
            self.provider_db, fx_rates={"2026-10-10": Decimal("1.1000")}
        )

    def tearDown(self) -> None:
        self.provider.close()
        self.tmp.cleanup()

    def test_single_usd_refund_happy_path(self) -> None:
        req = submit_refund_request(
            order_id="ord_001",
            customer_id="cust_001",
            amount_cents=12500,
            currency="USD",
            channel="web",
            idempotency_key="idem_001",
            db_path=self.ledger_db,
        )
        worker = RefundWorker("worker-1", self.provider, db_path=self.ledger_db)
        count = worker.run_until_empty()
        self.assertEqual(count, 1)

        payouts = self.provider.list_payouts()
        self.assertEqual(len(payouts), 1)
        self.assertEqual(payouts[0]["usd_settled_cents"], 12500)

        conn = connect_ledger(self.ledger_db)
        try:
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE refund_id = ?", (req["refund_id"],)
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["usd_amount_cents"], 12500)
            self.assertEqual(rows[0]["status"], "SETTLED")
        finally:
            conn.close()

    def test_rejects_negative_refund_amount(self) -> None:
        with self.assertRaises(ValueError):
            submit_refund_request(
                order_id="ord_001",
                customer_id="cust_001",
                amount_cents=-100,
                currency="USD",
                db_path=self.ledger_db,
            )

    def test_rejects_wrong_customer_for_order(self) -> None:
        with self.assertRaises(PermissionError):
            submit_refund_request(
                order_id="ord_001",
                customer_id="cust_999",
                amount_cents=100,
                currency="USD",
                db_path=self.ledger_db,
            )


if __name__ == "__main__":
    unittest.main()
