# Nexgile Refund System — "The Books Don't Balance" (Synthetic Reproduction)

> **Transparency Notice:** Because no starter repository was supplied with the assessment prompt, this repository is a **self-contained, deterministically seeded synthetic reproduction** built inside `C:\nexgile-round2\nexgile-appln-2` using Python standard library and SQLite only (zero external dependencies). It models the exact four-part refund architecture, failure modes, and `$41,212.87` October discrepancy described in the Nexgile System Test brief. It is **not** Nexgile's private dataset.

## Architecture

Four components work together to process customer refunds:

1. **`checkout/` (`checkout/api.py`)** — Accepts refund requests from `web` and `mobile` clients and inserts them into the refund queue table in SQLite.
2. **`worker/` (`worker/refund_worker.py`)** — Polls queued refund requests (4 parallel workers in production) and calls the payment provider, then writes completed refunds to the ledger.
3. **`provider_sim/` (`provider_sim/simulator.py`)** — Simulates the external payment provider (stores payouts, generates daily settlement CSVs, and can inject timeouts, slow responses, and errors).
4. **`ledger/` (`ledger/db.py`)** — SQLite ledger (`data/ledger.db`) holding orders, refund queue, ledger transactions, FX conversion helpers, and month-end close utilities.

## Repository Contents

| Path | Description |
|------|-------------|
| `data/ledger.db` | Internal SQLite ledger (30,000 Aug–Oct 2026 transactions + queue + orders) |
| `data/settlements/` | 92 daily provider settlement CSV files (`2026-08-01.csv` – `2026-10-31.csv`) |
| `data/fx_rates.csv` | Daily EUR→USD exchange rates (Aug–Oct 2026) |
| `logs/worker/` | Structured worker logs across `worker-1.log` .. `worker-4.log` |
| `checkout/` | Checkout refund API |
| `worker/` | Parallel refund worker |
| `provider_sim/` | Payment provider simulator |
| `ledger/` | Ledger DB schema & operations |
| `loadgen/` | Load generator with fault injection (timeouts, slow responses, crashes) |
| `scripts/generate_data.py` | Deterministic generator creating the exact baseline data |
| `scripts/clawback.py` | Finance's proposed customer recharge script (**DO NOT EXECUTE** in prod) |
| `tests/` | Existing test suite |

## Quick Commands

```bash
# Run tests (Python 3.11+ / 3.12, stdlib only)
python -m unittest discover -s tests -v

# Regenerate baseline dataset (only if rebuilding clean snapshot)
python scripts/generate_data.py

# Launch read-only visual Audit Dashboard (zero dependencies, localhost only)
python dashboard/server.py
```

## Current Incident (October 2026 Close)

- Provider October close settlement report and internal ledger disagree by **$41,212.87** (more money left through the provider than recorded in the ledger).
- Engineering suspects a known double-refund bug hitting 37 customers.
- Finance drafted `scripts/clawback.py` to recharge affected customers; **do not run it before investigation**.
