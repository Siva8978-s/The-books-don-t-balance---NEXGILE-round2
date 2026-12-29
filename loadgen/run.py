"""Load generator simulating multi-worker refund traffic with fault injection.

Runs completely in an isolated temporary database so data/ledger.db is never touched!
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checkout.api import submit_refund_request
from ledger.db import connect_ledger, init_ledger
from provider_sim.simulator import ProviderSimulator
from worker.refund_worker import RefundWorker, WorkerCrashError


def run_scenario(
    num_orders: int = 80,
    num_workers: int = 4,
    timeout_rate: float = 0.0,
    slow_rate: float = 0.0,
    crash_rate: float = 0.0,
    duplicate_request_rate: float = 0.0,
    eur_rate: float = 0.2,
    seed: int = 7,
    run_recovery: bool = True,
) -> dict:
    with tempfile.TemporaryDirectory(prefix="fiq_loadgen_") as tmp:
        tmp_path = Path(tmp)
        ledger_db = tmp_path / "loadtest_ledger.db"
        provider_db = tmp_path / "loadtest_provider.db"
        init_ledger(ledger_db)

        fx_rates = {"2026-10-30": Decimal("1.1150"), "2026-10-31": Decimal("1.1180")}
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        fx_rates[today] = Decimal("1.1180")

        provider = ProviderSimulator(
            provider_db,
            fx_rates=fx_rates,
            timeout_rate=timeout_rate,
            slow_rate=slow_rate,
            slow_delay_s=0.015,
            seed=seed,
        )

        # Seed orders
        expected_usd_cents = 0
        expected_refund_count = 0
        conn = connect_ledger(ledger_db)
        try:
            now = datetime.now(timezone.utc).isoformat()
            for i in range(1, num_orders + 1):
                cid = f"cust_{i:04d}"
                oid = f"ord_{i:05d}"
                currency = "EUR" if (i / max(num_orders, 1)) % 1.0 < eur_rate else "USD"
                amount_cents = 5000 + (i % 17) * 750
                conn.execute(
                    "INSERT INTO customers (customer_id, full_name, email) VALUES (?, ?, ?)",
                    (cid, f"Load Customer {i}", f"c{i}@example.test"),
                )
                conn.execute(
                    "INSERT INTO orders (order_id, customer_id, original_amount_cents, currency, created_at) VALUES (?, ?, ?, ?, ?)",
                    (oid, cid, amount_cents, currency, now),
                )
            conn.commit()
        finally:
            conn.close()

        # Submit refund requests (with optional mobile/web double-tap duplicates)
        duplicate_orders = 0
        for i in range(1, num_orders + 1):
            cid = f"cust_{i:04d}"
            oid = f"ord_{i:05d}"
            currency = "EUR" if (i / max(num_orders, 1)) % 1.0 < eur_rate else "USD"
            amount_cents = 5000 + (i % 17) * 750
            idem = f"idem_{oid}"
            submit_refund_request(
                order_id=oid,
                customer_id=cid,
                amount_cents=amount_cents,
                currency=currency,
                channel="mobile" if i % 2 == 0 else "web",
                idempotency_key=idem,
                db_path=ledger_db,
            )
            if duplicate_request_rate > 0 and (i % max(1, int(round(1 / duplicate_request_rate))) == 0):
                duplicate_orders += 1
                try:
                    submit_refund_request(
                        order_id=oid,
                        customer_id=cid,
                        amount_cents=amount_cents,
                        currency=currency,
                        channel="mobile",
                        idempotency_key=idem,
                        db_path=ledger_db,
                    )
                except ValueError:
                    pass
            expected_refund_count += 1
            if currency == "USD":
                expected_usd_cents += amount_cents
            else:
                rate = fx_rates[today]
                expected_usd_cents += int(
                    ((Decimal(amount_cents) / Decimal(100)) * rate * Decimal(100)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )

        crashed_refunds: set[str] = set()
        crash_counter = {"n": 0}

        def should_crash(refund_id: str) -> bool:
            if crash_rate <= 0:
                return False
            crash_counter["n"] += 1
            if refund_id not in crashed_refunds and (
                crash_counter["n"] % max(1, int(round(1 / crash_rate))) == 0
            ):
                crashed_refunds.add(refund_id)
                return True
            return False

        errors: list[str] = []

        def run_worker(idx: int) -> None:
            w = RefundWorker(
                worker_id=f"worker-{idx}",
                provider=provider,
                db_path=ledger_db,
                max_retries=3,
                crash_after_pay_fn=should_crash,
            )
            while True:
                item = w.claim_next()
                if item is None:
                    break
                try:
                    w.process_one(item)
                except WorkerCrashError as exc:
                    errors.append(str(exc))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{type(exc).__name__}: {exc}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_workers) as pool:
            futs = [pool.submit(run_worker, i) for i in range(1, num_workers + 1)]
            for f in futs:
                f.result()

        # Run recovery reconciler after simulated worker crashes (mirrors restart recovery)
        recovery_stats = None
        if run_recovery:
            reconciler = RefundWorker(
                worker_id="reconciler",
                provider=provider,
                db_path=ledger_db,
            )
            recovery_stats = reconciler.reconcile_in_flight()
            # Process any requeued items safely
            reconciler.run_until_empty()

        payouts = provider.list_payouts()
        conn = connect_ledger(ledger_db)
        try:
            ledger_rows = [dict(r) for r in conn.execute("SELECT * FROM ledger_entries").fetchall()]
            queue_rows = [dict(r) for r in conn.execute("SELECT * FROM refund_queue").fetchall()]
        finally:
            conn.close()

        provider_usd_cents = sum(p["usd_settled_cents"] for p in payouts)
        ledger_usd_cents = sum(r["usd_amount_cents"] for r in ledger_rows)
        unique_orders_paid = len({p["order_id"] for p in payouts})
        duplicate_payouts = len(payouts) - unique_orders_paid

        provider.close()
        return {
            "orders": num_orders,
            "workers": num_workers,
            "duplicate_requests_injected": duplicate_orders,
            "provider_payout_count": len(payouts),
            "ledger_entry_count": len(ledger_rows),
            "duplicate_provider_payouts": duplicate_payouts,
            "provider_usd": f"{Decimal(provider_usd_cents) / 100:.2f}",
            "ledger_usd": f"{Decimal(ledger_usd_cents) / 100:.2f}",
            "gap_usd": f"{Decimal(provider_usd_cents - ledger_usd_cents) / 100:.2f}",
            "expected_usd": f"{Decimal(expected_usd_cents) / 100:.2f}",
            "queue_statuses": {
                s: sum(1 for r in queue_rows if r["status"] == s)
                for s in sorted({r["status"] for r in queue_rows})
            },
            "recovery": recovery_stats,
            "errors": errors,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run isolated refund load test with fault injection")
    parser.add_argument("--orders", type=int, default=60)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout-rate", type=float, default=0.0)
    parser.add_argument("--slow-rate", type=float, default=0.0)
    parser.add_argument("--crash-rate", type=float, default=0.0)
    parser.add_argument("--duplicate-rate", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--no-recovery", action="store_true")
    args = parser.parse_args()

    result = run_scenario(
        num_orders=args.orders,
        num_workers=args.workers,
        timeout_rate=args.timeout_rate,
        slow_rate=args.slow_rate,
        crash_rate=args.crash_rate,
        duplicate_request_rate=args.duplicate_rate,
        seed=args.seed,
        run_recovery=not args.no_recovery,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
