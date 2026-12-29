"""Simulated payment provider with optional fault injection.

The provider supports idempotency keys *if the caller provides one*.
When `idempotency_key` is omitted (None), every call creates a brand-new payout!
"""
from __future__ import annotations

import csv
import random
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

DEFAULT_FX_PATH = Path(__file__).resolve().parent.parent / "data" / "fx_rates.csv"

PROVIDER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS provider_payouts (
    provider_ref TEXT PRIMARY KEY,
    refund_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    currency TEXT NOT NULL,
    usd_settled_cents INTEGER NOT NULL,
    fx_rate TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    settlement_date TEXT NOT NULL,
    settled_at TEXT NOT NULL,
    status TEXT NOT NULL
);
"""


def load_fx_rates(fx_path: Path | str = DEFAULT_FX_PATH) -> dict[str, Decimal]:
    rates: dict[str, Decimal] = {}
    with open(fx_path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rates[row["date"]] = Decimal(row["eur_to_usd"])
    return rates


class ProviderTimeoutError(TimeoutError):
    """Raised when the provider accepted a request but the response timed out."""


class ProviderSimulator:
    def __init__(
        self,
        db_path: Path | str,
        fx_rates: dict[str, Decimal] | None = None,
        timeout_rate: float = 0.0,
        slow_rate: float = 0.0,
        slow_delay_s: float = 0.05,
        seed: int = 42,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.fx_rates = fx_rates or (load_fx_rates() if DEFAULT_FX_PATH.exists() else {})
        self.timeout_rate = timeout_rate
        self.slow_rate = slow_rate
        self.slow_delay_s = slow_delay_s
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(PROVIDER_SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _to_usd_cents(self, amount_cents: int, currency: str, settlement_date: str) -> tuple[int, str]:
        if currency == "USD":
            return amount_cents, "1.0000"
        rate = self.fx_rates.get(settlement_date, Decimal("1.1000"))
        usd = (Decimal(amount_cents) / Decimal(100)) * rate
        usd_cents = int((usd * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return usd_cents, f"{rate:.4f}"

    def execute_refund(
        self,
        refund_id: str,
        order_id: str,
        customer_id: str,
        amount_cents: int,
        currency: str,
        idempotency_key: str | None = None,
        settled_at: str | None = None,
    ) -> dict:
        if self.slow_rate > 0 and self._rng.random() < self.slow_rate:
            time.sleep(self.slow_delay_s)

        ts = settled_at or datetime.now(timezone.utc).isoformat()
        settlement_date = ts[:10]
        usd_cents, fx_rate = self._to_usd_cents(amount_cents, currency, settlement_date)

        with self._lock:
            if idempotency_key:
                existing = self._conn.execute(
                    "SELECT * FROM provider_payouts WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    return dict(existing)

            provider_ref = f"prv_{uuid.uuid4().hex[:14]}"
            self._conn.execute(
                """
                INSERT INTO provider_payouts (
                    provider_ref, refund_id, order_id, customer_id,
                    amount_cents, currency, usd_settled_cents, fx_rate,
                    idempotency_key, settlement_date, settled_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider_ref,
                    refund_id,
                    order_id,
                    customer_id,
                    amount_cents,
                    currency,
                    usd_cents,
                    fx_rate,
                    idempotency_key,
                    settlement_date,
                    ts,
                    "SETTLED",
                ),
            )
            self._conn.commit()
            row = {
                "provider_ref": provider_ref,
                "refund_id": refund_id,
                "order_id": order_id,
                "customer_id": customer_id,
                "amount_cents": amount_cents,
                "currency": currency,
                "usd_settled_cents": usd_cents,
                "fx_rate": fx_rate,
                "idempotency_key": idempotency_key,
                "settlement_date": settlement_date,
                "settled_at": ts,
                "status": "SETTLED",
            }

        # Real-world failure: provider ALREADY committed the payout, response dropped!
        if self.timeout_rate > 0 and self._rng.random() < self.timeout_rate:
            raise ProviderTimeoutError(
                f"Timed out waiting for provider response (refund_id={refund_id})"
            )

        return row

    def find_by_idempotency_key(self, idempotency_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM provider_payouts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return dict(row) if row else None

    def list_payouts(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM provider_payouts ORDER BY settled_at").fetchall()
            return [dict(r) for r in rows]

    def total_usd_cents(self) -> int:
        with self._lock:
            val = self._conn.execute(
                "SELECT COALESCE(SUM(usd_settled_cents), 0) FROM provider_payouts WHERE status = 'SETTLED'"
            ).fetchone()[0]
            return int(val)
