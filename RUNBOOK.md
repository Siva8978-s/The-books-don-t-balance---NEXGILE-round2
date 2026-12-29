# Refund System Runbook (Team Notes)

> Internal operations notes — last updated 2026-10-15. Note: some statements may be outdated; verify against code and data.

## Services & Runtime
- Checkout API writes new refund requests into `refund_queue` with status `PENDING`.
- Four worker processes (`worker-1` through `worker-4`) run in parallel polling `refund_queue`.
- Workers call `provider_sim` over local interface to execute payouts, then write to `ledger_entries`.
- Provider exports daily UTC settlement files to `data/settlements/YYYY-MM-DD.csv` at `00:00 UTC`.
- Finance closes `ledger_entries` at month-end using local office timestamp on the last day of the month.

## Known Issues & Tribal Knowledge
- **Timeout retries:** When the provider takes longer than `2.0s` to reply, the worker logs `PROVIDER_TIMEOUT` and retries up to 3 times.
- **EUR refunds:** Converted to USD by `ledger/db.py`. We keep a daily reference table in `data/fx_rates.csv`.
- **Double-refund ticket ENG-418:** Engineering believes a retry glitch double-refunded **37 customers**.
- **Clawback script:** Finance added `scripts/clawback.py` to recover money automatically. **Do not run until Support & Engineering sign off.**

## Escalation Notes
- Support reported customers complaining they received two different refund amounts or were only expecting one larger refund.
- Never delete ledger rows. Corrections must be auditable compensating entries.
