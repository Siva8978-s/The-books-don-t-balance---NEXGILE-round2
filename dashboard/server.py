"""Zero-dependency local Read-Only Audit Dashboard server.

Uses Python standard library only (http.server + sqlite3 via scripts/reconcile.py).
Binds strictly to 127.0.0.1 and NEVER modifies data/ledger.db.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loadgen.run import run_scenario  # noqa: E402
from scripts.reconcile import reconcile  # noqa: E402

INDEX_HTML = Path(__file__).resolve().parent / "index.html"
REPORT_MD = ROOT / "REPORT.md"

_CACHE_LOCK = threading.Lock()
_RECONCILE_CACHE: dict | None = None

CAUSE_META = [
    ("dup_identical_timeout", "Identical double refunds", "Timeout retry · no idempotency key", "True Duplicate", "#E8633C"),
    ("dup_mismatch_timeout", "Mismatched double refunds", "Partial + full timeout retry", "True Duplicate", "#D97706"),
    ("worker_crash_missing_ledger", "Worker crash post-payout", "Paid once · missing ledger row", "Missing Ledger", "#4F56E5"),
    ("fx_stale_rate_eur", "EUR→USD stale FX rate", "Hardcoded 1.0800 vs fx_rates.csv", "FX Drift", "#7C5CFC"),
    ("utc_cutoff_timing", "Oct 31 UTC cut-off timing", "Settled Oct 31 · posted Nov 1", "Timing Only", "#059669"),
    ("mobile_double_tap", "Mobile checkout double-tap", "API ignored idempotency_key", "True Duplicate", "#E11D48"),
    ("unexplained", "Unexplained remainder", "Unattributed variance", "Unexplained", "#6B6573"),
]


def _get_reconcile_payload(force_refresh: bool = False) -> dict:
    global _RECONCILE_CACHE
    with _CACHE_LOCK:
        if _RECONCILE_CACHE is None or force_refresh:
            raw = reconcile(cutoff_date="2026-10-31")
            # Build enriched flattened evidence rows & dynamic customer tier stats
            evidence = []
            causes = []
            for key, title, subtitle, category, color in CAUSE_META:
                b = raw["buckets"][key]
                causes.append(
                    {
                        "key": key,
                        "title": title,
                        "subtitle": subtitle,
                        "category": category,
                        "color": color,
                        "cents": b["cents"],
                        "usd": b["usd"],
                        "tx_count": b["tx_count"],
                        "customer_count": b["customer_count"],
                    }
                )
                for tx in b["all_txns"]:
                    impact_cents = tx.get("extra_usd_cents", tx.get("diff_cents", tx.get("cents", 0)))
                    evidence.append(
                        {
                            "cause_key": key,
                            "cause_title": title,
                            "category": category,
                            "color": color,
                            "provider_ref": tx.get("provider_ref"),
                            "refund_id": tx.get("refund_id"),
                            "order_id": tx.get("order_id"),
                            "customer_id": tx.get("customer_id"),
                            "impact_cents": impact_cents,
                            "impact_usd": f"{Decimal(impact_cents) / Decimal(100):.2f}",
                            "details": tx,
                        }
                    )

            id_tx = raw["buckets"]["dup_identical_timeout"]["all_txns"]
            mm_tx = raw["buckets"]["dup_mismatch_timeout"]["all_txns"]
            mb_tx = raw["buckets"]["mobile_double_tap"]["all_txns"]

            tiers = {
                "identical_ge_500": {
                    "count": sum(1 for t in id_tx if t["extra_usd_cents"] >= 50000),
                    "usd": f"{Decimal(sum(t['extra_usd_cents'] for t in id_tx if t['extra_usd_cents'] >= 50000)) / 100:.2f}",
                },
                "identical_lt_500": {
                    "count": sum(1 for t in id_tx if t["extra_usd_cents"] < 50000),
                    "usd": f"{Decimal(sum(t['extra_usd_cents'] for t in id_tx if t['extra_usd_cents'] < 50000)) / 100:.2f}",
                },
                "mismatched": {
                    "count": len(mm_tx),
                    "usd": raw["buckets"]["dup_mismatch_timeout"]["usd"],
                },
                "mobile_dup": {
                    "count": len(mb_tx),
                    "usd": raw["buckets"]["mobile_double_tap"]["usd"],
                },
                "total_true_dup_customers": len(id_tx) + len(mm_tx) + len(mb_tx),
                "total_true_dup_usd": f"{Decimal(raw['buckets']['dup_identical_timeout']['cents'] + raw['buckets']['dup_mismatch_timeout']['cents'] + raw['buckets']['mobile_double_tap']['cents']) / 100:.2f}",
                "non_duplicate_usd": f"{Decimal(raw['buckets']['worker_crash_missing_ledger']['cents'] + raw['buckets']['fx_stale_rate_eur']['cents'] + raw['buckets']['utc_cutoff_timing']['cents']) / 100:.2f}",
            }

            # Read-only clawback total for side-by-side comparison
            from scripts.clawback import find_customers_to_charge

            naive_targets = find_customers_to_charge()
            naive_total_cents = sum(int(round(t["proposed_recharge_usd"] * 100)) for t in naive_targets)

            _RECONCILE_CACHE = {
                "cutoff_date": raw["cutoff_date"],
                "provider_settlement_rows": raw["provider_settlement_rows"],
                "matched_provider_rows": raw["matched_provider_rows"],
                "provider_oct_usd": f"{Decimal(raw['provider_oct_usd_cents']) / 100:.2f}",
                "ledger_oct_usd": f"{Decimal(raw['ledger_oct_usd_cents']) / 100:.2f}",
                "total_gap_usd": f"{Decimal(raw['total_gap_cents']) / 100:.2f}",
                "total_gap_cents": raw["total_gap_cents"],
                "unexplained_usd": f"{Decimal(raw['unexplained_cents']) / 100:.2f}",
                "balanced_exactly": raw["balanced_exactly"],
                "causes": causes,
                "evidence": evidence,
                "tiers": tiers,
                "clawback_audit": {
                    "naive_flagged_count": raw["clawback_audit"]["naive_flagged_count"],
                    "naive_total_usd": f"{Decimal(naive_total_cents) / 100:.2f}",
                    "legitimate_multi_order_false_positives": [
                        {
                            **fp,
                            "total_usd": f"{Decimal(fp['total_usd_cents']) / 100:.2f}",
                        }
                        for fp in raw["clawback_audit"]["legitimate_multi_order_false_positives"]
                    ],
                },
            }
        return _RECONCILE_CACHE


def _get_docs_payload() -> dict:
    cfo_note = ""
    if REPORT_MD.exists():
        text = REPORT_MD.read_text(encoding="utf-8")
        if "## 4. Note to the CFO" in text:
            cfo_note = text.split("## 4. Note to the CFO", 1)[1].split("---", 1)[0].strip()

    commits = []
    try:
        out = subprocess.check_output(
            ["git", "log", "--pretty=format:%h|%ad|%s", "--date=short", "-n", "25"],
            cwd=str(ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                commits.append({"hash": parts[0], "date": parts[1], "message": parts[2]})
    except Exception:
        pass

    return {
        "cfo_note": cfo_note,
        "cfo_word_count": len(cfo_note.split()) if cfo_note else 0,
        "commits": commits,
    }


class AuditHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return  # Keep console clean

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            html = INDEX_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/reconcile":
            force = "refresh=1" in (parsed.query or "")
            self._send_json(_get_reconcile_payload(force_refresh=force))
            return

        if parsed.path == "/api/docs":
            self._send_json(_get_docs_payload())
            return

        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/api/loadtest":
            self._send_json({"error": "Not found"}, status=404)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 8192)) if length > 0 else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
            orders = max(10, min(200, int(body.get("orders", 60))))
            workers = max(1, min(8, int(body.get("workers", 4))))
            timeout_rate = max(0.0, min(1.0, float(body.get("timeout_rate", 0.2))))
            slow_rate = max(0.0, min(1.0, float(body.get("slow_rate", 0.2))))
            crash_rate = max(0.0, min(1.0, float(body.get("crash_rate", 0.1))))
            dup_rate = max(0.0, min(1.0, float(body.get("duplicate_rate", 0.15))))
            run_recovery = bool(body.get("run_recovery", True))
            seed = int(body.get("seed", 7))

            result = run_scenario(
                num_orders=orders,
                num_workers=workers,
                timeout_rate=timeout_rate,
                slow_rate=slow_rate,
                crash_rate=crash_rate,
                duplicate_request_rate=dup_rate,
                seed=seed,
                run_recovery=run_recovery,
            )
            self._send_json(result)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": f"{type(exc).__name__}: {exc}"}, status=400)


def main() -> None:
    port = 8765
    if len(sys.argv) > 1:
        port = int(sys.argv[1])
    server = ThreadingHTTPServer(("127.0.0.1", port), AuditHandler)
    print(f"Audit Dashboard running (READ-ONLY) at http://127.0.0.1:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
