"""Checkout API accepting refund requests from web and mobile apps.

Baseline defects:
- Ignores client idempotency_key on mobile/web double-taps, inserting a brand-new
  refund_id into refund_queue for the same order.
- Does not reject duplicate refund requests exceeding the original order amount.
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
        order = conn.execute(
            "SELECT order_id, customer_id, original_amount_cents, currency FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not order:
            raise ValueError(f"Order not found: {order_id}")
        if order["customer_id"] != customer_id:
            raise PermissionError("Customer does not own this order")

        # BUG: idempotency_key is stored for reference only and NOT enforced!
        # Duplicate taps from mobile/web create separate refund_queue rows.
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
    }
