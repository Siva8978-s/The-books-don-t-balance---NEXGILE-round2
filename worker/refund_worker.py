"""Refund worker that polls refund_queue and pays out via payment provider.

Fixes applied (Approach A — effectively-once financial effect):
1. Atomic queue claim via BEGIN IMMEDIATE + conditional UPDATE WHERE status='PENDING'.
2. Deterministic idempotency_key always passed to provider_sim.execute_refund().
3. Reconcile-before-retry on ProviderTimeoutError: checks provider status first
   via find_by_idempotency_key() before issuing any retry payout.
4. Atomic ledger entry + queue COMPLETED commit via commit_completed_refund(),
   using exact Decimal daily FX rates.
5. reconcile_in_flight() recovers PROCESSING/FAILED rows after worker crashes.
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger.db import DEFAULT_LEDGER_PATH, commit_completed_refund, connect_ledger
from provider_sim.simulator import ProviderSimulator, ProviderTimeoutError


class WorkerCrashError(RuntimeError):
    """Simulated abrupt worker process crash."""


def _idempotency_key_for(item: dict) -> str:
    return item.get("idempotency_key") or f"rfd:{item['refund_id']}"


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
        """Atomically claim one PENDING refund so parallel workers never double-claim."""
        for attempt in range(5):
            conn = connect_ledger(self.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM refund_queue WHERE status = 'PENDING' ORDER BY created_at, refund_id LIMIT 1"
                ).fetchone()
                if not row:
                    conn.rollback()
                    return None
                now = datetime.now(timezone.utc).isoformat()
                cur = conn.execute(
                    """
                    UPDATE refund_queue
                    SET status = 'PROCESSING', locked_by = ?, attempts = attempts + 1, updated_at = ?
                    WHERE refund_id = ? AND status = 'PENDING'
                    """,
                    (self.worker_id, now, row["refund_id"]),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    continue
                conn.commit()
                claimed = dict(row)
                claimed["status"] = "PROCESSING"
                claimed["locked_by"] = self.worker_id
                claimed["attempts"] = int(row["attempts"]) + 1
                return claimed
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if "locked" in str(exc).lower() and attempt < 4:
                    time.sleep(0.01 * (attempt + 1))
                    continue
                raise
            finally:
                conn.close()
        return None

    def _commit_payout(self, item: dict, payout: dict, note: str | None = None) -> dict:
        entry_id = f"led_{uuid.uuid4().hex[:12]}"
        fx_rates = self.provider.fx_rates if self.provider.fx_rates else None
        commit_completed_refund(
            db_path=self.db_path,
            entry_id=entry_id,
            refund_id=item["refund_id"],
            order_id=item["order_id"],
            customer_id=item["customer_id"],
            amount_cents=item["requested_amount_cents"],
            currency=item["currency"],
            provider_ref=payout["provider_ref"],
            settled_at=payout["settled_at"],
            fx_rates=fx_rates,
            notes=note,
        )
        self.logger.info(
            "LEDGER_COMMITTED refund_id=%s worker=%s provider_ref=%s entry_id=%s",
            item["refund_id"],
            self.worker_id,
            payout["provider_ref"],
            entry_id,
        )
        return payout

    def process_one(self, item: dict) -> dict:
        refund_id = item["refund_id"]
        idem_key = _idempotency_key_for(item)
        last_err = None

        for attempt in range(1, self.max_retries + 1):
            self.logger.info(
                "ATTEMPT refund_id=%s worker=%s attempt=%d idem=%s amount_cents=%d currency=%s",
                refund_id,
                self.worker_id,
                attempt,
                idem_key,
                item["requested_amount_cents"],
                item["currency"],
            )
            try:
                payout = self.provider.execute_refund(
                    refund_id=refund_id,
                    order_id=item["order_id"],
                    customer_id=item["customer_id"],
                    amount_cents=item["requested_amount_cents"],
                    currency=item["currency"],
                    idempotency_key=idem_key,
                )
            except ProviderTimeoutError as exc:
                last_err = str(exc)
                # Reconcile provider state BEFORE deciding to retry!
                settled = self.provider.find_by_idempotency_key(idem_key)
                if settled:
                    self.logger.info(
                        "TIMEOUT_RECONCILED refund_id=%s worker=%s provider_ref=%s idem=%s",
                        refund_id,
                        self.worker_id,
                        settled["provider_ref"],
                        idem_key,
                    )
                    if self.crash_after_pay_fn and self.crash_after_pay_fn(refund_id):
                        self.logger.error(
                            "WORKER_CRASH refund_id=%s worker=%s provider_ref=%s ledger_committed=false",
                            refund_id,
                            self.worker_id,
                            settled["provider_ref"],
                        )
                        raise WorkerCrashError(
                            f"Worker {self.worker_id} crashed after reconciled payout"
                        )
                    return self._commit_payout(item, settled, note="reconciled after provider timeout")

                self.logger.warning(
                    "PROVIDER_TIMEOUT refund_id=%s worker=%s attempt=%d retrying=true idem=%s err=%s",
                    refund_id,
                    self.worker_id,
                    attempt,
                    idem_key,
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

            return self._commit_payout(item, payout)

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

    def reconcile_in_flight(self) -> dict:
        """Recover PROCESSING/FAILED queue items after crashes or uncertain outcomes.

        - If provider already paid (found by idempotency key): commit missing ledger entry.
        - If provider did NOT pay: safely return PROCESSING rows to PENDING.
        """
        conn = connect_ledger(self.db_path)
        try:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM refund_queue WHERE status IN ('PROCESSING', 'FAILED')"
                ).fetchall()
            ]
        finally:
            conn.close()

        recovered = 0
        requeued = 0
        for item in rows:
            idem_key = _idempotency_key_for(item)
            settled = self.provider.find_by_idempotency_key(idem_key)
            if settled:
                self._commit_payout(item, settled, note="recovered by in-flight reconciler")
                recovered += 1
            elif item["status"] == "PROCESSING":
                conn = connect_ledger(self.db_path)
                try:
                    now = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        "UPDATE refund_queue SET status = 'PENDING', locked_by = NULL, updated_at = ? WHERE refund_id = ? AND status = 'PROCESSING'",
                        (now, item["refund_id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
                requeued += 1

        return {"checked": len(rows), "recovered": recovered, "requeued": requeued}

    def run_until_empty(self) -> int:
        processed = 0
        while True:
            item = self.claim_next()
            if item is None:
                break
            self.process_one(item)
            processed += 1
        return processed
