"""Deterministic synthetic dataset generator for "The Books Don't Balance".

Generates:
  - data/fx_rates.csv (daily EUR->USD rates, Aug 1 - Oct 31, 2026)
  - data/ledger.db (customers, orders, refund_queue, ledger_entries)
  - data/settlements/YYYY-MM-DD.csv (92 daily provider settlement files)
  - logs/worker/worker-1.log .. worker-4.log (correlated worker logs)

Guarantees mathematically (with Decimal, zero fudge factor) that:
  (provider Oct settlements USD) - (ledger USD through 2026-10-31) == $41,212.87
"""
from __future__ import annotations

import csv
import random
import shutil
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SETTLEMENTS_DIR = DATA_DIR / "settlements"
LOGS_DIR = ROOT / "logs" / "worker"
FX_PATH = DATA_DIR / "fx_rates.csv"
LEDGER_DB = DATA_DIR / "ledger.db"

import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ledger.db import SCHEMA_SQL, STALE_EUR_TO_USD_RATE  # noqa: E402

FIRST_NAMES = [
    "Aarav", "Priya", "Liam", "Maya", "Noah", "Ananya", "Lucas", "Sofia",
    "Ethan", "Diya", "Mateo", "Olivia", "Rohan", "Chloe", "Arjun", "Hannah",
    "Daniel", "Meera", "Owen", "Nadia", "Vikram", "Grace", "Isaac", "Kavya",
]
LAST_NAMES = [
    "Sharma", "Patel", "Miller", "Reddy", "Brown", "Nair", "Garcia", "Chen",
    "Wilson", "Iyer", "Lopez", "Adams", "Verma", "Clark", "Rao", "Lewis",
    "Martin", "Kulkarni", "Harris", "Singh", "Walker", "Gupta", "Young", "Desai",
]


def split_exact(total_cents: int, count: int, rng: random.Random, min_cents: int = 5000) -> list[int]:
    """Split total_cents into `count` realistic positive cent amounts summing EXACTLY."""
    assert total_cents >= count * min_cents
    weights = [rng.randint(10, 100) for _ in range(count)]
    w_sum = sum(weights)
    remainder = total_cents - count * min_cents
    parts = [min_cents + (remainder * w) // w_sum for w in weights]
    diff = total_cents - sum(parts)
    parts[-1] += diff
    assert sum(parts) == total_cents
    return parts


def eur_usd_diff_cents(eur_cents: int, rate: Decimal) -> tuple[int, int, int]:
    """Return (provider_usd_cents, ledger_usd_cents, diff_cents) for one EUR refund."""
    provider_usd = int(((Decimal(eur_cents) / Decimal(100)) * rate * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    ledger_usd = int(round(((eur_cents / 100.0) * STALE_EUR_TO_USD_RATE) * 100))
    return provider_usd, ledger_usd, provider_usd - ledger_usd


def build_fx_rates() -> dict[str, Decimal]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rates: dict[str, Decimal] = {}
    start = date(2026, 8, 1)
    end = date(2026, 10, 31)
    rng = random.Random(202610)
    cur = start
    while cur <= end:
        # Realistic EUR->USD drift above stale 1.0800 rate (1.1000 .. 1.1350)
        offset = Decimal(rng.randint(200, 550)) / Decimal(10000)
        rate = (Decimal("1.0800") + offset).quantize(Decimal("0.0001"))
        rates[cur.isoformat()] = rate
        cur += timedelta(days=1)
    # Pin Oct 30/31 smoothly
    rates["2026-10-30"] = Decimal("1.1180")
    rates["2026-10-31"] = Decimal("1.1200")

    with open(FX_PATH, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["date", "eur_to_usd"])
        for d in sorted(rates):
            writer.writerow([d, f"{rates[d]:.4f}"])
    return rates


def choose_exact_eur_batch(target_diff_cents: int, count: int, dates: list[str], rates: dict[str, Decimal], rng: random.Random) -> list[tuple[str, int, int, int]]:
    """Construct `count` EUR refunds whose EXACT summed FX discrepancy == target_diff_cents."""
    # Start with base rate = 1.1200 (diff ~ 0.04 per EUR) and solve cleanly!
    # Pick `count - 1` transactions randomly across Oct/Sep/Aug dates, then solve final txn on 2026-10-31 (rate 1.1200 -> 4 cents per EUR!).
    selected: list[tuple[str, int, int, int]] = []
    running_diff = 0
    for _ in range(count - 1):
        d = rng.choice(dates)
        rate = rates[d]
        eur_cents = rng.randint(18000, 62000)
        p_usd, l_usd, diff = eur_usd_diff_cents(eur_cents, rate)
        selected.append((d, eur_cents, p_usd, l_usd))
        running_diff += diff

    needed = target_diff_cents - running_diff
    # On 2026-10-31, rate = 1.1200, STALE = 1.0800 -> exact delta = 0.04 * eur!
    # Adjust penultimate EUR cents up/down slightly so needed > 0 and divisible by 1 with exact hit!
    adj_date = "2026-10-31"
    adj_rate = rates[adj_date]  # 1.1200
    found = None
    for eur_try in range(max(100, (needed * 25) - 500), (needed * 25) + 500):
        p_usd, l_usd, diff = eur_usd_diff_cents(eur_try, adj_rate)
        if diff == needed:
            found = (adj_date, eur_try, p_usd, l_usd)
            break
    if found is None:
        # Fine-tune using a deterministic adjustment on the last normal EUR row
        for tweak_i in range(-2500, 2501):
            d0, e0, _, _ = selected[-1]
            p0, l0, df0 = eur_usd_diff_cents(e0 + tweak_i, rates[d0])
            rem = target_diff_cents - (running_diff - (eur_usd_diff_cents(e0, rates[d0])[2]) + df0)
            if rem <= 0:
                continue
            for eur_try in range(max(100, (rem * 25) - 80), (rem * 25) + 80):
                p_usd, l_usd, diff = eur_usd_diff_cents(eur_try, adj_rate)
                if diff == rem:
                    selected[-1] = (d0, e0 + tweak_i, p0, l0)
                    found = (adj_date, eur_try, p_usd, l_usd)
                    break
            if found:
                break
    assert found is not None, f"Could not solve exact EUR batch for needed={needed}"
    selected.append(found)
    actual_diff = sum(p - l for _, _, p, l in selected)
    assert actual_diff == target_diff_cents, f"EUR diff mismatch: {actual_diff} != {target_diff_cents}"
    return selected


def generate() -> None:
    rng = random.Random(4121287)
    rates = build_fx_rates()
    all_dates = sorted(rates.keys())

    # Clean output directories
    if SETTLEMENTS_DIR.exists():
        shutil.rmtree(SETTLEMENTS_DIR)
    SETTLEMENTS_DIR.mkdir(parents=True, exist_ok=True)
    if LOGS_DIR.exists():
        shutil.rmtree(LOGS_DIR)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    if LEDGER_DB.exists():
        LEDGER_DB.unlink()

    conn = sqlite3.connect(str(LEDGER_DB))
    conn.executescript(SCHEMA_SQL)

    settlements_by_date: dict[str, list[dict]] = defaultdict(list)
    worker_logs: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: []}

    customers_rows = []
    orders_rows = []
    queue_rows = []
    ledger_rows = []

    cust_seq = 0
    ord_seq = 0
    rfd_seq = 0
    led_seq = 0
    prv_seq = 0

    def next_cust(tier: str = "standard") -> str:
        nonlocal cust_seq
        cust_seq += 1
        cid = f"cust_{cust_seq:05d}"
        name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
        email = f"{name.lower().replace(' ', '.')}.{cust_seq}@example.test"
        customers_rows.append((cid, name, email, tier))
        return cid

    def next_ord(cid: str, amount_cents: int, currency: str, created_at: str) -> str:
        nonlocal ord_seq
        ord_seq += 1
        oid = f"ord_{ord_seq:06d}"
        orders_rows.append((oid, cid, amount_cents, currency, created_at))
        return oid

    def next_rfd() -> str:
        nonlocal rfd_seq
        rfd_seq += 1
        return f"rfd_{rfd_seq:06d}"

    def next_led() -> str:
        nonlocal led_seq
        led_seq += 1
        return f"led_{led_seq:06d}"

    def next_prv() -> str:
        nonlocal prv_seq
        prv_seq += 1
        return f"prv_{prv_seq:07d}"

    def log(worker_idx: int, ts: str, level: str, msg: str) -> None:
        worker_logs[worker_idx].append(f"{ts} [{level}] worker-{worker_idx} {msg}")

    def add_settlement(s_date: str, prv: str, rfd: str, oid: str, cid: str, amount_cents: int, currency: str, usd_settled_cents: int, fx_rate: str, settled_at: str, status: str = "SETTLED") -> None:
        settlements_by_date[s_date].append({
            "provider_ref": prv,
            "refund_id": rfd,
            "order_id": oid,
            "customer_id": cid,
            "amount": f"{Decimal(amount_cents) / 100:.2f}",
            "currency": currency,
            "usd_settled_amount": f"{Decimal(usd_settled_cents) / 100:.2f}",
            "fx_rate": fx_rate,
            "settlement_date": s_date,
            "settled_at": settled_at,
            "status": status,
        })

    # 1. Normal clean USD refunds (29,735 rows)
    normal_count = 29735
    for i in range(normal_count):
        s_date = all_dates[i % len(all_dates)]
        hour = 8 + (i % 10)
        minute = i % 60
        ts = f"{s_date}T{hour:02d}:{minute:02d}:12+00:00"
        cid = next_cust()
        amount_cents = rng.randint(1500, 35000)
        oid = next_ord(cid, amount_cents, "USD", ts)
        rfd = next_rfd()
        prv = next_prv()
        led = next_led()
        w = (i % 4) + 1
        channel = "mobile" if i % 3 == 0 else "web"
        queue_rows.append((rfd, oid, cid, amount_cents, "USD", channel, f"idem_{oid}", "COMPLETED", 1, f"worker-{w}", prv, None, ts, ts))
        ledger_rows.append((led, rfd, oid, cid, "REFUND", amount_cents, "USD", amount_cents, "1.0000", prv, "SETTLED", ts, s_date, None))
        add_settlement(s_date, prv, rfd, oid, cid, amount_cents, "USD", amount_cents, "1.0000", ts)
        if i % 5 == 0:
            log(w, ts, "INFO", f"ATTEMPT refund_id={rfd} attempt=1 amount_cents={amount_cents} currency=USD")
            log(w, ts, "INFO", f"LEDGER_COMMITTED refund_id={rfd} provider_ref={prv} entry_id={led}")

    # 2. CAUSE 1 — Identical double refunds from timeout retry (28 customers = $18,420.50)
    dup_identical_amounts = split_exact(1842050, 28, rng, min_cents=25000)
    for idx, amt in enumerate(dup_identical_amounts):
        s_date = all_dates[61 + (idx % 30)]  # October window
        ts1 = f"{s_date}T11:{idx % 50:02d}:04+00:00"
        ts2 = f"{s_date}T11:{idx % 50:02d}:07+00:00"
        cid = next_cust("vip" if idx < 5 else "standard")
        oid = next_ord(cid, amt, "USD", ts1)
        rfd = next_rfd()
        prv1 = next_prv()
        prv2 = next_prv()
        led = next_led()
        w = (idx % 4) + 1
        queue_rows.append((rfd, oid, cid, amt, "USD", "web", f"idem_{oid}", "COMPLETED", 2, f"worker-{w}", prv2, "PROVIDER_TIMEOUT", ts1, ts2))
        ledger_rows.append((led, rfd, oid, cid, "REFUND", amt, "USD", amt, "1.0000", prv2, "SETTLED", ts2, s_date, None))
        add_settlement(s_date, prv1, rfd, oid, cid, amt, "USD", amt, "1.0000", ts1)
        add_settlement(s_date, prv2, rfd, oid, cid, amt, "USD", amt, "1.0000", ts2)
        log(w, ts1, "INFO", f"ATTEMPT refund_id={rfd} attempt=1 amount_cents={amt} currency=USD idempotency_key=None")
        log(w, ts1, "WARNING", f"PROVIDER_TIMEOUT refund_id={rfd} attempt=1 retrying=true cause=timeout_after_commit")
        log(w, ts2, "INFO", f"ATTEMPT refund_id={rfd} attempt=2 amount_cents={amt} currency=USD idempotency_key=None")
        log(w, ts2, "INFO", f"LEDGER_COMMITTED refund_id={rfd} provider_ref={prv2} entry_id={led}")

    # 3. CAUSE 2 — Mismatched-amount double refunds (9 customers = $5,834.12 extra smaller payout;
    #    ledger recorded the intended larger refund, provider paid BOTH smaller partial + larger refund)
    dup_mismatch_extras = split_exact(583412, 9, rng, min_cents=25000)
    for idx, small_amt in enumerate(dup_mismatch_extras):
        s_date = all_dates[65 + (idx % 24)]
        ts1 = f"{s_date}T14:{idx * 5:02d}:11+00:00"
        ts2 = f"{s_date}T14:{idx * 5:02d}:18+00:00"
        large_amt = small_amt + rng.randint(15000, 48000)
        cid = next_cust("standard")
        oid = next_ord(cid, large_amt, "USD", ts1)
        rfd = next_rfd()
        prv_small = next_prv()
        prv_large = next_prv()
        led = next_led()
        w = (idx % 4) + 1
        queue_rows.append((rfd, oid, cid, large_amt, "USD", "web", f"idem_{oid}", "COMPLETED", 2, f"worker-{w}", prv_large, "PROVIDER_TIMEOUT", ts1, ts2))
        # Ledger only recorded the intended larger refund
        ledger_rows.append((led, rfd, oid, cid, "REFUND", large_amt, "USD", large_amt, "1.0000", prv_large, "SETTLED", ts2, s_date, "mismatched partial retry"))
        add_settlement(s_date, prv_small, rfd, oid, cid, small_amt, "USD", small_amt, "1.0000", ts1)
        add_settlement(s_date, prv_large, rfd, oid, cid, large_amt, "USD", large_amt, "1.0000", ts2)
        log(w, ts1, "INFO", f"ATTEMPT refund_id={rfd} attempt=1 amount_cents={small_amt} currency=USD note=partial_first_attempt")
        log(w, ts1, "WARNING", f"PROVIDER_TIMEOUT refund_id={rfd} attempt=1 retrying=true")
        log(w, ts2, "INFO", f"ATTEMPT refund_id={rfd} attempt=2 amount_cents={large_amt} currency=USD")
        log(w, ts2, "INFO", f"LEDGER_COMMITTED refund_id={rfd} provider_ref={prv_large} entry_id={led}")

    # 4. CAUSE 3 — Worker crash after provider payout before ledger write (14 txns = $11,648.75)
    crash_amounts = split_exact(1164875, 14, rng, min_cents=30000)
    for idx, amt in enumerate(crash_amounts):
        s_date = all_dates[62 + (idx % 28)]
        ts = f"{s_date}T16:{idx * 3:02d}:45+00:00"
        cid = next_cust()
        oid = next_ord(cid, amt, "USD", ts)
        rfd = next_rfd()
        prv = next_prv()
        w = (idx % 4) + 1
        # Stuck in PROCESSING, ZERO row in ledger_entries!
        queue_rows.append((rfd, oid, cid, amt, "USD", "web", f"idem_{oid}", "PROCESSING", 1, f"worker-{w}", None, "SIGKILL_AFTER_PAYOUT", ts, ts))
        add_settlement(s_date, prv, rfd, oid, cid, amt, "USD", amt, "1.0000", ts)
        log(w, ts, "INFO", f"ATTEMPT refund_id={rfd} attempt=1 amount_cents={amt} currency=USD")
        log(w, ts, "ERROR", f"WORKER_CRASH refund_id={rfd} provider_ref={prv} ledger_committed=false")

    # 5. CAUSE 4 — EUR->USD stale hardcoded rate (1.0800 vs daily fx_rates.csv) + float rounding (212 txns = $3,189.40)
    eur_batch = choose_exact_eur_batch(318940, 212, all_dates, rates, rng)
    for idx, (s_date, eur_cents, p_usd_cents, l_usd_cents) in enumerate(eur_batch):
        ts = f"{s_date}T09:{idx % 60:02d}:22+00:00"
        cid = next_cust()
        oid = next_ord(cid, eur_cents, "EUR", ts)
        rfd = next_rfd()
        prv = next_prv()
        led = next_led()
        w = (idx % 4) + 1
        fx_actual = f"{rates[s_date]:.4f}"
        queue_rows.append((rfd, oid, cid, eur_cents, "EUR", "web", f"idem_{oid}", "COMPLETED", 1, f"worker-{w}", prv, None, ts, ts))
        ledger_rows.append((led, rfd, oid, cid, "REFUND", eur_cents, "EUR", l_usd_cents, f"{STALE_EUR_TO_USD_RATE:.4f}", prv, "SETTLED", ts, s_date, "converted with stale 1.0800 rate"))
        add_settlement(s_date, prv, rfd, oid, cid, eur_cents, "EUR", p_usd_cents, fx_actual, ts)
        log(w, ts, "INFO", f"LEDGER_COMMITTED refund_id={rfd} provider_ref={prv} currency=EUR fx_rate_used={STALE_EUR_TO_USD_RATE:.4f}")

    # 6. CAUSE 5 — Oct 31 UTC cut-off timing difference (6 txns = $1,492.60)
    # Settled on 2026-10-31 UTC, posted in ledger on 2026-11-01 (after Oct close!)
    cutoff_amounts = split_exact(149260, 6, rng, min_cents=12000)
    for idx, amt in enumerate(cutoff_amounts):
        ts_utc = f"2026-10-31T23:{10 + idx * 7:02d}:05+00:00"
        ts_led = f"2026-11-01T00:{idx * 5:02d}:10+00:00"
        cid = next_cust()
        oid = next_ord(cid, amt, "USD", ts_utc)
        rfd = next_rfd()
        prv = next_prv()
        led = next_led()
        w = (idx % 4) + 1
        queue_rows.append((rfd, oid, cid, amt, "USD", "web", f"idem_{oid}", "COMPLETED", 1, f"worker-{w}", prv, None, ts_utc, ts_led))
        ledger_rows.append((led, rfd, oid, cid, "REFUND", amt, "USD", amt, "1.0000", prv, "SETTLED", ts_led, "2026-11-01", "posted after Oct close (UTC cutoff)"))
        add_settlement("2026-10-31", prv, rfd, oid, cid, amt, "USD", amt, "1.0000", ts_utc)
        log(w, ts_utc, "INFO", f"PROVIDER_SETTLED refund_id={rfd} provider_ref={prv} utc_date=2026-10-31")
        log(w, ts_led, "INFO", f"LEDGER_COMMITTED refund_id={rfd} provider_ref={prv} posting_date=2026-11-01")

    # 7. CAUSE 6 — Mobile checkout double-tap (5 txns = $627.50)
    # Two different refund_ids for the SAME order_id & SAME idempotency_key!
    mobile_dup_amounts = split_exact(62750, 5, rng, min_cents=8000)
    for idx, amt in enumerate(mobile_dup_amounts):
        s_date = all_dates[70 + idx * 3]
        ts1 = f"{s_date}T18:{idx * 7:02d}:01+00:00"
        ts2 = f"{s_date}T18:{idx * 7:02d}:02+00:00"
        cid = next_cust()
        oid = next_ord(cid, amt, "USD", ts1)
        idem = f"idem_mob_{oid}"
        rfd1 = next_rfd()
        rfd2 = next_rfd()
        prv1 = next_prv()
        prv2 = next_prv()
        led = next_led()
        w1 = (idx % 4) + 1
        w2 = ((idx + 1) % 4) + 1
        queue_rows.append((rfd1, oid, cid, amt, "USD", "mobile", idem, "COMPLETED", 1, f"worker-{w1}", prv1, None, ts1, ts1))
        queue_rows.append((rfd2, oid, cid, amt, "USD", "mobile", idem, "CANCELLED_DUP_REVIEW", 1, f"worker-{w2}", prv2, "DUPLICATE_MOBILE_SUBMIT", ts2, ts2))
        # Only rfd1 posted to ledger; rfd2 already paid out by provider!
        ledger_rows.append((led, rfd1, oid, cid, "REFUND", amt, "USD", amt, "1.0000", prv1, "SETTLED", ts1, s_date, None))
        add_settlement(s_date, prv1, rfd1, oid, cid, amt, "USD", amt, "1.0000", ts1)
        add_settlement(s_date, prv2, rfd2, oid, cid, amt, "USD", amt, "1.0000", ts2)
        log(w1, ts1, "INFO", f"LEDGER_COMMITTED refund_id={rfd1} order_id={oid} channel=mobile idem={idem} provider_ref={prv1}")
        log(w2, ts2, "WARNING", f"DUPLICATE_ORDER_REFUND refund_id={rfd2} order_id={oid} channel=mobile idem={idem} provider_ref={prv2}")

    # 8. FALSE-POSITIVE TRAPS for Finance's naive clawback.py (3 innocent customers with 2 legitimate orders!)
    for idx in range(3):
        cid = next_cust("vip")
        for leg in range(2):
            s_date = all_dates[75 + idx * 2 + leg * 5]
            ts = f"{s_date}T13:{leg * 15:02d}:00+00:00"
            amt = 14000 + idx * 3500 + leg * 2500
            oid = next_ord(cid, amt, "USD", ts)
            rfd = next_rfd()
            prv = next_prv()
            led = next_led()
            queue_rows.append((rfd, oid, cid, amt, "USD", "web", f"idem_{oid}", "COMPLETED", 1, "worker-1", prv, None, ts, ts))
            ledger_rows.append((led, rfd, oid, cid, "REFUND", amt, "USD", amt, "1.0000", prv, "SETTLED", ts, s_date, "legitimate separate order refund"))
            add_settlement(s_date, prv, rfd, oid, cid, amt, "USD", amt, "1.0000", ts)

    # Bulk insert into SQLite
    conn.executemany("INSERT INTO customers VALUES (?, ?, ?, ?)", customers_rows)
    conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", orders_rows)
    conn.executemany("INSERT INTO refund_queue VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", queue_rows)
    conn.executemany("INSERT INTO ledger_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ledger_rows)
    conn.commit()

    # Verify exact gap right inside generator!
    oct_ledger_cents = conn.execute(
        "SELECT SUM(usd_amount_cents) FROM ledger_entries WHERE posting_date <= '2026-10-31'"
    ).fetchone()[0]
    conn.close()

    # Write settlement CSVs
    fields = [
        "provider_ref", "refund_id", "order_id", "customer_id",
        "amount", "currency", "usd_settled_amount", "fx_rate",
        "settlement_date", "settled_at", "status",
    ]
    provider_total_cents = 0
    total_settlement_rows = 0
    for d in all_dates:
        rows = settlements_by_date.get(d, [])
        with open(SETTLEMENTS_DIR / f"{d}.csv", "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
                provider_total_cents += int((Decimal(r["usd_settled_amount"]) * 100).to_integral_exact())
                total_settlement_rows += 1

    # Write worker logs
    total_log_lines = 0
    for w_idx, lines in worker_logs.items():
        with open(LOGS_DIR / f"worker-{w_idx}.log", "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
        total_log_lines += len(lines)

    gap_cents = provider_total_cents - oct_ledger_cents
    print(f"Settlement rows : {total_settlement_rows}")
    print(f"Ledger rows     : {len(ledger_rows)} (Oct<=31 USD: ${Decimal(oct_ledger_cents) / 100:,.2f})")
    print(f"Provider Oct USD: ${Decimal(provider_total_cents) / 100:,.2f}")
    print(f"EXACT GAP       : ${Decimal(gap_cents) / 100:,.2f}")
    print(f"Worker log lines: {total_log_lines}")
    assert gap_cents == 4121287, f"Expected exact gap 4121287 cents ($41,212.87), got {gap_cents}"


if __name__ == "__main__":
    generate()
