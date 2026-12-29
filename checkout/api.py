"""Checkout API accepting refund requests from web and mobile apps.

Fixes applied:
- Enforces idempotency_key deduplication inside a BEGIN IMMEDIATE transaction
  so mobile/web double-taps return the existing refund instead of queueing a second.
- Rejects refund requests that would exceed the order's remaining refundable amount
  across all non-FAILED refund records for that order.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from ledger.db import DEFAULT_LEDGER_PATH, connect_ledger


def submit_refund_request(
    order_id: str,
    customer_id: str,
    amount_cents: int,
    currency: str = "USD",
    channel: str = "web",
    idempotency_key: str | None = None,
    db_path: Path | str = DEFAULT_LEDGER_PATH,
) -> dict:
    if amount_cents <= 0:
        raise ValueError("Refund amount must be positive")
    if currency not in ("USD", "EUR"):
        raise ValueError(f"Unsupported currency: {currency}")

    now = datetime.now(timezone.utc).isoformat()
    refund_id = f"rfd_{uuid.uuid4().hex[:12]}"

    conn = connect_ledger(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT order_id, customer_id, original_amount_cents, currency FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not order:
            raise ValueError(f"Order not found: {order_id}")
        if order["customer_id"] != customer_id:
            raise PermissionError("Customer does not own this order")

        # 1. Enforce idempotency key deduplication atomically
        if idempotency_key:
            existing = conn.execute(
                "SELECT * FROM refund_queue WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                conn.rollback()
                return {
                    "refund_id": existing["refund_id"],
                    "order_id": existing["order_id"],
                    "customer_id": existing["customer_id"],
                    "amount_cents": existing["requested_amount_cents"],
                    "currency": existing["currency"],
                    "channel": existing["channel"],
                    "status": existing["status"],
                    "idempotency_key": existing["idempotency_key"],
                    "deduplicated": True,
                }

        # 2. Prevent over-refunding the same order across retries/channels
        committed_cents = conn.execute(
            """
            SELECT COALESCE(SUM(requested_amount_cents), 0)
            FROM refund_queue
            WHERE order_id = ? AND status != 'FAILED'
            """,
            (order_id,),
        ).fetchone()[0]
        if int(committed_cents) + amount_cents > int(order["original_amount_cents"]):
            raise ValueError(
                f"Refund of {amount_cents} cents exceeds remaining refundable balance for {order_id}"
            )

        conn.execute(
            """
            INSERT INTO refund_queue (
                refund_id, order_id, customer_id, requested_amount_cents,
                currency, channel, idempotency_key, status, attempts,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, ?)
            """,
            (refund_id, order_id, customer_id, amount_cents, currency, channel, idempotency_key, now, now),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "refund_id": refund_id,
        "order_id": order_id,
        "customer_id": customer_id,
        "amount_cents": amount_cents,
        "currency": currency,
        "channel": channel,
        "status": "PENDING",
        "idempotency_key": idempotency_key,
        "deduplicated": False,
    }
