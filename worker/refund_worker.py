"""Refund worker that polls refund_queue and pays out via payment provider.

Baseline defects:
1. Non-atomic claim: SELECT PENDING then separate UPDATE lets two parallel workers
   pick up and process the same refund_id.
2. Blind retry on timeout: does NOT pass idempotency_key to provider_sim, so when
   a timeout occurs after the provider already paid, the retry pays a SECOND time!
3. Crash-after-pay gap: writes to ledger_entries only after execute_refund returns,
   with no recovery / reconciliation path if the worker crashes right after payment.
4. No atomic ledger+queue commit on completion.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger.db import DEFAULT_LEDGER_PATH, connect_ledger, record_refund_entry
from provider_sim.simulator import ProviderSimulator, ProviderTimeoutError


class WorkerCrashError(RuntimeError):
    """Simulated abrupt worker process crash."""


class RefundWorker:
    def __init__(
        self,
        worker_id: str,
        provider: ProviderSimulator,
        db_path: Path | str = DEFAULT_LEDGER_PATH,
        max_retries: int = 3,
        crash_after_pay_fn=None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.worker_id = worker_id
        self.provider = provider
        self.db_path = Path(db_path)
        self.max_retries = max_retries
        self.crash_after_pay_fn = crash_after_pay_fn
        self.logger = logger or logging.getLogger(f"worker.{worker_id}")

    def claim_next(self) -> dict | None:
        # BUG: non-atomic read-then-write allows parallel workers to claim the same row.
        conn = connect_ledger(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM refund_queue WHERE status = 'PENDING' ORDER BY created_at, refund_id LIMIT 1"
            ).fetchone()
            if not row:
                return None
            time.sleep(0.002)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                UPDATE refund_queue
                SET status = 'PROCESSING', locked_by = ?, attempts = attempts + 1, updated_at = ?
                WHERE refund_id = ?
                """,
                (self.worker_id, now, row["refund_id"]),
            )
            conn.commit()
            return dict(row)
        finally:
            conn.close()

    def process_one(self, item: dict) -> dict:
        refund_id = item["refund_id"]
        last_err = None

        for attempt in range(1, self.max_retries + 1):
            self.logger.info(
                "ATTEMPT refund_id=%s worker=%s attempt=%d amount_cents=%d currency=%s",
                refund_id,
                self.worker_id,
                attempt,
                item["requested_amount_cents"],
                item["currency"],
            )
            try:
                # BUG: idempotency_key is NOT passed to provider_sim!
                payout = self.provider.execute_refund(
                    refund_id=refund_id,
                    order_id=item["order_id"],
                    customer_id=item["customer_id"],
                    amount_cents=item["requested_amount_cents"],
                    currency=item["currency"],
                    idempotency_key=None,
                )
            except ProviderTimeoutError as exc:
                last_err = str(exc)
                self.logger.warning(
                    "PROVIDER_TIMEOUT refund_id=%s worker=%s attempt=%d retrying=true err=%s",
                    refund_id,
                    self.worker_id,
                    attempt,
                    exc,
                )
                continue

            if self.crash_after_pay_fn and self.crash_after_pay_fn(refund_id):
                self.logger.error(
                    "WORKER_CRASH refund_id=%s worker=%s provider_ref=%s ledger_committed=false",
                    refund_id,
                    self.worker_id,
                    payout["provider_ref"],
                )
                raise WorkerCrashError(f"Worker {self.worker_id} crashed after provider payout")

            conn = connect_ledger(self.db_path)
            try:
                entry_id = f"led_{uuid.uuid4().hex[:12]}"
                record_refund_entry(
                    conn=conn,
                    entry_id=entry_id,
                    refund_id=refund_id,
                    order_id=item["order_id"],
                    customer_id=item["customer_id"],
                    amount_cents=item["requested_amount_cents"],
                    currency=item["currency"],
                    provider_ref=payout["provider_ref"],
                    posted_at=payout["settled_at"],
                )
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE refund_queue
                    SET status = 'COMPLETED', provider_ref = ?, updated_at = ?
                    WHERE refund_id = ?
                    """,
                    (payout["provider_ref"], now, refund_id),
                )
                conn.commit()
            finally:
                conn.close()

            self.logger.info(
                "LEDGER_COMMITTED refund_id=%s worker=%s provider_ref=%s entry_id=%s",
                refund_id,
                self.worker_id,
                payout["provider_ref"],
                entry_id,
            )
            return payout

        conn = connect_ledger(self.db_path)
        try:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE refund_queue SET status = 'FAILED', last_error = ?, updated_at = ? WHERE refund_id = ?",
                (last_err, now, refund_id),
            )
            conn.commit()
        finally:
            conn.close()
        raise ProviderTimeoutError(f"Exhausted retries for {refund_id}: {last_err}")

    def run_until_empty(self) -> int:
        processed = 0
        while True:
            item = self.claim_next()
            if item is None:
                break
            self.process_one(item)
            processed += 1
        return processed
