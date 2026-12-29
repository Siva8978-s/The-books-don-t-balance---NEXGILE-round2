"""Ledger SQLite database schema and operations.

Fixes applied (Approach A — minimal in-place reliability, zero new deps):
- EUR->USD conversion uses exact Decimal arithmetic (ROUND_HALF_UP) with daily
  transaction-date rates from data/fx_rates.csv instead of hardcoded 1.08 float.
- commit_completed_refund() writes ledger_entries and marks refund_queue COMPLETED
  atomically inside ONE BEGIN IMMEDIATE transaction (unique provider_ref guard).
- init_ledger() adds idempotency/provider_ref unique indexes on new/test DBs without
  mutating historical production data/ledger.db.
"""
from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path

DEFAULT_LEDGER_PATH = Path(__file__).resolve().parent.parent / "data" / "ledger.db"
DEFAULT_FX_PATH = Path(__file__).resolve().parent.parent / "data" / "fx_rates.csv"

# Retained only as historical constant documenting the baseline defect (do NOT use)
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

SAFETY_INDEXES_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_idem_unique
    ON refund_queue(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_provider_ref_unique
    ON ledger_entries(provider_ref)
    WHERE provider_ref IS NOT NULL;
"""


@lru_cache(maxsize=4)
def _load_fx_rates_cached(fx_path_str: str) -> dict[str, Decimal]:
    path = Path(fx_path_str)
    if not path.exists():
        return {}
    rates: dict[str, Decimal] = {}
    with open(path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rates[row["date"]] = Decimal(row["eur_to_usd"])
    return rates


def connect_ledger(db_path: Path | str = DEFAULT_LEDGER_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_ledger(db_path: Path | str = DEFAULT_LEDGER_PATH) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect_ledger(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(SAFETY_INDEXES_SQL)
        conn.commit()
    finally:
        conn.close()


def convert_to_usd_cents(
    amount_cents: int,
    currency: str,
    tx_date: str | None = None,
    fx_rates: dict[str, Decimal] | None = None,
    fx_path: Path | str = DEFAULT_FX_PATH,
) -> tuple[int, str]:
    """Convert refund amount in minor units to USD cents using exact Decimal math."""
    if currency == "USD":
        return amount_cents, "1.0000"
    if currency == "EUR":
        date_key = tx_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        table = fx_rates if fx_rates is not None else _load_fx_rates_cached(str(fx_path))
        if date_key not in table:
            raise ValueError(f"Missing EUR->USD FX rate for date {date_key}")
        rate = Decimal(str(table[date_key]))
        usd = (Decimal(amount_cents) / Decimal(100)) * rate
        usd_cents = int((usd * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return usd_cents, f"{rate:.4f}"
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
    fx_rates: dict[str, Decimal] | None = None,
    commit: bool = True,
) -> int:
    ts = posted_at or datetime.now(timezone.utc).isoformat()
    posting_date = ts[:10]
    usd_cents, fx_rate_used = convert_to_usd_cents(
        amount_cents, currency, posting_date, fx_rates=fx_rates
    )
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
    if commit:
        conn.commit()
    return usd_cents


def commit_completed_refund(
    db_path: Path | str,
    entry_id: str,
    refund_id: str,
    order_id: str,
    customer_id: str,
    amount_cents: int,
    currency: str,
    provider_ref: str,
    settled_at: str,
    fx_rates: dict[str, Decimal] | None = None,
    notes: str | None = None,
) -> tuple[bool, int]:
    """Atomically insert ledger entry (if provider_ref not yet recorded) and mark queue COMPLETED.

    Returns (inserted_new_entry, usd_amount_cents).
    """
    conn = connect_ledger(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT usd_amount_cents FROM ledger_entries WHERE provider_ref = ?",
            (provider_ref,),
        ).fetchone()
        if existing:
            usd_cents = int(existing["usd_amount_cents"])
            inserted = False
        else:
            usd_cents = record_refund_entry(
                conn=conn,
                entry_id=entry_id,
                refund_id=refund_id,
                order_id=order_id,
                customer_id=customer_id,
                amount_cents=amount_cents,
                currency=currency,
                provider_ref=provider_ref,
                posted_at=settled_at,
                notes=notes,
                fx_rates=fx_rates,
                commit=False,
            )
            inserted = True

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE refund_queue
            SET status = 'COMPLETED', provider_ref = ?, last_error = NULL, updated_at = ?
            WHERE refund_id = ?
            """,
            (provider_ref, now, refund_id),
        )
        conn.commit()
        return inserted, usd_cents
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cents_to_decimal_str(cents: int) -> str:
    return f"{Decimal(cents) / Decimal(100):.2f}"
