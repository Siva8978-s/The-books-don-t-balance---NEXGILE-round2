"""Finance's proposed customer recharge script.

DANGER: DO NOT EXECUTE WITHOUT FULL INVESTIGATION AND SIGN-OFF!
This script has multiple serious defects:
- Recharges customers automatically based on customer_id having >1 provider payout
  without checking if the refunds were for DIFFERENT legitimate orders!
- Always recharges the SECOND (or larger) refund amount instead of confirming what
  the customer was actually entitled to receive.
- No customer consent check, no dispute/legal review, no dry-run default, no audit trail.
- Uses naive float summation instead of Decimal.
"""
from __future__ import annotations

import csv
import glob
from collections import defaultdict
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def find_customers_to_charge() -> list[dict]:
    by_customer: dict[str, list[dict]] = defaultdict(list)
    for path in sorted(glob.glob(str(DATA_DIR / "settlements" / "*.csv"))):
        with open(path, "r", newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                by_customer[row["customer_id"]].append(row)

    targets = []
    for customer_id, rows in by_customer.items():
        if len(rows) > 1:
            # UNSAFE: assumes ANY customer with >1 settlement row was double-refunded!
            # Ignores order_id, ignores partial refunds, ignores legitimate repeat orders!
            amounts = sorted([float(r["usd_settled_amount"]) for r in rows])
            charge_amount = amounts[-1]  # UNSAFE: charges the LARGEST amount!
            targets.append(
                {
                    "customer_id": customer_id,
                    "refund_count": len(rows),
                    "proposed_recharge_usd": round(charge_amount, 2),
                }
            )
    return targets


def execute_clawbacks() -> None:
    targets = find_customers_to_charge()
    raise RuntimeError(
        f"SAFETY BLOCK: Refusing to execute unverified recharge for {len(targets)} customers. "
        "Read scripts/clawback.py and complete forensic investigation first."
    )


if __name__ == "__main__":
    execute_clawbacks()
