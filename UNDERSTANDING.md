# UNDERSTANDING.md — Nexgile Round 2: "The Books Don't Balance"

> **Transparency Notice:** No starter repository was supplied by the interviewer, so this analysis is performed on the self-built synthetic reproduction committed at `9599832` in `C:\nexgile-round2\nexgile-appln-2`. **No application code has been modified prior to this document.**

---

## 1. The System in My Own Words

A customer refund travels through four components:

1. **Checkout API (`checkout/api.py`):** Receives a refund request from `web` or `mobile`, validates the order exists and belongs to the customer, and inserts a `PENDING` row into `refund_queue` inside `data/ledger.db`.
2. **Refund Worker (`worker/refund_worker.py`):** Four parallel workers (`worker-1` .. `worker-4`) poll `refund_queue` for `PENDING` rows, transition a row to `PROCESSING`, call the payment provider, and then insert a row into `ledger_entries` before marking the queue item `COMPLETED`.
3. **Payment Provider Simulator (`provider_sim/simulator.py`):** Executes the payout, converts EUR refunds to USD using the daily rate in `data/fx_rates.csv` with `Decimal` arithmetic (`ROUND_HALF_UP`), stores the payout with a `provider_ref`, and exports daily UTC settlement files (`data/settlements/YYYY-MM-DD.csv`). Crucially, it *supports* idempotency keys — **only when the caller sends one**. If `idempotency_key=None`, every call creates a brand-new payout.
4. **Ledger (`ledger/db.py`):** Stores `customers`, `orders`, `refund_queue`, and `ledger_entries` in SQLite (`WAL` mode). Finance closes the month based on `posting_date <= '2026-10-31'`.

**How the 4 parallel workers interact:** They share the same SQLite database (`refund_queue`). Because `claim_next()` does a `SELECT` followed by a separate `UPDATE` (with no atomic conditional claim or transaction guard), two workers can pick up the same `PENDING` row simultaneously. And when a worker encounters a timeout after the provider already settled, it retries blindly without an idempotency key.

---

## 2. What in the Brief & Team Notes I Doubt (and Why)

1. **"Engineering believes it is the known double-refund bug, which hit 37 customers."**
   - Unlikely to explain the entire **$41,212.87** gap on its own. Read-only inspection of `scripts/clawback.py` already flagged **45 customers** (`$28,447.99` proposed recharge), leaving at least ~$12.7k unaccounted for even before removing false positives.
2. **"Finance's `clawback.py` identifies double-refunded customers accurately."**
   - Doubtful and dangerous: it groups solely by `customer_id` (ignoring `order_id`), charges the **largest** amount (`amounts[-1]`), uses binary `float`, and has no consent or audit gate.
3. **"All mismatches are real lost money."**
   - `RUNBOOK.md` says provider settlements run on **UTC** while Finance closes on **local time**. Late Oct 31 transactions can appear in Oct provider settlements and Nov ledger close — a **timing difference**, not a loss.
4. **"EUR conversion in `ledger/db.py` matches provider settlements."**
   - Code inspection shows `STALE_EUR_TO_USD_RATE = 1.08` hardcoded with binary `float` rounding, ignoring `data/fx_rates.csv`.
5. **"The existing test suite proves refund safety."**
   - `tests/test_baseline.py` runs only 3 single-threaded happy-path USD tests — zero concurrency, timeout, crash, duplicate-submit, or EUR FX coverage.

---

## 3. Ranked Hypotheses for the $41,212.87 Discrepancy

| Rank | Hypothesis | Why Plausible | Evidence Already Found | Evidence Still Needed | Confirms / Rules Out |
|------|-----------|---------------|------------------------|----------------------|----------------------|
| **1** | **Non-idempotent retries on provider timeout** | Worker explicitly passes `idempotency_key=None` and retries up to 3× after `ProviderTimeoutError`. Provider commits before raising timeout. | `worker/refund_worker.py` line 79; `provider_sim/simulator.py` timeout raised post-commit. | Join settlement CSVs to `ledger_entries` by `refund_id` and correlate with `PROVIDER_TIMEOUT` in `logs/worker/*.log`. | **Confirm:** multiple distinct `provider_ref`s per `refund_id` with timeout log lines. **Rule out:** 1:1 `provider_ref` per `refund_id`. |
| **2** | **Worker crash after provider payout, before ledger write** | `execute_refund()` happens outside the ledger transaction; no recovery job exists. | `worker/refund_worker.py` writes ledger *after* payout returns. | Find settlement rows with zero matching `ledger_entries`, `refund_queue.status = 'PROCESSING'`, and `WORKER_CRASH` logs. | **Confirm:** orphan `provider_ref` in settlements + stuck queue row + crash log. **Rule out:** every settlement `provider_ref` exists in ledger. |
| **3** | **Mismatched-amount duplicate refunds (partial + full)** | Support warned some customers received different amounts or only intended the larger refund. | Customer warning in brief & `RUNBOOK.md`. | Check `refund_id` groups with >1 payout having **different** `usd_settled_amount` values. | **Confirm:** duplicate `refund_id`s where `min != max` amount. **Rule out:** all duplicates have identical amounts. |
| **4** | **Stale hardcoded EUR→USD FX rate + float rounding** | `ledger/db.py` hardcodes `1.08` float instead of `data/fx_rates.csv` `Decimal` rate. | `STALE_EUR_TO_USD_RATE = 1.08` in `ledger/db.py`. | Compare `usd_settled_amount` vs `ledger_entries.usd_amount_cents` for all `currency = 'EUR'` rows. | **Confirm:** systematic positive delta matching `(daily_rate - 1.08)` + rounding. **Rule out:** EUR rows match settlement USD exactly. |
| **5** | **Month-end UTC vs local cut-off timing difference** | Provider settles at `00:00 UTC`; Finance closes on local time. | `RUNBOOK.md` notes timezone difference. | Check `2026-10-31` settlement rows whose `ledger_entries.posting_date > '2026-10-31'`. | **Confirm:** rows present in Oct 31 CSV and Nov 1 ledger. **Rule out:** no post-Oct-31 ledger rows match Oct settlements. |
| **6** | **Mobile/web double-tap (API ignores `idempotency_key`)** | `checkout/api.py` inserts a new `refund_id` without checking uniqueness of `idempotency_key` or `order_id`. | Comment & SQL in `checkout/api.py`. | Find multiple distinct `refund_id`s sharing the same `order_id` / `idempotency_key` in `refund_queue` and settlements. | **Confirm:** 2+ `refund_id`s for same `order_id` settled by provider. **Rule out:** every `order_id` has ≤1 settled refund (excluding legitimate separate orders). |
| **7** | **Non-atomic parallel worker claim race** | `claim_next()` does `SELECT` → `sleep(0.002)` → `UPDATE` without `WHERE status='PENDING'`. | Visible directly in `worker/refund_worker.py`. | Test under 4 parallel threads in `loadgen/` and inspect logs for dual `ATTEMPT` on same `refund_id`. | **Confirm:** same `refund_id` claimed by 2 workers. **Rule out:** strictly 1 worker claims each row. |

---

## 4. Two Genuinely Different Solution Approaches

### Approach A — Minimal In-Place Reliability Fixes (Recommended)
Keep the existing Python stdlib + SQLite architecture with zero new dependencies:
- Enforce `idempotency_key` uniqueness & over-refund checks inside `checkout/api.py` (using a transaction).
- Make `worker/refund_worker.py` claim atomically via `BEGIN IMMEDIATE` + `UPDATE ... WHERE status='PENDING'` (with SQLite `RETURNING` or guarded rowcount check).
- Always pass a deterministic `idempotency_key` (derived from `refund_id` / request key) to `provider_sim.execute_refund()`.
- On `ProviderTimeoutError`, **reconcile first** via `find_by_idempotency_key()` instead of blindly issuing a new payout; add a `reconcile_stuck_refunds()` recovery pass for `PROCESSING` rows after worker crashes.
- Commit `ledger_entries` + `refund_queue.status='COMPLETED'` inside a **single atomic SQLite transaction** (idempotent via unique `provider_ref`).
- Replace stale `1.08` float conversion with `Decimal` + daily `data/fx_rates.csv` (`ROUND_HALF_UP`).
- Keep `scripts/clawback.py` **blocked by default** (read-only audit mode only).

| Dimension | Assessment |
|-----------|-----------|
| Reliability | High — eliminates duplicates, crash omissions, race claims, and FX drift. |
| Complexity | Low — small, readable changes in existing modules. |
| Financial Correctness | Strong — exact `Decimal` math, single atomic DB write, provider-checked recovery. |
| Operational Risk | Very low — zero new infrastructure or dependencies; preserves schema compatibility. |
| Testing Needs | Unit + multi-threaded `loadgen/` fault injection tests (timeouts, slow, crashes, duplicates). |

### Approach B — External Queue / Distributed Architecture (Rejected for Now)
Replace SQLite queue polling with RabbitMQ/Redis Streams + PostgreSQL + distributed locks + separate reconciliation microservice.
- **Pros:** Scales horizontally across many hosts and isolates payment traffic from finance reporting.
- **Cons:** **Violates the "no new dependencies" rule**, requires rewriting all 4 components, high migration/operational risk, and provides no correctness benefit over atomic SQLite transactions + provider idempotency keys at this scale.

### Decision
Choose **Approach A**: smallest safe change, zero new dependencies, provably handles uncertain outcomes via provider lookup + idempotency keys, and fully testable with `unittest` and `loadgen/`.

---

## 5. Plan (Priority Order)
1. **Stage 3 — Forensic Reconciliation (Read-Only):** Write a deterministic, `Decimal`-exact reconciliation script (`scripts/reconcile.py`) that cross-checks `data/ledger.db`, all 92 `data/settlements/*.csv` files, `data/fx_rates.csv`, and `logs/worker/*.log` to account for **every penny of `$41,212.87`**.
2. **Stage 4 — Decisions Log (`DECISIONS.md`):** Record every finding, approval, and change of direction.
3. **Stage 5 — Minimal Root-Cause Fixes:** Fix `checkout/api.py`, `worker/refund_worker.py`, `ledger/db.py` (smallest safe commits, one logical fix per commit). Keep `clawback.py` non-destructive.
4. **Stage 6 — Fault-Injection & Load Testing:** Run `loadgen/` across normal, concurrent, timeout, slow, crash, recovery, and duplicate scenarios; add regression tests to `tests/`.
5. **Stage 7 — Double-Refund Customer Audit & Recommendation:** Evaluate all flagged customers (Finance's 45 vs actual duplicates vs 3 innocent VIP traps) and recommend who to charge, contact, or leave alone.
6. **Stage 8 & 9 — `REPORT.md` & Final Verification:** Deliver all 6 required sections (gap table summing to `$41,212.87`, CFO note ≤ 150 words), verify clean-checkout test command, git status/history, and conversation archive.
