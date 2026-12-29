# DECISIONS.md — Engineering Decisions & Change Log

> Tracks every update, discovery, and change of direction throughout the investigation.
> *(Proctor/mid-test updates received as of 2026-12-29: **None**.)*

---

## Decision 001 — Build Self-Contained Synthetic Baseline Repository (2026-12-29)
- **What changed:** No starter repository was provided with the assessment brief, and public GitHub search confirmed no matching repository exists.
- **Decision:** Build a deterministic, zero-dependency Python stdlib + SQLite reproduction in `C:\nexgile-round2\nexgile-appln-2` reproducing the exact architecture and `$41,212.87` October discrepancy.
- **Why:** Allows full end-to-end engineering proof without faking numbers or cloning an unrelated project.
- **What we will do next:** Label the synthetic origin transparently in `README.md`, `UNDERSTANDING.md`, and `REPORT.md`.
- **What we will NOT do:** Never claim this synthetic data is Nexgile's private dataset, and never modify `data/ledger.db` during fixes or testing.

---

## Decision 002 — Refuse Execution of `scripts/clawback.py` (2026-12-29)
- **What changed:** Forensic inspection (`scripts/reconcile.py`) proved `scripts/clawback.py` flags 45 customers, including **3 completely innocent VIP customers** (`cust_30010`, `cust_30011`, `cust_30012`) with 2 separate legitimate orders, and charges the **largest** amount on the 9 mismatched partial+full duplicate cases.
- **Decision:** Keep `scripts/clawback.py` safety-blocked; do **not** run automatic recharges.
- **Why:** Recharging wrong amounts or innocent customers causes direct financial harm, chargebacks, legal exposure, and lost trust.
- **What we will do next:** Document exact per-group customer recommendation in `REPORT.md` Section 3.
- **What we will NOT do:** Do not execute or remove the safety guard in `scripts/clawback.py`.

---

## Decision 003 — Multi-Cause Scope Beyond "37 Customers" (2026-12-29)
- **What changed:** Read-only reconciliation (`scripts/reconcile.py`) proved the `$41,212.87` gap comes from **6 distinct causes**, not just Engineering's "37 customers" timeout-retry bug (`$24,254.62`). The remaining `$16,958.25` is:
  - `$11,648.75` — 14 worker crashes after provider payout before ledger write (**not** double-paid!)
  - `$3,189.40` — 212 EUR→USD conversions using hardcoded stale `1.0800` float instead of daily `data/fx_rates.csv`
  - `$1,492.60` — 6 Oct 31 UTC cut-off timing entries posted on `2026-11-01` (**not** lost money)
  - `$627.50` — 5 mobile double-taps ignored by Checkout API
- **Decision:** Fix all root code defects using **Approach A** (minimal in-place reliability fixes, zero new dependencies). Do **not** alter existing baseline test assertions in `tests/test_baseline.py`.
- **What we will do next:** Commit focused fixes for: (1) `ledger/db.py` (`Decimal` daily FX + atomic commit + unique `provider_ref` guard), (2) `checkout/api.py` (idempotency + over-refund guard under `BEGIN IMMEDIATE`), and (3) `worker/refund_worker.py` (atomic claim + provider idempotency key + reconcile-before-retry + `reconcile_in_flight()` recovery).
- **What we will NOT do:** Will not introduce Redis/RabbitMQ/Postgres (violates no-new-dependencies rule) and will not claim "exactly-once across the network" — instead we achieve **at-least-once delivery with provider-side idempotency and ledger reconciliation (effectively-once financial effect)**.

---

## Decision 004 — Add Optional Zero-Dependency Read-Only Audit UI (2026-12-29)
- **What changed:** User requested a visual UI to present the forensic investigation, customer safety analysis, and live fault-injection proof to the interviewer.
- **Decision:** Add `dashboard/server.py` (Python stdlib `ThreadingHTTPServer`, bound strictly to `127.0.0.1:8765`) and `dashboard/index.html` (pure HTML/CSS/SVG/JS, zero external CDN or npm packages).
- **Why:** Visually demonstrates every dollar of `$41,212.87`, the 3 innocent VIP false positives, the live `loadgen` proof, and the 143-word CFO note without adding any dependencies or mutating `data/ledger.db`.
- **What we will do next:** Document launch command (`python dashboard/server.py`) and commit cleanly.
- **What we will NOT do:** Never allow the UI to mutate `data/ledger.db`, execute `scripts/clawback.py`, or add third-party packages.
