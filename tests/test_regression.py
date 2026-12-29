"""Regression tests proving every root-cause fix and forensic invariant.

All mutating tests run inside isolated TemporaryDirectory SQLite files so
data/ledger.db is never modified.
"""
from __future__ import annotations

import concurrent.futures
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from checkout.api import submit_refund_request
from ledger.db import commit_completed_refund, connect_ledger, convert_to_usd_cents, init_ledger
from loadgen.run import run_scenario
from provider_sim.simulator import ProviderSimulator
from scripts.reconcile import reconcile
from worker.refund_worker import RefundWorker, WorkerCrashError


class TestRootCauseFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger_db = Path(self.tmp.name) / "ledger.db"
        self.provider_db = Path(self.tmp.name) / "provider.db"
        init_ledger(self.ledger_db)
        self.fx = {"2026-10-30": Decimal("1.1180"), "2026-10-31": Decimal("1.1200")}
        conn = connect_ledger(self.ledger_db)
        try:
            conn.execute(
                "INSERT INTO customers (customer_id, full_name, email) VALUES (?, ?, ?)",
                ("cust_t1", "Test Buyer", "buyer@example.test"),
            )
            conn.execute(
                "INSERT INTO orders (order_id, customer_id, original_amount_cents, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                ("ord_t1", "cust_t1", 25000, "USD", "2026-10-30T10:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO orders (order_id, customer_id, original_amount_cents, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                ("ord_eur", "cust_t1", 30000, "EUR", "2026-10-31T10:00:00+00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        self.provider = ProviderSimulator(self.provider_db, fx_rates=self.fx, seed=99)

    def tearDown(self) -> None:
        self.provider.close()
        self.tmp.cleanup()

    def test_mobile_double_tap_is_deduplicated(self) -> None:
        first = submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=25000,
            currency="USD",
            channel="mobile",
            idempotency_key="idem_mob_1",
            db_path=self.ledger_db,
        )
        second = submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=25000,
            currency="USD",
            channel="mobile",
            idempotency_key="idem_mob_1",
            db_path=self.ledger_db,
        )
        self.assertEqual(first["refund_id"], second["refund_id"])
        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])

        conn = connect_ledger(self.ledger_db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM refund_queue").fetchone()[0]
            self.assertEqual(count, 1)
        finally:
            conn.close()

    def test_rejects_over_refund_with_different_idempotency_key(self) -> None:
        submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=20000,
            currency="USD",
            idempotency_key="idem_partial_1",
            db_path=self.ledger_db,
        )
        with self.assertRaises(ValueError):
            submit_refund_request(
                order_id="ord_t1",
                customer_id="cust_t1",
                amount_cents=10000,
                currency="USD",
                idempotency_key="idem_partial_2",
                db_path=self.ledger_db,
            )

    def test_timeout_after_commit_reconciles_without_double_payout(self) -> None:
        self.provider.timeout_rate = 1.0  # 100% timeouts AFTER provider commits
        submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=25000,
            currency="USD",
            idempotency_key="idem_timeout_1",
            db_path=self.ledger_db,
        )
        worker = RefundWorker("worker-1", self.provider, db_path=self.ledger_db)
        item = worker.claim_next()
        payout = worker.process_one(item)

        self.assertEqual(len(self.provider.list_payouts()), 1)
        self.assertEqual(payout["usd_settled_cents"], 25000)

        conn = connect_ledger(self.ledger_db)
        try:
            rows = conn.execute("SELECT * FROM ledger_entries").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provider_ref"], payout["provider_ref"])
        finally:
            conn.close()

    def test_worker_crash_recovery_records_missing_ledger_without_repaying(self) -> None:
        submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=25000,
            currency="USD",
            idempotency_key="idem_crash_1",
            db_path=self.ledger_db,
        )
        worker = RefundWorker(
            "worker-1",
            self.provider,
            db_path=self.ledger_db,
            crash_after_pay_fn=lambda _: True,
        )
        item = worker.claim_next()
        with self.assertRaises(WorkerCrashError):
            worker.process_one(item)

        # Provider paid once; ledger still empty pre-recovery
        self.assertEqual(len(self.provider.list_payouts()), 1)
        stats = worker.reconcile_in_flight()
        self.assertEqual(stats["recovered"], 1)
        self.assertEqual(stats["requeued"], 0)
        # Still strictly 1 payout at provider!
        self.assertEqual(len(self.provider.list_payouts()), 1)

        conn = connect_ledger(self.ledger_db)
        try:
            rows = conn.execute("SELECT * FROM ledger_entries").fetchall()
            self.assertEqual(len(rows), 1)
            q = conn.execute("SELECT status FROM refund_queue").fetchone()
            self.assertEqual(q["status"], "COMPLETED")
        finally:
            conn.close()

    def test_eur_conversion_uses_exact_decimal_daily_rate(self) -> None:
        usd_cents, rate = convert_to_usd_cents(30000, "EUR", "2026-10-31", fx_rates=self.fx)
        self.assertEqual(rate, "1.1200")
        self.assertEqual(usd_cents, 33600)  # 300.00 * 1.1200 (NOT stale 1.0800 = 32400!)

        usd_cents_oct30, rate_oct30 = convert_to_usd_cents(10025, "EUR", "2026-10-30", fx_rates=self.fx)
        self.assertEqual(rate_oct30, "1.1180")
        self.assertEqual(usd_cents_oct30, 11208)  # 100.25 * 1.1180 = 112.0795 -> 112.08

    def test_commit_completed_refund_is_idempotent_by_provider_ref(self) -> None:
        submit_refund_request(
            order_id="ord_t1",
            customer_id="cust_t1",
            amount_cents=25000,
            currency="USD",
            idempotency_key="idem_commit_1",
            db_path=self.ledger_db,
        )
        conn = connect_ledger(self.ledger_db)
        rfd_id = conn.execute("SELECT refund_id FROM refund_queue").fetchone()[0]
        conn.close()

        ins1, usd1 = commit_completed_refund(
            self.ledger_db, "led_1", rfd_id, "ord_t1", "cust_t1",
            25000, "USD", "prv_same", "2026-10-30T10:00:00+00:00", fx_rates=self.fx,
        )
        ins2, usd2 = commit_completed_refund(
            self.ledger_db, "led_2", rfd_id, "ord_t1", "cust_t1",
            25000, "USD", "prv_same", "2026-10-30T10:00:00+00:00", fx_rates=self.fx,
        )
        self.assertTrue(ins1)
        self.assertFalse(ins2)
        self.assertEqual(usd1, usd2)

    def test_parallel_workers_never_double_claim(self) -> None:
        conn = connect_ledger(self.ledger_db)
        try:
            for i in range(1, 25):
                conn.execute(
                    "INSERT INTO orders (order_id, customer_id, original_amount_cents, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                    (f"ord_p{i}", "cust_t1", 5000 + i * 100, "USD", "2026-10-30T10:00:00+00:00"),
                )
            conn.commit()
        finally:
            conn.close()

        for i in range(1, 25):
            submit_refund_request(
                order_id=f"ord_p{i}",
                customer_id="cust_t1",
                amount_cents=5000 + i * 100,
                currency="USD",
                idempotency_key=f"idem_p{i}",
                db_path=self.ledger_db,
            )

        def run_w(idx: int) -> int:
            return RefundWorker(f"w-{idx}", self.provider, db_path=self.ledger_db).run_until_empty()

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            counts = list(pool.map(run_w, range(1, 5)))

        self.assertEqual(sum(counts), 24)
        self.assertEqual(len(self.provider.list_payouts()), 24)

    def test_loadgen_under_combined_failures_balances_to_zero_gap(self) -> None:
        res = run_scenario(
            num_orders=60,
            num_workers=4,
            timeout_rate=0.2,
            slow_rate=0.2,
            crash_rate=0.1,
            duplicate_request_rate=0.15,
            seed=7,
            run_recovery=True,
        )
        self.assertEqual(res["duplicate_provider_payouts"], 0)
        self.assertEqual(res["provider_payout_count"], 60)
        self.assertEqual(res["ledger_entry_count"], 60)
        self.assertEqual(res["gap_usd"], "0.00")
        self.assertEqual(res["provider_usd"], res["expected_usd"])
        self.assertEqual(res["ledger_usd"], res["expected_usd"])
        self.assertEqual(res["queue_statuses"], {"COMPLETED": 60})

    def test_forensic_reconciliation_balances_historical_dataset(self) -> None:
        res = reconcile(cutoff_date="2026-10-31")
        self.assertTrue(res["balanced_exactly"])
        self.assertEqual(res["total_gap_cents"], 4121287)
        self.assertEqual(res["unexplained_cents"], 0)
        self.assertEqual(
            len(res["clawback_audit"]["legitimate_multi_order_false_positives"]), 3
        )


if __name__ == "__main__":
    unittest.main()
