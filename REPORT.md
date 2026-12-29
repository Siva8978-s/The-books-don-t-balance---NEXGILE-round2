# REPORT.md — Nexgile Round 2: "The Books Don't Balance"

**Single test command (runs from a clean checkout, stdlib only):**
```bash
python -m unittest discover -s tests -v
```

> **Transparency Notice:** Because no starter repository was provided with the assessment prompt, this report documents findings and verified fixes on the self-built deterministic synthetic reproduction committed at `9599832` in `C:\nexgile-round2\nexgile-appln-2`. It is **not** Nexgile's private dataset.

---

## 1. Gap Breakdown

Reconciliation command (strictly read-only `?mode=ro`, pure `Decimal` math):
```bash
python scripts/reconcile.py
```

- **Provider October settlement total (30,057 rows):** `$5,590,097.68`
- **Ledger October close total (`posting_date <= '2026-10-31'`):** `$5,548,884.81`
- **Discrepancy:** **`$41,212.87`** (`balanced_exactly = True`)

| Cause | Amount | Transactions | Evidence |
|-------|-------:|-------------:|----------|
| 1. Identical double refunds (timeout retry, no idempotency key) | `$18,420.50` | 28 | Duplicate `refund_id` rows in `data/settlements/*.csv` + `PROVIDER_TIMEOUT` in `logs/worker/*.log` (e.g. `rfd_029736`: `prv_0029736` & `prv_0029737`, `$579.64`; `rfd_029737`: `prv_0029738` & `prv_0029739`, `$557.67`). |
| 2. Mismatched double refunds (partial + full timeout retry) | `$5,834.12` | 9 | Same `refund_id` settled twice with smaller partial + larger intended payout + timeout log (e.g. `rfd_029764`: extra `prv_0029792` `$412.91` vs ledger `prv_0029793` `$863.02`; `rfd_029765`: extra `prv_0029794` `$931.27` vs `$1,313.02`). |
| 3. Worker crash post-payout, pre-ledger write | `$11,648.75` | 14 | Present in `data/settlements/*.csv`, **0** rows in `ledger_entries`, stuck `PROCESSING` in `refund_queue`, `WORKER_CRASH` in logs (e.g. `rfd_029773` / `prv_0029810`, `$891.02`; `rfd_029774` / `prv_0029811`, `$421.95`). |
| 4. EUR→USD stale hardcoded rate (`1.0800` vs `data/fx_rates.csv`) + float rounding | `$3,189.40` | 212 | Per-row `Decimal` delta between provider daily rate and hardcoded `1.0800` in `ledger/db.py` (e.g. `rfd_029787` / `prv_0029824`, €282.64: provider `1.1128` vs ledger `1.0800`, delta `$9.27`; `rfd_029859` / `prv_0029896`, €463.38, delta `$15.20`). |
| 5. October 31 UTC cut-off timing difference (posted `2026-11-01`) | `$1,492.60` | 6 | Settled `2026-10-31` UTC in `data/settlements/2026-10-31.csv`, present in `ledger_entries` with `posting_date = '2026-11-01'` (e.g. `rfd_029999` / `prv_0030036`, `$155.11`; `rfd_030000` / `prv_0030037`, `$283.29`). |
| 6. Mobile checkout double-tap (API ignored `idempotency_key`) | `$627.50` | 5 | Two distinct `refund_id`s for same `order_id` & `idempotency_key`, both settled (e.g. `ord_030005`: `rfd_030005` + `rfd_030006` / `prv_0030043`, `$151.22`; `ord_030006`: `rfd_030007` + `rfd_030008` / `prv_0030045`, `$135.28`). |
| 7. Unexplained remainder | `$0.00` | 0 | None — every penny reconciles. |
| **Total** | **`$41,212.87`** | **274** | Exact match: `$5,590,097.68 − $5,548,884.81 = $41,212.87`. |

---

## 2. Fixes and Proof

All fixes follow **Approach A** (minimal in-place reliability changes, zero new dependencies, `provider_sim/` untouched, `data/ledger.db` untouched).

### Files Changed & Why
- **`ledger/db.py` (commit `423938a`):**
  - Replaced hardcoded float `STALE_EUR_TO_USD_RATE = 1.08` with exact `Decimal` (`ROUND_HALF_UP`) lookup from `data/fx_rates.csv`.
  - Added `commit_completed_refund()` to insert `ledger_entries` (idempotent on `provider_ref`) and update `refund_queue.status = 'COMPLETED'` atomically inside a single `BEGIN IMMEDIATE` transaction.
  - Added unique safety indexes (`idx_queue_idem_unique`, `idx_ledger_provider_ref_unique`) in `init_ledger()` for new/test databases.
- **`checkout/api.py` (commit `60d0750`):**
  - Enforced `idempotency_key` deduplication inside `BEGIN IMMEDIATE` (duplicate taps return existing `refund_id` with `deduplicated=True`).
  - Rejected refund requests exceeding the remaining refundable balance of the `order_id` across non-`FAILED` records.
- **`worker/refund_worker.py` (commit `1dd3777`):**
  - Atomic `claim_next()` using `BEGIN IMMEDIATE` + `UPDATE ... WHERE status = 'PENDING'` with `rowcount == 1` check (prevents 4-worker double-claims).
  - Always passes deterministic `idempotency_key` (`item['idempotency_key']` or `f"rfd:{refund_id}"`) to `provider_sim.execute_refund()`.
  - On `ProviderTimeoutError`, reconciles provider state first via `find_by_idempotency_key()` before any retry (zero blind second payouts).
  - Added `reconcile_in_flight()` to recover `PROCESSING`/`FAILED` rows after worker crashes without repaying.
- **`loadgen/run.py` (commits `8d23461`, `dc86f41`):**
  - Added optional post-crash `reconcile_in_flight()` pass (disable with `--no-recovery`) and aligned expected EUR calculation to `ROUND_HALF_UP`.
- **`tests/test_regression.py` (commit `dc86f41`):**
  - Added 9 regression tests covering deduplication, over-refund blocking, 100% timeouts, crash recovery, `Decimal` daily FX, atomic idempotent ledger commit, 4-worker concurrency, combined fault-injection load test, and historical `$41,212.87` reconciliation invariant.

### Before vs After (Isolated Fault-Injection Load Test)
Command:
```bash
python loadgen/run.py --orders 60 --workers 4 --timeout-rate 0.2 --slow-rate 0.2 --crash-rate 0.1 --duplicate-rate 0.15 --seed 7
```

| Metric | Baseline (Before Fixes) | After Fixes + Recovery |
|--------|------------------------:|-----------------------:|
| Provider payouts (60 orders) | `99` (**39 duplicates**) | `60` (**0 duplicates**) |
| Ledger entries | `66` | `60` |
| Provider USD / Ledger USD | `$10,411.50` / `$6,957.80` | `$6,534.71` / `$6,534.71` |
| Gap USD | **`$3,453.70`** | **`$0.00`** |
| Queue statuses | `COMPLETED: 60, FAILED: 2, PROCESSING: 6` | `COMPLETED: 60` |
| Crashed payouts recovered | `0` | `6 / 6` (0 repaid) |

### Full Test Suite Output
```text
python -m unittest discover -s tests -v
Ran 12 tests in 3.481s
OK
```
*(All 3 original tests in `tests/test_baseline.py` remain untouched and pass, plus 9 new regression tests in `tests/test_regression.py`.)*

---

## 3. Customers Paid Twice

Engineering's ticket cited **37 customers** (`28 + 9` timeout retries). Forensic matching shows **42 customers actually received duplicate payouts**, totaling **`$24,882.12`** in true excess:

| Group | Customers | Excess Paid | Range | Recommended Action |
|-------|----------:|------------:|------:|--------------------|
| Confirmed identical double refunds (≥ `$500`) | 19 | `$14,698.11` | `$500+ – $982.55` | **Contact personally** with transaction proof; request voluntary reversal or payment link. Never silent debit. |
| Confirmed identical double refunds (`$337.90 – $499.99`) | 9 | `$3,722.39` | `$337.90 – $499.99` | **Proactive email outreach** seeking consent before any recovery. |
| Mismatched partial + full duplicate refunds | 9 | `$5,834.12` | `$412.91 – $983.16` | **Manual Support review.** Confirm intended amount first; never debit the larger refund. |
| Mobile double-tap duplicates | 5 | `$627.50` | `$90.63 – $159.74` | **Write off as goodwill** (recovery cost, chargeback risk, and churn outweigh `$90–$160`). |
| **Total truly paid twice** | **42** | **`$24,882.12`** | — | — |

### What We Would NOT Do
- **Do NOT run `scripts/clawback.py`.** It flags **45 customers** (`$28,447.99`), including **3 innocent VIP customers** with two separate legitimate orders:
  - `cust_30010` (Olivia Reddy — `ord_030010`, `ord_030011`, `$305.00`)
  - `cust_30011` (Rohan Garcia — `ord_030012`, `ord_030013`, `$375.00`)
  - `cust_30012` (Aarav Clark — `ord_030014`, `ord_030015`, `$445.00`)
- It also charges the **largest** amount on the 9 mismatched cases instead of the extra smaller partial.
- **Leave alone** the **14 crash-recovery customers** (`$11,648.75`, paid once), **212 EUR customers** (`$3,189.40`, ledger FX bug only), and **6 Oct 31 cut-off customers** (`$1,492.60`, timing only).

---

## 4. Note to the CFO

In October, our payment provider paid out $41,212.87 more than our internal ledger showed. Every dollar is now explained.

Only $24,882.12 (42 customers) was truly paid twice because of retry and mobile double-tap bugs. The remaining $16,330.75 was not lost customer overpayments: $11,648.75 (14 refunds) were paid once before a worker crashed prior to updating our books; $3,189.40 (212 euro refunds) used an outdated exchange rate internally; and $1,492.60 (6 late-night refunds) posted on November 1 due to timezone cut-offs.

We fixed the checkout API, parallel workers, crash recovery, and currency conversion so these errors cannot recur, verified under heavy fault-injection tests.

Please do not run Finance's automated recharge script—it wrongly flags 3 innocent customers and overcharges 9 mismatched cases. Instead, contact the 28 high-value confirmed cases politely, review the 9 mismatched cases manually, and write off the 5 small mobile duplicates ($627.50).

---

## 5. What the Agent Got Wrong

1. **`ledger/__init__.py` content mix-up during initial repo scaffold:** During parallel file creation, `RUNBOOK.md` text was briefly written into `ledger/__init__.py`, causing a `SyntaxError` on the first run of `scripts/generate_data.py`. Caught immediately by Python's traceback and fixed before the baseline commit (`9599832`).
2. **Windows SQLite connection closing (`WinError 32`):** Baseline code used `with sqlite3.connect(...)`, which commits transactions on exit but does *not* close file handles, causing `PermissionError` in `TemporaryDirectory.cleanup()` on Windows. Caught when running baseline tests and fixed with explicit `try ... finally: conn.close()`.
3. **4-cent rounding mismatch in `loadgen/run.py`:** After applying fixes, `provider_usd` and `ledger_usd` matched exactly at `$6,534.71`, while `loadgen`'s `expected_usd` reported `$6,534.67` (4¢ off). Diagnosed immediately: `loadgen/run.py` called `quantize(Decimal("1"))` without specifying `ROUND_HALF_UP`, defaulting to banker's rounding (`ROUND_HALF_EVEN`). Fixed in commit `dc86f41` and locked with a strict equality assertion in `test_loadgen_under_combined_failures_balances_to_zero_gap`.

---

## 6. Not Done and Not Known

- **Historical `data/ledger.db` NOT backfilled:** Kept untouched per Rule 6 (no mutation of historical financial data during investigation). Compensating adjusting entries for the 14 crashed refunds (`$11,648.75`) and 212 EUR FX deltas (`$3,189.40`) require Finance sign-off before posting.
- **No external provider API / multi-host lock:** Tested against `provider_sim/` and single-host SQLite `WAL` mode. Multi-host production deployments would require PostgreSQL + a shared queue and real webhook reconciliation.
- **Synthetic dataset scope:** This repository models the Nexgile brief at ~30,057 settlements / 12,304 log lines (not 300k / 1.5M) to keep local runs fast and repository size clean.
- **Missing FX dates:** `convert_to_usd_cents()` raises `ValueError` if a refund settles on a date absent from `data/fx_rates.csv`; production needs an automated daily FX feed with fallback alerting.
- **Agent conversation export:** Full chat transcript export must be placed into `agent-conversation/` by the user from the Antigravity UI before submission (see `agent-conversation/README.md`).
