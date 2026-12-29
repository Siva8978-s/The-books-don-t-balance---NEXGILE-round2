"""Read-only forensic reconciliation script for "The Books Don't Balance".

Cross-checks:
  - data/ledger.db (opened strictly READ-ONLY)
  - data/settlements/*.csv (all daily provider settlement files)
  - data/fx_rates.csv (daily EUR->USD rates)
  - logs/worker/*.log (worker logs correlated by refund_id)

Uses Decimal arithmetic exclusively (zero binary floating-point math).
Produces reproducible evidence accounting for every penny of the October gap.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import re
import sqlite3
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SETTLEMENTS_DIR = DATA_DIR / "settlements"
LOGS_DIR = ROOT / "logs" / "worker"
FX_PATH = DATA_DIR / "fx_rates.csv"
LEDGER_DB = DATA_DIR / "ledger.db"

REFUND_ID_RE = re.compile(r"refund_id=(rfd_\d+)")


def to_cents(amount_str: str) -> int:
    return int((Decimal(amount_str) * Decimal(100)).to_integral_exact())


def fmt_usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(Decimal(cents)) / Decimal(100):,.2f}"


def load_fx_rates(path: Path = FX_PATH) -> dict[str, Decimal]:
    rates: dict[str, Decimal] = {}
    with open(path, "r", newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rates[row["date"]] = Decimal(row["eur_to_usd"])
    return rates


def load_settlements(settlements_dir: Path = SETTLEMENTS_DIR) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(glob.glob(str(settlements_dir / "*.csv"))):
        with open(path, "r", newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                row["usd_settled_cents"] = to_cents(row["usd_settled_amount"])
                row["amount_cents"] = to_cents(row["amount"])
                rows.append(row)
    return rows


def load_worker_logs(logs_dir: Path = LOGS_DIR) -> dict[str, list[str]]:
    index: dict[str, list[str]] = defaultdict(list)
    for path in sorted(glob.glob(str(logs_dir / "*.log"))):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                m = REFUND_ID_RE.search(line)
                if m:
                    index[m.group(1)].append(line.strip())
    return index


def reconcile(cutoff_date: str = "2026-10-31") -> dict:
    fx_rates = load_fx_rates()
    settlements = load_settlements()
    log_index = load_worker_logs()

    # Open SQLite strictly read-only so forensic script cannot alter financial data
    db_uri = f"file:{LEDGER_DB.as_posix()}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        ledger_all = [dict(r) for r in conn.execute("SELECT * FROM ledger_entries").fetchall()]
        queue_all = [dict(r) for r in conn.execute("SELECT * FROM refund_queue").fetchall()]
        orders_by_id = {
            r["order_id"]: dict(r)
            for r in conn.execute("SELECT * FROM orders").fetchall()
        }
        customers_by_id = {
            r["customer_id"]: dict(r)
            for r in conn.execute("SELECT * FROM customers").fetchall()
        }
    finally:
        conn.close()

    ledger_by_provider_ref = {r["provider_ref"]: r for r in ledger_all if r["provider_ref"]}
    ledger_by_refund_id: dict[str, list[dict]] = defaultdict(list)
    ledger_by_order_id: dict[str, list[dict]] = defaultdict(list)
    for r in ledger_all:
        ledger_by_refund_id[r["refund_id"]].append(r)
        ledger_by_order_id[r["order_id"]].append(r)

    queue_by_refund_id = {r["refund_id"]: r for r in queue_all}

    provider_oct_cents = sum(r["usd_settled_cents"] for r in settlements if r["settlement_date"] <= cutoff_date)
    ledger_oct_cents = sum(r["usd_amount_cents"] for r in ledger_all if r["posting_date"] <= cutoff_date)
    total_gap_cents = provider_oct_cents - ledger_oct_cents

    # Bucket every settlement row deterministically by exact reference
    buckets = {
        "dup_identical_timeout": {"cents": 0, "txns": [], "customers": set()},
        "dup_mismatch_timeout": {"cents": 0, "txns": [], "customers": set()},
        "worker_crash_missing_ledger": {"cents": 0, "txns": [], "customers": set()},
        "fx_stale_rate_eur": {"cents": 0, "txns": [], "customers": set()},
        "utc_cutoff_timing": {"cents": 0, "txns": [], "customers": set()},
        "mobile_double_tap": {"cents": 0, "txns": [], "customers": set()},
        "unexplained": {"cents": 0, "txns": [], "customers": set()},
    }

    # Pre-group unmatched-by-provider_ref settlement rows
    matched_count = 0
    for s in settlements:
        if s["settlement_date"] > cutoff_date:
            continue

        prv = s["provider_ref"]
        rfd = s["refund_id"]
        oid = s["order_id"]
        cid = s["customer_id"]
        s_usd = s["usd_settled_cents"]
        led = ledger_by_provider_ref.get(prv)

        if led is not None:
            matched_count += 1
            if led["posting_date"] > cutoff_date:
                # Settled before/on cutoff, posted AFTER cutoff -> timing difference
                buckets["utc_cutoff_timing"]["cents"] += s_usd
                buckets["utc_cutoff_timing"]["txns"].append(
                    {"provider_ref": prv, "refund_id": rfd, "order_id": oid, "customer_id": cid, "cents": s_usd, "posted": led["posting_date"]}
                )
                buckets["utc_cutoff_timing"]["customers"].add(cid)
            elif s["currency"] == "EUR" and s_usd != led["usd_amount_cents"]:
                diff = s_usd - led["usd_amount_cents"]
                buckets["fx_stale_rate_eur"]["cents"] += diff
                buckets["fx_stale_rate_eur"]["txns"].append(
                    {
                        "provider_ref": prv,
                        "refund_id": rfd,
                        "customer_id": cid,
                        "settlement_date": s["settlement_date"],
                        "eur_cents": s["amount_cents"],
                        "provider_fx": s["fx_rate"],
                        "ledger_fx": led["fx_rate_used"],
                        "expected_fx": f"{fx_rates[s['settlement_date']]:.4f}",
                        "diff_cents": diff,
                    }
                )
                buckets["fx_stale_rate_eur"]["customers"].add(cid)
            elif s_usd != led["usd_amount_cents"]:
                diff = s_usd - led["usd_amount_cents"]
                buckets["unexplained"]["cents"] += diff
                buckets["unexplained"]["txns"].append({"provider_ref": prv, "refund_id": rfd, "cents": diff})
                buckets["unexplained"]["customers"].add(cid)
            continue

        # Settlement provider_ref is NOT in ledger_entries -> classify cause with log + queue evidence
        q = queue_by_refund_id.get(rfd)
        logs = log_index.get(rfd, [])
        same_rfd_ledger = ledger_by_refund_id.get(rfd, [])
        same_order_ledger = ledger_by_order_id.get(oid, [])
        has_timeout = any("PROVIDER_TIMEOUT" in ln for ln in logs)
        has_crash = any("WORKER_CRASH" in ln for ln in logs)
        has_mob_dup = any("DUPLICATE_ORDER_REFUND" in ln for ln in logs)

        if same_rfd_ledger and has_timeout:
            led_match = same_rfd_ledger[0]
            if led_match["amount_cents"] == s["amount_cents"]:
                key = "dup_identical_timeout"
            else:
                key = "dup_mismatch_timeout"
            buckets[key]["cents"] += s_usd
            buckets[key]["txns"].append(
                {
                    "provider_ref": prv,
                    "refund_id": rfd,
                    "order_id": oid,
                    "customer_id": cid,
                    "extra_usd_cents": s_usd,
                    "ledger_usd_cents": led_match["usd_amount_cents"],
                    "ledger_provider_ref": led_match["provider_ref"],
                    "order_amount_cents": orders_by_id[oid]["original_amount_cents"],
                }
            )
            buckets[key]["customers"].add(cid)
        elif not same_rfd_ledger and has_crash and q and q["status"] == "PROCESSING":
            buckets["worker_crash_missing_ledger"]["cents"] += s_usd
            buckets["worker_crash_missing_ledger"]["txns"].append(
                {
                    "provider_ref": prv,
                    "refund_id": rfd,
                    "order_id": oid,
                    "customer_id": cid,
                    "cents": s_usd,
                    "queue_status": q["status"],
                }
            )
            buckets["worker_crash_missing_ledger"]["customers"].add(cid)
        elif same_order_ledger and (has_mob_dup or (q and q["channel"] == "mobile")):
            buckets["mobile_double_tap"]["cents"] += s_usd
            buckets["mobile_double_tap"]["txns"].append(
                {
                    "provider_ref": prv,
                    "refund_id": rfd,
                    "order_id": oid,
                    "customer_id": cid,
                    "cents": s_usd,
                    "idempotency_key": q["idempotency_key"] if q else None,
                    "ledger_refund_id": same_order_ledger[0]["refund_id"],
                }
            )
            buckets["mobile_double_tap"]["customers"].add(cid)
        else:
            buckets["unexplained"]["cents"] += s_usd
            buckets["unexplained"]["txns"].append(
                {"provider_ref": prv, "refund_id": rfd, "order_id": oid, "customer_id": cid, "cents": s_usd}
            )
            buckets["unexplained"]["customers"].add(cid)

    # Identify false-positive customers flagged by Finance's naive clawback.py
    by_customer: dict[str, list[dict]] = defaultdict(list)
    for s in settlements:
        if s["settlement_date"] <= cutoff_date:
            by_customer[s["customer_id"]].append(s)

    naive_flagged = sorted(cid for cid, rows in by_customer.items() if len(rows) > 1)
    legitimate_multi_order = []
    for cid in naive_flagged:
        rows = by_customer[cid]
        order_ids = {r["order_id"] for r in rows}
        all_matched = all(r["provider_ref"] in ledger_by_provider_ref for r in rows)
        if len(order_ids) == len(rows) and all_matched:
            legitimate_multi_order.append(
                {
                    "customer_id": cid,
                    "full_name": customers_by_id[cid]["full_name"],
                    "order_ids": sorted(order_ids),
                    "total_usd_cents": sum(r["usd_settled_cents"] for r in rows),
                }
            )

    explained_cents = sum(v["cents"] for k, v in buckets.items() if k != "unexplained")
    unexplained_cents = buckets["unexplained"]["cents"]

    return {
        "cutoff_date": cutoff_date,
        "provider_settlement_rows": len(settlements),
        "matched_provider_rows": matched_count,
        "provider_oct_usd_cents": provider_oct_cents,
        "ledger_oct_usd_cents": ledger_oct_cents,
        "total_gap_cents": total_gap_cents,
        "explained_cents": explained_cents,
        "unexplained_cents": unexplained_cents,
        "balanced_exactly": (explained_cents + unexplained_cents) == total_gap_cents,
        "buckets": {
            k: {
                "cents": v["cents"],
                "usd": f"{Decimal(v['cents']) / 100:.2f}",
                "tx_count": len(v["txns"]),
                "customer_count": len(v["customers"]),
                "sample_txns": v["txns"][:3],
                "all_txns": v["txns"],
            }
            for k, v in buckets.items()
        },
        "clawback_audit": {
            "naive_flagged_count": len(naive_flagged),
            "legitimate_multi_order_false_positives": legitimate_multi_order,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Forensic reconciliation of provider settlements vs ledger")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument("--cutoff", default="2026-10-31")
    args = parser.parse_args()

    res = reconcile(cutoff_date=args.cutoff)
    if args.json:
        # Omit huge all_txns list from concise stdout JSON
        out = dict(res)
        out["buckets"] = {
            k: {kk: vv for kk, vv in v.items() if kk != "all_txns"}
            for k, v in res["buckets"].items()
        }
        print(json.dumps(out, indent=2))
        return

    print(f"=== FORENSIC RECONCILIATION (cut-off {res['cutoff_date']}) ===")
    print(f"Provider Oct USD : {fmt_usd(res['provider_oct_usd_cents'])} ({res['provider_settlement_rows']} rows)")
    print(f"Ledger Oct USD   : {fmt_usd(res['ledger_oct_usd_cents'])}")
    print(f"Total Gap        : {fmt_usd(res['total_gap_cents'])}")
    print("-" * 92)
    labels = {
        "dup_identical_timeout": "1. Identical double refunds (timeout retry, no idem key)",
        "dup_mismatch_timeout": "2. Mismatched double refunds (partial + full retry)",
        "worker_crash_missing_ledger": "3. Worker crash post-payout, pre-ledger write",
        "fx_stale_rate_eur": "4. EUR->USD stale rate (1.0800 vs fx_rates.csv)",
        "utc_cutoff_timing": "5. Oct 31 UTC cut-off timing (posted 2026-11-01)",
        "mobile_double_tap": "6. Mobile double-tap (API ignored idem key)",
        "unexplained": "7. Unexplained remainder",
    }
    print(f"{'Cause':<58} {'Txns':>6} {'Custs':>6} {'Amount':>14}")
    print("-" * 92)
    for k, label in labels.items():
        b = res["buckets"][k]
        print(f"{label:<58} {b['tx_count']:>6} {b['customer_count']:>6} {fmt_usd(b['cents']):>14}")
    print("-" * 92)
    total_check = res["explained_cents"] + res["unexplained_cents"]
    print(f"{'SUM OF ALL CAUSES':<58} {'':>6} {'':>6} {fmt_usd(total_check):>14}")
    print(f"Balances exactly to gap? {res['balanced_exactly']}")
    print()
    ca = res["clawback_audit"]
    print(f"Finance naive clawback.py flags {ca['naive_flagged_count']} customers.")
    print(f"Innocent VIP false positives (2 legitimate separate orders): {len(ca['legitimate_multi_order_false_positives'])}")
    for fp in ca["legitimate_multi_order_false_positives"]:
        print(f"  - {fp['customer_id']} ({fp['full_name']}) orders={fp['order_ids']} total={fmt_usd(fp['total_usd_cents'])}")


if __name__ == "__main__":
    main()
