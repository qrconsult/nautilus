# NAUTILUS — PHASE B / B2: Operator Decision Record

**Дата:** 2026-12-26 | **Автор:** Operator

## Record of Operator Decisions Following Independent v2.1 Review

---

## 1. B2-0 Prerequisite — ACKNOWLEDGED

**Decision:** B2-0 acknowledged as mandatory prerequisite for B2.

**Accepted criteria:**
- UTC 1h observations
- Inner-join alignment by exact UTC timestamp
- LOOKBACK_BARS = 720 (30 calendar days × 24 hours)
- MIN_COMMON_OBSERVATIONS = 30
- Fail-closed on missing/NaN/zero variance data
- Lack of overlap not interpreted as strategy independence

**Status:** This confirms the design and requirements of B2-0, **not** authorization for B2-0 implementation. Actual data population per G2.6 checklist remains a separate step.

**Key quote:** "Это подтверждение дизайна и требований, а не разрешение на реализацию B2-0."

---

## 2. B2-OD-2 — StrategyVersion Model

**Decision:** **A — ACCEPT.**

**Resolution:** Use the existing `StrategyVersion` model from B1. Do **not** create a new separate `StrategyVersion` model in B2.

**Rationale:** The B1 model (created in migration `0017`, FK `BacktestResult.version` in `0018`) is already established and validated. Creating a duplicate would risk breaking accepted G1 and historical linkages without benefit.

---

## 3. B2-OD-3 — `dsr_gate_threshold` Field

**Decision:** **A — ACCEPT.**

**Resolution:** Do **not** add `Portfolio.dsr_gate_threshold` field.

**Implementation:** Use existing B1 `ResearchGate` and `StrategyLifecycleService._evaluate_linked_evidence()` without duplicating DSR thresholds or per-portfolio overrides.

**P13/B1 invariants preserved unchanged:**
- `TRIALS_MULTIPLICITY = 776`
- `min_deflated_sharpe = 0.9500`
- `effective_dsr()` without changes

**Rationale:** Adding the field would violate DM-03/P13; per-portfolio overrides would risk future `min_deflated_sharpe` overrides below 0.9500. The B1 contract already provides the gate through `_evaluate_linked_evidence()`.

---

## 4. B2-OD-4 — M4/M5 Dependencies (SciPy)

**Decision:** **A — ACCEPT.**

**Resolution:** Implement M4 and M5 using **standard library only**. Do **not** add SciPy or other new dependencies.

**Preserved from v2.1:**
- `Σ_reg = Σ + 1e-8·I` regularization
- Deterministic projection algorithms
- Active boundary test vectors
- Clippping/projection explicitly **not** applied automatically → `ConstraintViolationError`
- `L = max eigenvalue` via power iteration (fixed 100 iterations)
- `η = 1/(L + λ)` step size
- Largest-remainder (Hamilton) rounding to 4dp
- All mathematical acceptance vectors

**Rationale:** Adding SciPy would change the project's dependency boundaries and infrastructure requirements outside current scope. Algorithms are fully specified and verifiable with standard library (`numpy` for matrix ops, `math` for power iteration).

---

## 5. B2-OD-5 — N=2 Feasibility

**Decision:** **A — ACCEPT.**

**Resolution:** Keep `min_strategies = 2` and `const_weight_max = 0.40` unchanged.

**Mandatory feasibility condition:** `N × max_weight ≥ 1`.

- With `max_weight = 0.40`: minimum `N` for feasibility is `3` (since `2 × 0.40 = 0.80 < 1`)
- Do **not** raise `max_weight` (would violate B1-OD-1 / DM-08, value `0.40`)
- Do **not** change `const_weight_max = 0.40`

**Rationale:** Mathematically confirmed: `N=2` at `max=0.40` makes `Σw = 1` impossible (max sum = 0.80). The condition `N × max ≥ 1` makes feasibility dependent on `N ≥ 3`. Keeping `min_strategies = 2` is valid as a *minimum* — actual allocation requires `N ≥ 3` when `max = 0.40`.

---

## 6. Scope and Authorization Boundary

**Current status:** `READY FOR SEPARATE B2-0 IMPLEMENTATION AUTHORIZATION`.

**What is NOT started (explicit prohibitions):**
- B2-0 implementation (schema, migrations, data population)
- B2 implementation (tables `0021–0024`, `Portfolio`, `PortfolioMembership`, `PortfolioEvent`, methods M1–M5)
- Any model, migration, code, or test changes
- Database, `.env`, infrastructure, or Git state changes
- Production operations (LIVE, orders, scheduler)
- `dsr_gate_threshold` addition
- `scipy` or new dependency addition
- `max_weight` increase above `0.40`
- New `StrategyVersion` model creation

**Authorization chain:**
1. **B2-0 prerequisite acknowledgment** (completed — this record)
2. **B2-0 implementation authorization** (separate decision, after B2-0 data population)
3. **B2 implementation authorization** (separate decision, after B2-0 acceptance and completion)
4. **Full B2 deployment** (requires all above + G2 acceptance + operator sign-off on decision sheet)

**Final statement:** "Разрешение на B2-0, если оно будет выдано, не будет означать разрешение на реализацию B2. Для B2 потребуется отдельное решение после завершения и приёмки B2-0."

---

## Summary of All Five Decisions

| Decision | Code | Verdict | Consequence |
|---|---|---|---|
| **B2-0 prerequisite** | — | ACKNOWLEDGED | Design/requirements confirmed; data population separate step |
| **B2-OD-2** | `StrategyVersion` | A ACCEPT | Use B1 existing model; no new model in B2 |
| **B2-OD-3** | `dsr_gate_threshold` | A ACCEPT | Do not add; use B1 `_evaluate_linked_evidence()` |
| **B2-OD-4** | M4/M5 dependencies | A ACCEPT | Standard library only; no SciPy |
| **B2-OD-5** | `N=2` feasibility | A ACCEPT | Keep `min_strategies=2`, `max=0.40`; require `N×max≥1` |

**Next step:** Prepare for separate B2-0 implementation authorization. Do not initiate any implementation activity until explicit operator permission is given for B2-0 data population and schema creation on a test database only.

---

## 7. B2-2 Implementation Decisions — 2026-12-26 (Addendum)

**Context:** B1/B2-0 models were restored from a verified OpenCode snapshot after a working-tree loss; B2-2 remaining items were implemented under operator authorization "A + B" (drift migration first, then the five items). Independent review findings C-1/C-2 were fixed and confirmed by an independent re-review.

### 7.1 B2-2 Decision 1 — PortfolioMembership weight representation

**Decision:** RETAIN the existing PERCENT representation (0–100 scale).

- `weight_pct` stays on the 0–100 scale; DB constraint `ck_membership_weight_range`: `0 < weight_pct <= 100` (migration `0028`, replaces `membership_weight_positive`).
- Service-level maximum preserved: `weight_pct <= portfolio.const_weight_max * 100` (`const_weight_max = 0.40` → 40%), enforced by `validate_weight()` in `save()` and `bulk_create()`.
- Fractional mathematical weights `w = weight_pct / 100` must be converted explicitly and consistently at allocation boundaries; total allocation uses the 0–100 scale.
- No cross-table DB constraint; no data-conversion migration.

### 7.2 B2-2 Decision 2 — PortfolioMembership validation

**Decision:** REUSE existing B1 validation contracts; do NOT add `validation_status`, `validation_evidence`, `validated_at`, `validated_by` to `PortfolioMembership`.

- Validation relies on the linked `StrategyVersion` and its B1 evidence: linked `BacktestResult` records (`validation_status`/`validation_evidence`), `ResearchGate`, `StrategyLifecycleService._evaluate_linked_evidence()`, `effective_dsr()`.
- No parallel validation system, no new statuses/evidence formats, no caller-supplied arbitrary evidence.

### 7.3 B2-2 Decision 3 — Existing uniqueness

**Decision:** `unique_portfolio_strategy_version` on `(portfolio, strategy_version)` is accepted as sufficient. No duplicate `uq_portfolio_strategy` constraint.

### 7.4 Independent review findings C-1/C-2 — RESOLVED

- **C-1 (enforce):** the controlled update path `_b1_internal().update()` re-validates the weight range and the per-portfolio service maximum before writing (`PortfolioMembershipQuerySet.update()` in `apps/strategies/models.py`). Tests prove that writing 99% at a 40% limit fails and leaves stored data unchanged.
- **C-2:** `PortfolioEvent.objects = PortfolioEventQuerySet.as_manager()` (protected default manager, B1 pattern); `append_only` kept as a backward-compatible alias. Tests: ORM update/delete blocked, `portfolio.events` provides no bypass, creation still allowed; DB triggers (migration `0029`) remain an additional DB-level gate.

### 7.5 Accepted limitations and follow-ups

- **Accepted limitations (C-3/C-4/C-5):** `_b1_internal` flag forgeability by Python callers with import rights (same as the accepted B1 limitation); direct SQL on `PortfolioMembership` is out of scope per approved design §6.2 (DB triggers for memberships are a separate task, not B2); the service-level max weight is not DB-enforced (`const_weight_max` changes do not revalidate existing memberships).
- **A-1:** reverse of `0027` has limitations on populated tables; do not execute reverse on a populated DB.
- **A-2:** a preliminary data check is required before applying `0028` to populated DBs (demonstrated on a disposable DB: `CHECK constraint failed: ck_membership_weight_range` on `weight_pct=150`).
- **D-1/D-2:** PostgreSQL execution verification and reverse migrations on PostgreSQL are still pending — requires a disposable PostgreSQL provided by the operator (SQLite verification completed).
- **E-2:** mojibake `PortfolioEvent` labels — separate task, not part of B2-2.

### 7.6 Authorization boundary

B2-3, PortfolioService, and production migrations (`0027`–`0029`) are NOT authorized. Changes are uncommitted in the working tree.

---

## 8. G2 Review and B2-3 Preparation — 2026-12-26 (Addendum)

**Context:** G2 gate review completed (analysis only, no code/model/migration/production-DB/Git changes). **Verdict: G2 NOT PASSED — expected at current stage.** B2-0…B2-2 created the data-model foundation; methods M1–M5, constraint validators, and PortfolioService are not implemented and are not authorized.

### 8.1 G2 criteria status (verified against repository)

| Criterion | Status | Evidence |
|---|---|---|
| G2.1 Four B2 tables, B1/P13 diff empty | PASS (note) | Actual migrations `0021`/`0024`/`0027`–`0029` differ from proposal numbering; `git diff` of `dsr.py`/`gate.py`/`math_audit.py` vs HEAD is empty |
| G2.2 Uniqueness + PROTECT | PARTIAL → resolved by D-G2-1 | Only `unique_portfolio_strategy_version` exists; see 8.2 |
| G2.3 P13 via `_evaluate_linked_evidence` | PENDING | Reuse accepted (B2-2 Decision 2); C-08/C-09 belong to B2-6 |
| G2.4 M1–M5 deterministic vectors | NOT MET | Methods not implemented |
| G2.5 Constraints C-01…C-07 | NOT MET | Only DB `ck_membership_weight_range` + `validate_weight()` |
| G2.6 B2-0 prerequisite, M2–M5 fail-closed | PENDING | B2-0 closed; fail-closed untestable until methods exist |
| G2.7 No `dsr_gate_threshold`, P13 constants unchanged | PASS | No occurrences in `apps/`; `TRIALS_MULTIPLICITY = 776` (`dsr.py:15`) |
| G2.8 No LIVE/orders/scheduler | PASS | No such changes in B2 scope |
| G2.9 Forward/reverse without data loss | PARTIAL | `0027`–`0029` verified on disposable PostgreSQL 16; full-chain reverse unverified |
| G2.10 B1+P13 regression + operator sign-off | PENDING | 317 tests PASS (SQLite + PostgreSQL 16); G2 sign-off not given |

### 8.2 Design contradiction resolutions (D-G2-1…3)

- **D-G2-1 (C-10 / G2.2) — Service-level enforcement.** `unique_portfolio_strategy_version` on `(portfolio, strategy_version)` does **not** block two different versions of the same `Strategy` in one `Portfolio`, and `PortfolioMembership` has no direct `Strategy` FK, so a DB-level `uq_portfolio_strategy` is impossible without a schema change. **Decision:** enforce `strategy_version.strategy_id` consistency and one-version-per-`Strategy`-per-`Portfolio` in `PortfolioService` (B2-6). The C-10 expected result is amended from DB `IntegrityError` to a service-level constraint error. **No schema change.**
- **D-G2-2 (C-02 / C-06 parameters) — Module constants.** `const_weight_min = 0.05` and `correlation_threshold = 0.70` are module constants of the B2 allocation module. `Portfolio` fields are **not** added; the accepted stage-A drift reconciliation remains untouched.
- **D-G2-3 (C-11) — Code-only `Portfolio.delete()` guard in B2-3 scope.** Deleting a non-DRAFT `Portfolio` raises `ImmutableVersionError`; DRAFT deletion remains allowed. Method-only change — **no migration required**.

### 8.3 Errata — C-10 / C-12 vs proposal §7 and decision sheet §5

- **C-10:** superseded by D-G2-1 (see 8.2). The DB-`IntegrityError` expectation is withdrawn; enforcement moves to service level in B2-6.
- **C-12:** the proposal migration numbering (`0021–0024`) does not match the actual repository chain: `0021` (`StrategyReturnObservation`), `0024` (`Portfolio`/`PortfolioMembership`/`PortfolioEvent`), `0027` (drift), `0028` (weight range), `0029` (`PortfolioEvent` triggers). C-12 forward/reverse must be expressed against actual migration names. Reverse was verified on disposable PostgreSQL 16 for `0027`–`0029`; full-chain reverse remains unverified.
- **Status label mismatch:** proposal says `ACTIVE`/`ARCHIVED`; actual `Portfolio` statuses are `DRAFT`/`ACTIVE`/`CLOSED`. The C-11 guard (D-G2-3) applies to all non-DRAFT statuses.

### 8.4 Final B2-3 scope (pending separate operator approval)

1. **M1 equal weight:** `w_i = 1/N`, largest-remainder rounding to 4dp fractional; explicit fraction ↔ percent conversion at the persistence boundary (`weight_pct` 2dp percent = 4dp fractional). Vectors: M1-PASS `N=3 → (0.3334, 0.3333, 0.3333)` → `(33.34, 33.33, 33.33)%`, `Σ = 100.00`; M1-FAIL `N=2` at `max=0.40 → ConstraintViolationError` (B2-OD-5).
2. **Constraint validators C-01…C-07** as pure functions with module constants (D-G2-2): weight max/min, exact sum `Σw = 1.0000` after largest-remainder, count min/max + feasibility `N × max ≥ 1`, strategy-level correlation from `StrategyReturnObservation` only (`RiskManager._return_correlation()` forbidden; threshold `0.70`), fail-closed `< 30` common observations (`InsufficientOverlapError`). `LOOKBACK_BARS = 720`, `MIN_COMMON_OBSERVATIONS = 30`.
3. **C-11:** code-only `Portfolio.delete()` guard (D-G2-3), no migration.
4. **Tests:** M1-PASS/FAIL, C-01…C-07, C-11, plus B1/DSR/P13 and full strategies-suite regression and migration-consistency checks.

**Explicitly out of B2-3:** `PortfolioService` and DB writes (B2-6), methods M2–M5 (B2-4/B2-5), C-08/C-09/C-10 (B2-6), any schema migration.

### 8.5 B2-3 acceptance criteria (proposed — for operator approval)

- **B2-3.1:** M1-PASS and M1-FAIL vectors pass exactly as specified in 8.4.
- **B2-3.2:** C-01…C-07 vectors pass with module constants `0.05` / `0.70`; no clipping anywhere.
- **B2-3.3:** C-11 guard works for `ACTIVE`/`CLOSED`; DRAFT deletion still allowed.
- **B2-3.4:** `makemigrations --check --dry-run` reports no changes (code-only guard).
- **B2-3.5:** Full regression green: B1 lifecycle, DSR/P13 math audit, complete strategies suite.
- **B2-3.6:** Invariants unchanged: `TRIALS_MULTIPLICITY = 776`, `min_deflated_sharpe = 0.9500`, `effective_dsr()`; no SciPy or new dependencies; no `dsr_gate_threshold`; no HHI ≤ 0.25.
- **B2-3.7:** No DB writes, no `PortfolioService`, no LIVE/order/scheduler/production-DB operations.

### 8.6 Authorization boundary

**B2-3 remains NOT authorized.** The final scope (8.4) and acceptance criteria/test matrix (8.5) are presented for separate operator approval. No implementation activity until explicit operator authorization for B2-3.

---

## 9. B2-3 Specification Clarifications — 2026-12-26 (Addendum to section 8)

Operator requested three clarifications before final approval of the B2-3 scope and test matrix. These amend 8.4/8.5; **B2-3 remains NOT authorized**.

### 9.1 C-06 — full mathematical specification of strategy-level correlation

- **Data source:** `StrategyReturnObservation` (`period='1h'`), fields `strategy_version`, `timestamp`, `net_return`.
- **Per-participant sample:** that version's observations with `period='1h'`, taking the most recent `LOOKBACK_BARS = 720` 1h bars (ordered by `timestamp DESC`, limit 720).
- **Alignment:** inner join of the two series on exact UTC `timestamp`; let `T` be the number of common timestamps.
- **Insufficient overlap (C-07):** if `T < MIN_COMMON_OBSERVATIONS = 30` → `InsufficientOverlapError`; lack of overlap is **never** interpreted as independence.
- **Estimator:** Pearson product-moment correlation on the aligned pairs `(x_t, y_t)` of `net_return`:
  `r = Σ_t (x_t − x̄)(y_t − ȳ) / sqrt( Σ_t (x_t − x̄)² · Σ_t (y_t − ȳ)² )`.
  Computed in float64 (Python `float`) from `Decimal` values; **no rounding before comparison** (the `n−1` vs `n` choice cancels in the ratio).
- **Zero variance (fail-closed):** if `Σ_t (x_t − x̄)² = 0` or `Σ_t (y_t − ȳ)² = 0`, `r` is undefined → `ZeroVarianceError`. Zero variance is **not** treated as independence and the check is **not** skipped.
- **NaN/inf inputs:** rejected as `InvalidObservationError` at observation validation (B2-0 contract); fail-closed.
- **Threshold and comparison boundary:** violation iff `r > 0.70` (strictly greater) on the **unrounded** `r`. `r = 0.70` exactly → **PASS**. The constraint applies to `r`, not `|r|`: strong negative correlation is allowed.
- **Coverage and determinism:** all unordered pairs `i < j` of participants in fixed order `(strategy.key, version_number)`; any violating pair → `ConstraintViolationError` naming the pair and `r`.
- **Test vectors:** C-06 (`r = 0.75` → `ConstraintViolationError`); C-06-BOUNDARY (synthetic series with known `r`: `0.70` → PASS, `0.7001` → `ConstraintViolationError`); C-06-ZERO (zero-variance series → `ZeroVarianceError`); C-07 (`T < 30` → `InsufficientOverlapError`).

### 9.2 C-11 — deletion protection across ALL write paths

The `Portfolio.delete()` guard must cover every ORM deletion route, not only the instance call:

- **Instance:** `portfolio.delete()` — non-DRAFT → `ImmutableVersionError`; DRAFT allowed.
- **QuerySet (bulk):** `Portfolio.objects` uses a protected `PortfolioQuerySet.as_manager()`; `PortfolioQuerySet.delete()` first evaluates target statuses: if **any** targeted row is non-DRAFT → `ImmutableVersionError` **before any deletion** (a mixed DRAFT+ACTIVE queryset deletes nothing); if **all** targets are DRAFT → deletion allowed.
- **Related paths:** `PortfolioMembership` / `PortfolioEvent` deletions remain blocked by their own QuerySet/model guards; FK `PROTECT` from memberships/events to `Portfolio` remains an additional DB-level barrier (`ProtectedError`).
- **Out of scope (accepted limitation):** raw SQL `DELETE` bypassing ORM (same accepted boundary as B2-2 §7.5).
- **Tests:** instance delete of `ACTIVE`/`CLOSED`; queryset delete of a single `ACTIVE`; queryset delete of mixed DRAFT+`ACTIVE` (error, no rows removed); queryset delete of all-DRAFT (allowed); row existence verified after every blocked delete; delete of a portfolio that has memberships (guard/`ProtectedError`).

### 9.3 REG reporting rule — per-suite actual results, no aggregated counters

Regression results must be reported **per test suite, separately**, each with its exact command and actual output. Overlapping suites (focused modules vs the full `apps.strategies` run) must **not** be summed into a single counter.

Baseline measured 2026-12-26 on SQLite (test database), before any B2-3 implementation:

| Suite | Command | Actual result |
|---|---|---|
| B1 lifecycle | `python manage.py test apps.strategies.tests_b1_lifecycle` | Ran 34 tests — OK |
| DSR | `python manage.py test apps.strategies.tests_dsr` | Ran 14 tests — OK |
| P13 math audit | `python manage.py test apps.strategies.tests_math_audit` | Ran 29 tests — OK |
| B2 portfolio (B2-2 focused) | `python manage.py test apps.strategies.tests_b2_portfolio` | Ran 24 tests — OK |
| Full strategies suite | `python manage.py test apps.strategies` | Ran 317 tests — OK |

At B2-3 implementation the same per-suite commands must be re-run and actual counts reported individually; the full-suite number is informational and never added to the focused numbers.

### 9.4 Criteria mapping

- **B2-3.2** (C-01…C-07): C-06/C-07 executed exactly per 9.1, including boundary and zero-variance vectors.
- **B2-3.3** (C-11): guard covers instance **and** QuerySet deletion paths per 9.2.
- **B2-3.5** (regression): per-suite actual results per 9.3, no aggregated counters.

---

## 10. B2-3 Implementation and Acceptance — 2026-12-26

**Verdict: B2-3 ACCEPTED (operator final PASS, 2026-12-26).** Implemented exactly within the scope of sections 8–9; no scope expansion.

### 10.1 Implemented

- **M1 equal weight** (`apps/strategies/portfolio_alloc.py`): `w_i = 1/N`, Hamilton largest-remainder to 4dp, deterministic tie-break by participant order, exact `Σw = 1.0000`. M1-PASS `N=3 → (0.3334, 0.3333, 0.3333)` → `(33.34, 33.33, 33.33)%`, `Σ = 100.00`; M1-FAIL `N=2` at `max=0.40 → ConstraintViolationError` (B2-OD-5). Explicit fraction ↔ percent conversion at the persistence boundary (`weights_to_pct` / `weight_from_pct`).
- **Validators C-01…C-05**: pure functions (bounds with module constant `const_weight_min = 0.05`, exact sum, count min/max + feasibility `N × max ≥ 1`); no clipping.
- **C-06/C-07 per §9.1**: Pearson r in float64 without rounding before comparison; inner join on exact UTC timestamp; last `LOOKBACK_BARS = 720` 1h bars; `T < 30` → `InsufficientOverlapError`; zero variance → `ZeroVarianceError`; NaN/inf and duplicate timestamps → `InvalidObservationError`; violation iff `r > 0.70` strictly on the unrounded value (`r = 0.70` passes; constraint on `r`, not `|r|`); all unordered pairs in `(strategy.key, version_number)` order. Source: `StrategyReturnObservation` only.
- **C-11 per §9.2** (`apps/strategies/models.py`, code-only): `PortfolioQuerySet.delete()` checks statuses before any deletion (any non-DRAFT target → `ImmutableVersionError`, nothing deleted; all-DRAFT allowed); `Portfolio.objects = PortfolioQuerySet.as_manager()`; `Portfolio.delete()` blocks non-DRAFT instances. FK `PROTECT` and membership/event guards remain.

### 10.2 Changed files and SHA-256 (accepted state)

| File | SHA-256 |
|---|---|
| `apps/strategies/models.py` | `a80b4fbfad8cf88fc060f5bb57fd4ebca9f7cc4503fe85582c1bfb68520fe846` |
| `apps/strategies/portfolio_alloc.py` (new) | `48cb004577b6a44e881af948192f10ce6116a49cc343d6fa4de052498c60f346` |
| `apps/strategies/tests_b2_3.py` (new) | `ab023187b6206cb467b2785bde49608a84ff2709decda2a3ed436073beaeb6c4` |

### 10.3 Verification (actual results, per suite, no aggregated counters)

| Check | Result |
|---|---|
| B2-3 focused (`tests_b2_3`) | 26 tests — OK |
| B1 lifecycle (`tests_b1_lifecycle`) | 34 tests — OK |
| DSR (`tests_dsr`) | 14 tests — OK |
| P13 math audit (`tests_math_audit`) | 29 tests — OK |
| B2-2 portfolio (`tests_b2_portfolio`) | 24 tests — OK |
| Full `apps.strategies` suite | 343 tests — OK (informational) |
| `python manage.py check` | `System check identified no issues (0 silenced).` |
| `python manage.py makemigrations --check --dry-run` | `No changes detected` |

### 10.4 Invariants and boundaries

`TRIALS_MULTIPLICITY = 776` unchanged; `dsr.py`/`gate.py`/`math_audit.py` diff vs HEAD empty; `effective_dsr()` untouched; no SciPy or new dependencies (stdlib `math`/`decimal` only); no `dsr_gate_threshold`; no HHI ≤ 0.25. No migrations, no production DB, no `.env`, no scheduler/LIVE/orders, no Git operations. Pre-existing working-tree changes were not touched.

**Accepted limitations:** multi-pair versions without `pair_id` fail closed with `InvalidObservationError`; raw SQL `DELETE` remains out of scope (accepted limitation).

**Status after acceptance:** B2-0, B2-1, B2-2, B2-3 all accepted. **G2 is NOT passed yet** — M2–M5 (B2-4/B2-5), PortfolioService and DB writes (B2-6), remaining G2 criteria (B2-7) are open. **B2-4 and later are NOT authorized.** Any next increment requires separate explicit operator authorization.

---

## 11. B2-4 and B2-5 (M3+M4) Acceptance; M5 Postponed — 2026-12-26

### 11.1 B2-4 — M2 Inverse Volatility: ACCEPTED

Operator authorization "разрешаю B2-4" and final acceptance PASS (2026-12-26). Implemented in `apps/strategies/portfolio_alloc.py`: `sample_volatility` (ddof=1, own 1h series, last `LOOKBACK_BARS=720`), `inverse_volatility_weights` (`a_i = 1/σ_i`, largest-remainder 4dp, exact `Σw = 1.0000`, bounds re-checked after rounding, no clipping, count constraints C-04/C-05), `m2_weights_from_versions` (B2-0 source only, deterministic `(strategy.key, version_number)` order, no DB writes). Fail-closed: `<30` observations → `InsufficientOverlapError`; NaN/inf → `InvalidObservationError`; `σ = 0`/zero variance → `ZeroVarianceError`; bound violations → `ConstraintViolationError`.

Vectors verified exactly: M2-PASS `σ=(0.025, 0.02857143, 0.04) → w=(0.4000, 0.3500, 0.2500)`; M2-FAIL `σ=(0.01, 0.02, 0.04) → w₁=0.5714 → ConstraintViolationError`; M2-ZERO → `ZeroVarianceError`.

### 11.2 B2-5 (M3 ERC + M4 Minimum Variance): ACCEPTED as implemented

Operator authorization "Разрешаю B2-5" and acceptance of M3+M4 (2026-12-26). Both methods reproduce proposal §6.4 vectors exactly:

- **M3 ERC**: deterministic cyclic coordinate descent (exact coordinate minimization, damping 0.5, start `1/N`, ≤20000 iterations, tol `1e-12`) on `f(w) = ½wᵀΣw − Σ b_i ln w_i`, `b_i = 1/N`. M3-PASS `σ=(0.022,0.024,0.028)` with declared R → **`(0.3900, 0.3163, 0.2937)`**; unrounded normalized `w* ≈ (0.390010, 0.316246, 0.293743)`; equal risk contributions `≈ 7.6604e-05` (tol `1e-8`); ERC ≠ inverse-vol verified (`(0.3700, 0.3392, 0.2908)`); M3-FAIL equicorr `ρ=0.5`, `σ=(0.02,0.03,0.04)` → `w₁ ≈ 0.4615 → ConstraintViolationError`.
- **M4 Minimum Variance**: projected gradient, constant step `η = 1/(L+λ)`, `L` = max eigenvalue (power iteration, fixed 100 iterations), projection onto `{Σw = 1}` only, start `1/N`, ≤50000 iterations, tol `1e-12`. **Box projection/clipping is NOT applied automatically** (B2-OD-4): bound violations → `ConstraintViolationError`. M4-PASS `diag(0.026²,0.028²,0.032²)` → **`(0.3965, 0.3418, 0.2617)`**; M4-FAIL `diag(0.02²,0.03²,0.04²)` → `w₁ ≈ 0.5902 → ConstraintViolationError`.
- Common layer: aligned 1h inner join on exact UTC timestamps across versions, covariance ddof=0, `Σ_reg = Σ + 1e-8·I`; fail-closed `<30` common observations → `InsufficientOverlapError`, NaN/inf → `InvalidObservationError`, zero variance column → `ZeroVarianceError`. Pure Python matrix math (no numpy/SciPy/new dependencies). No database writes.

### 11.3 M5 Maximum Diversification: POSTPONED — specification contradiction

The declared deterministic algorithm in proposal §6.4 (cyclic coordinate ascent, `δ = 0.0001`, pair order `(0,1),(0,2),(1,2),(1,0),(2,0),(2,1)`, 200 passes, stop `ΔDR < 1e-10`, start `w_i = 1/N`, bounds `[0.05, 0.40]`, final largest-remainder) **does not reproduce its own declared test vector** `w = (0.2001, 0.3999, 0.3999)`, `DR = 0.838508`.

Prototype evidence (all literal readings tried — pair orders full6/forward3/backward3/interleaved, strict and non-strict improvement, `Σ_reg` and raw `Σ`):

| Variant | Result w | DR |
|---|---|---|
| full6 (declared pair order) | `(0.2600, 0.3400, 0.3999)` | `0.834431` |
| forward3 / backward3 | `(0.2933, 0.3333, 0.3733)` | `0.829688` |
| interleaved | `(0.2599, 0.3401, 0.3999)` | `0.834436` |
| **Declared vector** | `(0.2001, 0.3999, 0.3999)` | `0.838508` |

All written readings converge to coordinate-wise local optima, never to the declared vector, which lies near the global optimum `DR(0.2,0.4,0.4) = 0.838525`. Minor additional ambiguity: whether DR uses `Σ` or `Σ_reg` (equal-weight DR: proposal `0.824022` vs computed `0.8240193` with `Σ_reg`).

**Operator decision (2026-12-26): postpone M5; record the contradiction; close B2-5 as M3+M4. No solution was invented for M5.** Resolution requires one of: (a) reference implementation / exact algorithm from the operator, (b) operator-approved alternative deterministic algorithm with its actual output vector, (c) keep M5 deferred.

### 11.4 Scope re-split note

Proposal §11 originally split increments as B2-4 = M2+M3, B2-5 = M4+M5. The operator route re-splits them: **B2-4 = M2** (accepted), **B2-5 = M3+M4** (accepted; M5 deferred per 11.3). This is an increment re-split, not a methods-design change.

### 11.5 Changed files and verification (accepted state)

| File | SHA-256 |
|---|---|
| `apps/strategies/portfolio_alloc.py` | `2604e6b699aee9fca75292bc1a9b6f41e593f5fafecb59610027d759587f9a0d` |
| `apps/strategies/tests_b2_5.py` (new) | `7fd0bc7f29523c1ccf7111866419ae6357bb09dbb1cdd4dbed4cbbcfeff40339` |
| `apps/strategies/models.py` | unchanged since B2-3: `a80b4fbfad8cf88fc060f5bb57fd4ebca9f7cc4503fe85582c1bfb68520fe846` |

(B2-4 file hashes are in the B2-4 implementation report: `portfolio_alloc.py` was `030118f0…` before M3/M4 were added; `tests_b2_4.py` = `08e5f8e4…`.)

Verification, per suite, actual results: `tests_b2_5` 12 OK; `tests_b2_4` 15 OK; `tests_b2_3` 26 OK; `tests_b2_portfolio` 24 OK; `tests_math_audit` 29 OK; `tests_dsr` 14 OK; `tests_b1_lifecycle` 34 OK; full `apps.strategies` suite 370 OK (informational). `makemigrations --check --dry-run`: No changes detected. `manage.py check`: no issues. Invariants unchanged: `TRIALS_MULTIPLICITY = 776`, `dsr.py`/`gate.py`/`math_audit.py` diff vs HEAD empty, `effective_dsr()` untouched, no SciPy/new dependencies, no `dsr_gate_threshold`, no HHI, no migrations, no production DB, no `.env`, no scheduler/LIVE/orders, no Git operations.

### 11.6 Status and boundaries

B2-0, B2-1, B2-2, B2-3, B2-4 accepted. **B2-5 closed as M3+M4 accepted; M5 deferred (11.3). G2 is NOT passed.** B2-6 (PortfolioService, DB writes), B2-7 (G2 acceptance), production migrations and Git operations are **NOT authorized**. Obsidian synchronization of B2-4/B2-5 is pending a separate operator instruction.

---

## 12. B2-6 Fixes and Acceptance; B2-7 G2 Verdict; Terminal Readiness — 2026-12-26

### 12.1 B2-6 fixes (Phase A findings F-1…F-3, operator-authorized)

- **F-1 (concurrency/TOCTOU):** `PortfolioService.allocate` now locks the Portfolio row with
  `Portfolio.objects.select_for_update().get(pk=...)` as the first statement inside
  `transaction.atomic()`, before reading memberships and running any checks. SQLite has no
  equivalent row-level locking, so race safety is **not** claimed from SQLite tests; it was
  verified on a disposable PostgreSQL 16 instance with a real two-thread concurrency test
  (`TransactionTestCase`, PostgreSQL-only): exactly one `allocate` succeeds, the other fails
  with `ConstraintViolationError`, and the final state is consistent (3 memberships, 1 event,
  total 100.00). Full strategies suite also passed on PostgreSQL 16 (390 OK).
- **F-2 (repeat allocation):** one-time initial allocation semantics approved and implemented:
  if the portfolio already has memberships, `allocate()` raises a clear
  `ConstraintViolationError` before any write. No accumulation of memberships, no total weight
  above 100%, no rewrite of `total_allocated_pct`, existing memberships untouched. Rebalance /
  composition replacement is explicitly out of B2-6 and requires separate design.
- **F-3 (participant status):** before the quantitative evidence gate, every participant
  `StrategyVersion` must have status `PASSED` or `ACTIVE`; DRAFT and all other statuses are
  rejected fail-closed with `QuantitativeGateError`. B1 lifecycle and the B1 gate are unchanged;
  test fixtures were updated to PASSED/ACTIVE versions accordingly.

### 12.2 B2-6 — ACCEPTED — PASS

Re-review after fixes found all Phase A criteria met. Verification (actual results):

- `tests_b2_6`: 20 tests OK on SQLite (1 PostgreSQL-only concurrency test skipped) and 20 tests
  OK on disposable PostgreSQL 16 (including the concurrency test);
- per-suite on SQLite: B1 lifecycle 34 OK, DSR 14 OK, P13 math audit 29 OK, B2-2 portfolio 24 OK,
  B2-3 26 OK, B2-4 15 OK, B2-5 12 OK;
- full `apps.strategies` suite: **390 OK on SQLite** (1 skip: PostgreSQL-only test) and
  **390 OK on PostgreSQL 16** (1 pre-existing skip);
- `makemigrations --check --dry-run`: No changes detected; `manage.py check`: no issues.
- Changed files: `apps/strategies/portfolio_service.py`
  `7eacb153214238cd0a0406bd15b9a1b2ad65447c68ecb6d2251690d7a95c616e`,
  `apps/strategies/tests_b2_6.py`
  `db5fd0bed4f942f2f8a2cb6a52d8d2273efd54a6ab2c7dbb64b94457afbabb16`;
  `portfolio_alloc.py` and `models.py` unchanged.

### 12.3 B2-7 — G2 acceptance matrix and verdict

G2 = "B2 Complete: Portfolio construction engine operational (5 allocation methods, constraint
validation)". Criteria were **not** changed retroactively.

| # | Criterion | Status | Evidence |
|---|---|---|---|
| G2.1 | Four B2 tables; B1/P13 diff empty | PASS | Tables created (`0021`, `0024`, drift `0027`–`0029`); `git diff` of `dsr.py`/`gate.py`/`math_audit.py` vs HEAD empty |
| G2.2 | Uniqueness + PROTECT | PASS (service-level for C-10) | DB `unique_portfolio_strategy_version` + FK PROTECT; `uq_portfolio_strategy` replaced by service-level C-10 per D-G2-1 (§8.2) |
| G2.3 | P13 via `_evaluate_linked_evidence`, no settings/expected_trials in API | PASS | `PortfolioService` reuses B1; C-08/C-09 tests pass (low DSR, trials=384, 0.9499 reject / 0.9500 pass) |
| G2.4 | M1–M5 deterministic vectors | **NOT MET** | M1–M4 vectors reproduce proposal §6.4 exactly; **M5 deferred** (specification contradiction, §11.3) — the 5-method engine is not operational |
| G2.5 | Constraints C-01…C-07, no clipping | PASS | Validators + service checks; focused tests pass |
| G2.6 | B2-0 prerequisite; missing data fail-closed | PASS (M2–M4) | Fail-closed tests for insufficient overlap / zero variance / NaN-inf; M5 n/a |
| G2.7 | No `dsr_gate_threshold`; P13 constants unchanged | PASS | No occurrences; `TRIALS_MULTIPLICITY = 776`, P13 files unchanged |
| G2.8 | No LIVE/orders/scheduler | PASS | Boundaries respected in all increments |
| G2.9 | Migrations forward/reverse without data loss | PARTIAL | `0027`–`0029` forward/reverse verified on disposable PostgreSQL 16 (B2-2); full-chain reverse `0021`–`0029` not verified; production apply not authorized |
| G2.10 | B1+P13 regression + separate approval | PASS (regression) / PENDING (sign-off) | All suites green on SQLite and PostgreSQL; formal G2 sign-off remains with the operator |

**G2 verdict: NOT PASSED.** G2.4 requires all five allocation methods to be operational; M5 is
deferred, so the gate cannot be passed. All other criteria are PASS or PARTIAL as listed.
Resolving M5 (reference algorithm or an operator-approved alternative with its actual vector) is
the only remaining blocker for G2.4; B2-7 formal acceptance requires separate operator sign-off.

### 12.4 Terminal readiness (analysis, no parallel architecture)

Existing terminal (Obsidian «Карта экранов», verified via SpannerCG): `/terminal/` (watchlist,
chart, MANUAL/PAPER/LIVE ticket), `/signals/` (manual desk), `/overview/` (KPI, positions,
services, Kill Switch — monitoring), `/strategies/` (Studio + B1 Strategy/StrategyVersion),
`/research/` (Research Gate / backtests). **Missing:** a Portfolios page for the B2 models and
`PortfolioService` (no UI/API). **Paper trading exists at signal/trade level** (PAPER tickets,
outcome evaluation, paper statistics) but **not at portfolio level** (no portfolio allocation in
PAPER mode, no portfolio P&L).

Route to first working terminal and safe paper trading:
1. Read-only `/portfolios/` page (portfolios, memberships with weights, append-only events) in the
   existing App Shell, `login_required`, no trading actions;
2. Operator allocation panel: DRAFT portfolio + PASSED/ACTIVE versions + method M1–M4 via
   `PortfolioService` (one-time allocation semantics, F-2);
3. Portfolio-level PAPER mode: simulate allocations and outcomes without real orders, reusing the
   existing PAPER/outcome-evaluation infrastructure; portfolio P&L tracking;
4. Portfolio KPIs on `/overview/` (allocated total, members, events) — monitoring;
5. M5 resolution (separate decision) → B2-7 formal G2 sign-off. LIVE and scheduler activation
   remain separate approvals and are not part of this route.

---

## 13. Portfolios UI and Portfolio-level PAPER — 2026-12-26 (stage 1–4, awaiting acceptance)

Implemented under operator authorization "Разрешаю этап 1–4":

- **Read-only `/portfolios/` page** (existing App Shell, `login_required`): portfolios, memberships
  with weights, append-only events, per-portfolio PAPER snapshot; navigation link added to
  `templates/base_app.html`.
- **Operator allocation API** `POST /api/portfolios/allocate/` (JSON `portfolio_id`, `version_ids`,
  `method`, `confirm`): login + `strategies.add_portfolio` permission + explicit `confirm=true`;
  delegates to `PortfolioService` (M1–M4 only; M5/unknown rejected; one-time F-2 semantics;
  atomic rollback on domain errors).
- **Portfolio PAPER API** `GET /api/portfolios/<id>/paper/` and domain service
  `apps/strategies/portfolio_paper.py`: compute-on-read virtual positions, entry/exit-mark
  trades, P&L, equity curve and max drawdown derived from aligned 1h observations. **No
  persistence, no migrations, no real orders.** Simulation semantics (constant-weight virtual
  rebalance inside the simulation only) are documented in the module docstring.
- **Overview KPIs:** `dashboard_view` context `portfolio_kpis` + `dashboard.html` card
  (allocated/portfolios count, paper PnL, max drawdown, link to `/portfolios/`).
- `aligned_observation_matrix` gained optional `with_timestamps=True` (backward compatible).

Verification: `apps.execution.tests_portfolios` **11 OK**; full `apps.strategies` **390 OK**
(1 PostgreSQL-only skip); `manage.py check` clean; `makemigrations --check` clean.
Full `apps.execution` suite: 440 tests — 425 passed, 6 failures + 8 errors + 1 skip. The 14
failures are **UNCONFIRMED PRE-EXISTING**, not proven pre-existing: they occur in user-WIP areas
(scheduler lease checkpoint `LeaseAbortedError` in `tests_signals`, and research/lab stale-label
and signals worker-button assertions in files with uncommitted user modifications). A clean HEAD
baseline comparison is impossible because the HEAD migration graph is broken (`execution.0014`
references missing `execution.0013`, which exists only as an untracked user file); classification
is by code-path analysis — the UI-stage diff is additive and does not touch scheduler lease,
research/lab templates or signals worker-button logic.

No real orders, LIVE, scheduler, production DB/migrations, `.env` or Git operations; user dirty
files preserved.

---

## 14. Independent UI-stage review — remarks to preserve (2026-12-26)

Independent read-only review of the Portfolio UI + PAPER + Overview KPIs stage
(REVIEW ONLY; no files changed). Verdict per section: 1 diff/integrity PASS,
2 security PASS, 3 PAPER PASS (with remarks), 4 UI/KPI PASS (with remarks),
5 tests CONDITIONAL. Overall: **CONDITIONAL PASS — no blockers for the UI stage**.

### 14.1 Remarks to preserve (operator-confirmed)

1. PAPER with zero volatility returns flat equity — this is acceptable simulation
   semantics, not an error (paper does not require sigma; M2–M4 fail-closed rules
   do not apply to the paper simulation).
2. `equity_curve` starts after the first bar, while the initial deposit is included
   in the drawdown calculation (peak starts at the deposit).
3. A dedicated PAPER determinism test is still missing (determinism holds by
   construction: sorted memberships/timestamps, no randomness, no `now()`).
4. Multiple portfolios and POST on the read-only page are not covered by dedicated
   tests (the page performs no writes on POST).
5. The 14 `apps.execution` failures have status **UNCONFIRMED PRE-EXISTING**, not
   proven PRE-EXISTING: an isolated module run reproduces the identical set, and the
   code paths do not intersect the UI diff, but a clean HEAD baseline comparison is
   impossible because the HEAD migration graph is broken (`execution.0014` references
   missing `execution.0013`, an untracked user file).

### 14.2 Current project status

| Item | Status |
|---|---|
| B2-0 … B2-4 | Accepted |
| B2-5 M3/M4 | Accepted |
| B2-5 M5 | Deferred (specification contradiction, §11.3) |
| B2-6 PortfolioService | Accepted (with F-1/F-2/F-3 fixes, §12) |
| Portfolio UI + PAPER + Overview KPIs | CONDITIONAL PASS (this review) |
| G2 | NOT PASSED (G2.4 requires 5 methods; M5 deferred) |

### 14.3 Proposed next small stage (documentation only — NO code change authorized)

Close the PAPER loop as a user workflow without changing trading logic:
- verify PAPER reproducibility on a fixed dataset;
- add a PAPER determinism test and an equity-curve initial-point test (remarks 2–3);
- test multiple portfolios separately and POST on the read-only page (remark 4);
- keep the current `apps.execution` caveat (remark 5, UNCONFIRMED PRE-EXISTING);
- prepare the operator PAPER scenario: view → check composition → allocation →
  simulation → KPI analysis.

This decision does **not** authorize code changes. B2-7 and the formal G2 sign-off
remain separate operator decisions.

---

## 15. PAPER-1 — reproducibility and Portfolio-level PAPER closure — 2026-12-26

Authorized scope: code, tests and documentation for PAPER-1 only. No B2-7, M5,
PortfolioService/allocation changes, B1/P13/DSR changes, production operations or Git
operations.

### 15.1 Implemented contract

- `apps/strategies/portfolio_paper.py` now prepends the initial deposit point to
  `equity_curve`. The initial timestamp is **first common closed-bar timestamp minus
  one hour**, i.e. the opening boundary of the first 1h bar. It uses no system time.
- `ENTRY` and `metrics.start` use that opening boundary. Each observation return is
  applied at its own closed-bar timestamp; therefore the first return cannot be
  applied before the virtual entry and no look-ahead is introduced.
- The initial point does not add a trade. There are still exactly two virtual marks:
  `ENTRY` at the opening boundary and `EXIT_MARK` at the last closed bar.
- `metrics.periods` remains the number of return bars; `equity_curve` has
  `periods + 1` points. P&L formulas are unchanged. The drawdown peak starts at the
  initial deposit and the initial curve point is included.
- Zero-volatility input remains valid PAPER input and produces flat equity; M2–M4
  volatility constraints are not imported into PAPER.

### 15.2 Fixed fixture and independent calculation

The fixture in `apps/strategies/tests_paper_1.py` uses 30 fixed UTC hourly closed bars
`t0 = 2026-01-01T00:00:00Z` through `t29 = 2026-01-02T05:00:00Z`, deposit `10000`, and
three participants with weights `40/30/30` percent. Three participants are required by
the existing DB rule `portfolio_const_weight_range`: `const_weight_max <= 0.40`; a
two-participant 50/50 fixture is not valid under that rule.

Independent hand calculation (not computed by the PAPER function):

1. Bar 0 returns `(A,B,C) = (+10%,0,0)`:
   `r = 0.40*0.10 = 0.04`; `equity = 10000*1.04 = 10400`.
2. Bar 28 returns `(-10%,+10%,0)`:
   `r = 0.40*(-0.10) + 0.30*(0.10) = -0.01`;
   `equity = 10400*0.99 = 10296`.
3. All other bars have zero return. Thus `P&L = 10296-10000 = 296`,
   `P&L% = 2.96`, peak `=10400`, and
   `max_drawdown = (10400-10296)/10400*100 = 1.0%`.
4. Final virtual values are `(4118.4, 3088.8, 3088.8)` and unrealized P&L is
   `(118.4, 88.8, 88.8)`. The initial curve point is `10000` at
   `2025-12-31T23:00:00Z`; the first closed-bar point is `10400` at
   `2026-01-01T00:00:00Z`.

The tests also run the same logical fixture with observations inserted in reverse
order and compare the complete normalized results. Separate tests cover flat equity
at zero volatility, multiple independent portfolios, empty/insufficient-data fail-closed
behavior, KPI isolation, and POST to the read-only page without DB writes.

### 15.3 Verification evidence

- RED before the production fix: the new PAPER-1 suite had the expected three failures
  for the missing initial point/start timestamp; fixture setup errors were corrected
  before accepting the RED result.
- `python manage.py test apps.strategies.tests_paper_1 --verbosity 1`
  → **Ran 5 tests — OK**.
- `python manage.py test apps.execution.tests_portfolios --verbosity 1`
  → **Ran 11 tests — OK**.
- `python manage.py test apps.strategies --verbosity 1`
  → **Ran 395 tests — OK (skipped=1)**.
- `python manage.py check` → **System check identified no issues (0 silenced).**
- `python manage.py makemigrations --check --dry-run` → **No changes detected.**
- The full unstable `apps.execution` suite was not used as a PAPER-1 gate. The previously
  documented 14 failures remain **UNCONFIRMED PRE-EXISTING**, not proven pre-existing;
  they were not modified or hidden in this stage.

### 15.4 Operator PAPER scenario

1. Open `/portfolios/` and confirm the portfolio status and composition.
2. Check each membership weight and that the allocation totals 100%.
3. If initial allocation has not yet been performed, use only the permitted operator
   allocation flow with explicit confirmation. Allocation is one-shot under F-2;
   rebalance/replacement is not part of B2-6.
4. Open the portfolio PAPER snapshot and verify deposit, virtual positions,
   `ENTRY`/`EXIT_MARK`, P&L, equity curve and max drawdown.
5. Check the time range, the initial opening-boundary point, and that at least 30 common
   1h observations are available.
6. Save the snapshot and remarks for analysis.

**PAPER is virtual simulation only. It creates no real orders and calls no broker or
execution mechanism. A successful PAPER result does not prove LIVE readiness and is not
authorization for LIVE. M5 is unavailable and G2 is NOT PASSED.**

### 15.5 Changed code files and SHA-256

| File | Before | After |
|---|---|---|
| `apps/strategies/portfolio_paper.py` | `3e7ada89ccd2407739e6d7ec2c201a8d81a1a7eb1da3234011dc3eaebaea8f41` | `0407a9029ad4a4fae47d3fde07402ee6eda3bac85d1e2b242ac9bd9d2e3d66ec` |
| `apps/execution/tests_portfolios.py` | `73c237d0484f61c88563379a866fbc566beab6b6193a2d71ef46325bab122674` | `3d58570105c9f4a1a6cfb2e86781a2472640c6b30f455339b6ba8bd2fbb9e83c` |
| `apps/strategies/tests_paper_1.py` | new file | `2c71583197f1c8411c47c6d6888b63b4ccfb88d6b17976317f31af411b005621` |

Unchanged protected files verified after the run include `portfolio_service.py`,
`portfolio_alloc.py`, `models.py`, `dsr.py` and `gate.py`; no migrations were created.

### 15.6 Status and boundaries

PAPER-1 implementation verification: **PASS**. Operator acceptance remains a separate
review. B2-7/formal G2 sign-off, M5, LIVE, real orders, scheduler, production DB and
production migrations remain unauthorized. No Git operations were performed.

## M5-2B Operator Decisions — ACCEPTED

**Date:** 2026-12-26  
**Operator confirmation:** the user explicitly issued `ACCEPT` for all eight M5-2B
items. These decisions belong to the operator, not to the documentation agent.

**References:**

- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md`
  — SHA-256 `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42`;
- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-operator-confirmation-sheet.md`
  — SHA-256 `2abcd74e8d16e0fd7abd0ec019c1654eae47478ba516cb646e27291de980f24e`.

The approval proposal and confirmation sheet are preserved as historical
pre-confirmation documents. This section records the operator's subsequent ACCEPT
decisions without rewriting those snapshots.

### 1. Standard Maximum Diversification — ACCEPT

**Decision:** use standard Maximum Diversification:

\[
DR_{std}=\frac{\sum_i w_i\sigma_i}{\sqrt{w^T\Sigma_{reg}w}},
\qquad \Sigma_{reg}=\Sigma+10^{-8}I.
\]

**Rationale:** this is the operator-approved standard diversification objective;
`DR_inv` must not be substituted. **References:** specification §2, §3.3, §8.2;
confirmation sheet Decision 1. **Limitations:** `σ_i` comes from the raw diagonal;
regularization applies to the denominator. Mathematical acceptance is not
implementation authorization.

### 2. Arithmetic policy — ACCEPT

**Decision:** use exact rational calculations where required by the specification,
the Decimal(50) reference pipeline, deterministic candidate comparisons, and
largest-remainder rounding to four decimal places, with no hidden normalization,
clipping, or nondeterministic tie-breaks.

**Rationale:** this makes the numerical contract deterministic and reproducible.
**References:** specification §3.3, §4.4, §6.3–6.4, §7; confirmation sheet Decision 2.
**Limitations:** Decimal(50) and exact rational arithmetic can diverge for extremely
close values, including exact-tie decisions; the pinned pipeline and that caveat must
remain documented.

### 3. Singular raw covariance — ACCEPT

**Decision:** strictly reject singular raw covariance with fail-closed behavior.

**Rationale:** an exactly singular raw `Σ` is rejected even if `Σ_reg` after
regularization is positive definite. **References:** specification §4.3–4.4;
confirmation sheet Decision 3. **Limitations:** no pseudo-inverse and no silent
alteration of input data; near-singular but positive-definite matrices remain a
numerical-sensitivity case.

### 4. Continuous control point — ACCEPT

**Decision:** accept the corrected continuous control point:

\[
w_2=\frac{608007}{1760029}\approx0.345452830606768411\ldots
\]

with full vector `(0.4, 0.345452830606768411…, 0.254547169393231589…)`.

**Rationale:** this is an independent mathematical reference point. **References:**
specification §8.2–8.4; confirmation sheet Decision 4. **Limitations:** it is not a
required result of discrete coordinate ascent; the discrete raw and rounded fixture
vectors remain unchanged.

### 5. F-03 latest-window semantics — ACCEPT

**Decision:** use the latest 720 available observations at calculation time, without
adding an `as-of` parameter, and document that there is no point-in-time guarantee for
arbitrary historical walk-forward analysis.

**Rationale:** current-window calculation and historical simulation are distinct; a
historical cutoff would require information available by that past date. **References:**
specification §4.1–4.2; confirmation sheet Decision 5. **Limitations:** compatibility
with M2–M4 does not create a point-in-time guarantee; historical walk-forward requires
separate design if needed.

### 6. F-01/F-02 documentation notes — ACCEPT

**Decision:** retain F-01 and F-02 as LOW documentation notes: clarify whether DR refers
to raw or rounded weights, and state that the stopping criterion does not guarantee a
pairwise local optimum.

**Rationale:** these are documentation clarifications, not algorithm changes.
**References:** specification §6.4, §7, §8.2; confirmation sheet Decision 6.
**Limitations:** the algorithm is unchanged; any further documentation change requires
a separate decision.

### 7. F-04 distinct-pair validation — ACCEPT

**Decision:** make distinct-pair validation mandatory for any future M5 implementation.

**Rationale:** after optional `pair_id` filtering and selection of the last 720 rows,
each participant must contain at most one distinct `pair`; otherwise raise
`InvalidObservationError`, even for disjoint timestamp sets. **References:**
specification §4.1 item 5 and AC-04; confirmation sheet Decision 7. **Limitations:**
existing helpers cannot be reused without this check if they do not themselves ensure
it. This requirement does not authorize implementation.

### 8. F-05…F-08 informational notes — ACCEPT

**Decision:** retain F-05, F-06, F-07, and F-08 as informational notes without expanding
the M5-2B scope or changing M2–M4 or existing conventions.

**Rationale:** only the INFO classification is available; missing details are not
reconstructed. **References:** specification §9 and §12; confirmation sheet Decision 8.
**Limitations:** no scope expansion or M2–M4 change is authorized by these notes.

### Boundaries and final status

These are operator mathematical decisions only. **M5 implementation is not authorized.**
B2-7 has not been started and the G2 status remains unchanged (`NOT PASSED`). No code,
tests, migrations, DB, `.env`, scheduler, infrastructure, B1, P13, DSR, B2-0, M1–M4,
or Git mutations are authorized by this section.

**M5-2B MATHEMATICAL DECISIONS ACCEPTED — IMPLEMENTATION NOT AUTHORIZED**


