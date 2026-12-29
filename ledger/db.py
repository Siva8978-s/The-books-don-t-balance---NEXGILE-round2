"""Ledger SQLite database schema and operations.

NOTE: Baseline implementation contains intentional defects matching the
synthetic assessment scenario (fixed in later stages).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

DEFAULT_LEDGER_PATH = Path(__file__).resolve().parent.parent / "data" / "ledger.db"

# Stale rate left in code from July 2026 — ignores data/fx_rates.csv!
STALE_EUR_TO_USD_RATE = 1.08

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'standard'
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    original_amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

CREATE TABLE IF NOT EXISTS refund_queue (
    refund_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    requested_amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    channel TEXT NOT NULL,
    idempotency_key TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    locked_by TEXT,
    provider_ref TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id TEXT PRIMARY KEY,
    refund_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    usd_amount_cents INTEGER NOT NULL,
    fx_rate_used TEXT NOT NULL,
    provider_ref TEXT,
    status TEXT NOT NULL,
    posted_at TEXT NOT NULL,
    posting_date TEXT NOT NULL,
    notes TEXT,
    FOREIGN KEY (order_id) REFERENCES orders(order_id),
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);

CREATE INDEX IF NOT EXISTS idx_ledger_refund_id ON ledger_entries(refund_id);
CREATE INDEX IF NOT EXISTS idx_ledger_provider_ref ON ledger_entries(provider_ref);
CREATE INDEX IF NOT EXISTS idx_ledger_posting_date ON ledger_entries(posting_date);
CREATE INDEX IF NOT EXISTS idx_ledger_order_id ON ledger_entries(order_id);
CREATE INDEX IF NOT EXISTS idx_queue_status ON refund_queue(status);
CREATE INDEX IF NOT EXISTS idx_queue_order_id ON refund_queue(order_id);
"""


def connect_ledger(db_path: Path | str = DEFAULT_LEDGER_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_ledger(db_path: Path | str = DEFAULT_LEDGER_PATH) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect_ledger(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


def convert_to_usd_cents(amount_cents: int, currency: str, tx_date: str | None = None) -> tuple[int, str]:
    """Convert refund amount in minor units to USD cents.

    Baseline bug: uses binary float with a hardcoded stale July EUR rate (1.08)
    instead of Decimal arithmetic with the transaction-date rate from fx_rates.csv.
    """
    if currency == "USD":
        return amount_cents, "1.0000"
    if currency == "EUR":
        usd_float = (amount_cents / 100.0) * STALE_EUR_TO_USD_RATE
        return int(round(usd_float * 100)), f"{STALE_EUR_TO_USD_RATE:.4f}"
    raise ValueError(f"Unsupported currency: {currency}")


def record_refund_entry(
    conn: sqlite3.Connection,
    entry_id: str,
    refund_id: str,
    order_id: str,
    customer_id: str,
    amount_cents: int,
    currency: str,
    provider_ref: str,
    posted_at: str | None = None,
    notes: str | None = None,
    entry_type: str = "REFUND",
    status: str = "SETTLED",
) -> int:
    ts = posted_at or datetime.now(timezone.utc).isoformat()
    posting_date = ts[:10]
    usd_cents, fx_rate_used = convert_to_usd_cents(amount_cents, currency, posting_date)
    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, refund_id, order_id, customer_id, entry_type,
            amount_cents, currency, usd_amount_cents, fx_rate_used,
            provider_ref, status, posted_at, posting_date, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            refund_id,
            order_id,
            customer_id,
            entry_type,
            amount_cents,
            currency,
            usd_cents,
            fx_rate_used,
            provider_ref,
            status,
            ts,
            posting_date,
            notes,
        ),
    )
    conn.commit()
    return usd_cents


def cents_to_decimal_str(cents: int) -> str:
    return f"{Decimal(cents) / Decimal(100):.2f}"
