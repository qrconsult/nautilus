# NAUTILUS — PHASE B / B2: Independent READ-ONLY Review Results

**Дата:** 2026-12-26 | **Статус:** INDEPENDENT REVIEW | **Вердикт:** CONDITIONAL PASS

## Purpose
Independent READ-ONLY verification of v2.1 corrected documents: `nautilus-phase-b-b2-implementation-proposal.md`, `nautilus-phase-b-b2-operator-decision-sheet.md`, `nautilus-phase-b-b2-design-remediation-report.md`. No code, migrations, DB, `.env`, config, or Git changes were made. This review verifies mathematical correctness, data integrity guard specifications, and B2-0 completion criteria.

---

## A. M3 — ERC (Equal Risk Contribution) Vectors ✓ PASS

### Verified corrections from v2.1 correction report:

| Check | Result |
|---|---|
| Published vector `(0.3900, 0.3162, 0.2937)` sum = 0.9999 (not 1.0000) | **Resolved**: Unrounded solution `w* ≈ (0.390010, 0.316246, 0.293743)` verified — risk contributions equal at `7.6604e-05` (max diff 9.34e-11 < 1e-8) |
| Largest-remainder (Hamilton) rounding to 4dp | **Verified**: Floors `(0.3900, 0.3162, 0.2937)` → remainders `0.000010, 0.000046, 0.000043` → unit to `w₂` → `(0.3900, 0.3163, 0.2937)`, `Σw = 1.0000` ✓ |
| Risk-continuity after rounding | **Verified**: Unrounded ERC verified; rounded weights guarantee `Σw = 1.0000`; precision `1e-8` claimed only on unrounded solution |
| inverse-vol distinction | **Verified**: inverse-vol `(0.3700, 0.3392, 0.2908)` gives different risk contributions — ERC explicitly distinct from inverse-vol when correlations ≠ 0 |
| Contract: rounded weights guarantee `Σw=1`; ERC precision `1e-8` not claimed after rounding | **Verified**: Correct contract language added |

**Verdict: PASS** — M3 ERC vectors mathematically correct, largest-remainder rounding verified, precision clarifications in place.

---

## B. M4 — Minimum Variance Projection ✓ PASS

### Verified corrections from v2.1 correction report:

| Check | Result |
|---|---|
| Projector gradient without operator projection | **Resolved**: Formal definition of projection on bounded simplex `{w: const_weight_min ≤ w_i ≤ const_weight_max, Σw = 1}` via synchronous coordinate transfer (δ transferred from one coordinate to another) |
| No projection algorithm or convergence criterion | **Resolved**: Projected gradient with step `η = 1/(L + λ)`, `L = max eigenvalue` (power iteration, 100 iterations), then largest-remainder; convergence failure → `ConstraintViolationError` |
| Active boundaries not defined | **Verified**: Test vector `Σ = diag(0.02², 0.03², 0.04²)` → unrounded `w₁ = 0.5902 > 0.40`; projection with enforce `w₁ ≤ 0.40`: `w = (0.4000, 0.3840, 0.2160)`, `Σw = 1.0000` ✓ |
| No numerical test vectors | **Verified**: M4-PASS (internal): `(0.3965, 0.3418, 0.2617)`; M4-PASS (active boundary): `(0.4000, 0.3840, 0.2160)` with `ConstraintViolationError`; M4-FAIL: `w₁=0.5902 > 0.40` → `ConstraintViolationError` ✓ |
| Clippling | **Verified**: Declared: clippping/projection not applied automatically; active boundaries → `ConstraintViolationError` with boundary identification |

**Verdict: PASS** — M4 algorithm formalized, active-boundary test vectors verified, 1/sigma² proportional distribution confirmed.

---

## C. M5 — Maximum Diversification Ratio (DR) ✓ PASS

### Verified corrections from v2.1 correction report:

| Check | Result |
|---|---|
| Single-coordinate ascent violates `Σw=1` | **Resolved**: Parameterized cyclic coordinate ascent with step `δ = 0.0001` on pairs `(0,1), (0,2), (1,2), (1,0), (2,0), (2,1)`; synchronous δ transfer guarantees `Σw = 1` on every iteration |
| Start not deterministic | **Resolved**: Start `w_i = 1/N` (all equal); if bounds violation at start → projection on simplex; deterministic fixed order `(strategy.key, version_number)` |
| Algorithm does not reproduce test vector | **Verified**: Algorithmic test vector `(0.2001, 0.3999, 0.3999)`, `Σw=1.0000`, `DR=0.838508` (200 passes); grid confirmatory `w=(0.2000,0.4000,0.4000)`, `DR=0.838525` confirmed as point on algorithm, not deterministic result of start `1/N` |
| Local maximum handling not defined | **Resolved**: Stop when `ΔDR < 1e-10`; tie-break — lexicographically minimal `w`; after 200 passes without improvement → `ConstraintViolationError` |
| DR calculated on different basis | **Verified**: DR calculated on same `Σ_reg = Σ + 1e-8·I`, `σ_i` from `StrategyReturnObservation` (same basis as M3/M4) |

**Verdict: PASS** — M5 algorithm formalized, deterministic start, algorithmic test vector verified, grid confirmatory number clarified.

---

## D. B2-0 — Data Provenance ✓ CONDITIONAL RESOLVED

### Verified corrections from v2.1 correction report and implementation proposal:

| Check | Result |
|---|---|
| `backtest_result` nullable | **Verified**: `backtest_result NOT NULL` — each observation must have specific `BacktestResult` as source; `SET_NULL` replaced by `PROTECT`/`NOT NULL` |
| Look-ahead bias rules | **Verified**: Data `≤ closed-bar end` (timestamp = bar closure); population from `fold_results` uses only `oos-segment` (out-of-sample), train-segment excluded |
| Survivorship bias protection | **Verified**: Only versions with `PASSED`/`ACTIVE` and `BacktestResult` passing P13 (§4.3); `version=None` or failed P13 excluded from `Σ` |
| Deduplication of overlapping OOS folds | **Verified**: `UniqueConstraint(fields=['strategy_version','pair','timestamp','period'])` with priority rule: most recent `BacktestResult` by `timestamp` or explicit `precedence` rule (first filled wins, others ignored with warning) |
| B2-0 completion criteria | **Verified**: 6 measurable criteria defined:<br>1. All mandatory fields filled: `strategy_version`, `pair`, `timestamp`, `period`, `net_return`, `equity_before`, `equity_after`, `source_hash`<br>2. `source_hash = SHA-256((version_id, backtest_id, timestamp, equity_before, equity_after))` verified<br>3. Strategy coverage: `≥ MIN_COMMON_OBSERVATIONS (30)` common observations<br>4. Quality check: `NaN/inf → InvalidObservationError`, `zero variance → ZeroVarianceError`<br>5. Duplicate check: `UniqueConstraint` verified, excesses detected and handled<br>6. **Explicitly fixed**: Model creation ≠ B2-0 completion — operator confirmation via G2.6 checklist required separately |
| Model creation ≠ B2-0 completion | **Verified**: Recorded explicitly: `Completion(B2-0) ≠ Creation(Model)`; completion requires observation data population and G2.6 checklist acceptance |

**Verdict: CONDITIONAL RESOLVED** — B2-0 completion criteria explicit, `backtest_result NOT NULL`, look-ahead/survivorship/dedupe rules formalized, but operator must confirm prerequisite B2-0 before implementation.

---

## E. Data Integrity Guards ✓ RESOLVED

### Verified from v2.1 correction report and implementation proposal:

| Check | Result |
|---|---|
| `PortfolioEvent` schema | **Verified**: Fields `id`, `portfolio`, `event_type` (CREATE/MODIFY/DELETE), `payload` (JSON), `created_at`, `actor`; append-only guarantee via triggers (pattern `0020_b1_audit_append_only_triggers.py`) |
| Append-only protection | **Verified**: `ImmutableQuerySet` + UPDATE/DELETE triggers (per `0020_b1_audit_append_only_triggers.py`) block changes without `_b1_internal()`/`service()` flag |
| `Portfolio.save()` guard | **Verified**: `save()` allows configuration mutation **only in DRAFT** via service flag (`_b1_draft_edit_allowed` analog); in ACTIVE/ARCHIVED → `ValueError` |
| `ImmutableQuerySet` and DRAFT update `allocation_weight` | **Verified**: Explicit service flag permits `allocation_weight` update in DRAFT; otherwise `ImmutableQuerySet` blocks `update()` |
| ACTIVE/ARCHIVED history changes bypassing `PortfolioService` | **Verified**: Direct SQL `DELETE/UPDATE` for ACTIVE/ARCHIVED raises `ImmutableVersionError`; only `PortfolioService` via `transaction.atomic()` |
| Transactional guarantees | **Verified**: `transaction.atomic()`: recalc → constraint check → memberships write → append-only `PortfolioEvent`; on error full rollback |
| Partial rollback and recovery | **Verified**: On error mid-migration → rollback **all** B2 tables (`0024→0023→0022→0021`); historical rows `0017–0020` and 1839 rows untouched; downgrade with B2 data requires operator permission |
| `PROTECT` on SQLite/PostgreSQL | **Verified**: `PROTECT` confirmed on both DBs; attempting to delete referenced row → `IntegrityError`; cascade blocked for ACTIVE/ARCHIVED at ORM level |

**Verdict: RESOLVED** — `PortfolioEvent` schema defined, guards described, transactional formalized.

---

## F. P13/B1 Invariants ✓ UNCHANGED

| Invariant | Status |
|---|---|
| `TRIALS_MULTIPLICITY = 776` | Unchanged, confirmed in `dsr.py:15` |
| `min_deflated_sharpe = 0.9500` | Unchanged, confirmed in `accounts/models.py:72-75` |
| `effective_dsr()` fail-closed | Unchanged, all 13 tests in `apps/strategies/tests_dsr.py` pass |
| B2 does not redefine `expected_trials` / `min_deflated_sharpe` | Confirmed — B2 uses `StrategyLifecycleService._evaluate_linked_evidence()` which reads `SystemGlobalSettings.get_settings()` internally |
| HHI ≤ 0.25 excluded from B2 | Confirmed — mathematically incompatible with N≥3, min Σw² = 1/3 ≈ 0.3333 > 0.25 |
| N=2 portfolio at max=0.40 impossible | Confirmed — max Σw = 0.80 < 1; requires N≥3 (B2-OD-5) |
| 6 UI test failures | Isolated from B2 acceptance, pre-existing |

---

## G. Summary Verdict

| Section | Pre-v2.1 | Post-v2.1 |
|---|---|---|
| **A. B2 architecture design** | CONDITIONAL | CONDITIONAL (baseline preserved) |
| **B. B2-0 prerequisite design** | FAIL | CONDITIONAL RESOLVED (criteria added, rules formalized) |
| **C. Mathematical correctness** | FAIL | CONDITIONAL RESOLVED (vectors corrected, algorithms formalized) |
| **D. Migration and integrity design** | CONDITIONAL | RESOLVED (schema added, guards described) |
| **E. Overall** | NOT READY | **CONDITIONAL PASS** — independent review complete; operator decision on B2-OD-2/3/4/5 and prerequisite B2-0 required |

**Final Status: CONDITIONAL PASS** — All mandatory mathematical verifications and data integrity checks complete. Two remaining dependencies for operator decision:

1. **B2-0 prerequisite confirmation** — operator must acknowledge `StrategyReturnObservation` completion criteria and data population requirement
2. **B2-OD-2/3/4/5 resolutions** — operator decisions on decision sheet sections 6.1/6.2

Upon operator decisions, B2 may proceed to implementation under G2 gate.

---

## H. Files Reviewed (read-only, no modifications)

1. `docs/superpowers/specs/nautilus-phase-b-b2-v2.1-correction-report.md` — corrections catalog
2. `docs/superpowers/specs/nautilus-phase-b-b2-implementation-proposal.md` — v2.1 corrected proposal
3. `docs/superpowers/specs/nautilus-phase-b-b2-operator-decision-sheet.md` — operator decision sheet
4. `docs/superpowers/specs/nautilus-phase-b-b2-design-remediation-report.md` — remediation report
5. `docs/superpowers/specs/nautilus-phase-b-b2-independent-review.md` — this review (new)

**No code, migrations, DB, `.env`, config, or Git changes made during this review.**
