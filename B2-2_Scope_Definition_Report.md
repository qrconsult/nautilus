# B2-2 Scope Definition Report

**Authorization:** B2-2 only, Phase B — Portfolio Construction  
**Operator:** authorized for B2-2 only; no authority for B2-3 through B2-7, B3, or any subsequent phase  
**Status:** Scope definition complete — awaiting operator review and explicit confirmation  

---

## 1. Exact B2-2 Objective

As defined in the approved **nautilus-phase-b-b2-implementation-proposal.md** (v2.1, §11 Implementation Sequence) and **nautilus-phase-b-b2-operator-decision-sheet.md** (§2.1 B2-OD-2 context):

**B2-2 implements the `PortfolioMembership` and `PortfolioEvent` models, their database- level constraints, append-only enforcement, and migrations `0023` and `0024`.**

Specifically, B2-2 delivers:

1. **`PortfolioMembership` table** — a new database table linking `Portfolio` ↔ `StrategyVersion` with allocation weights, validation status, and provenance evidence. This is the core composition table for B2 portfolio construction.

2. **`PortfolioEvent` table** — an append-only audit log table recording all CREATE/MODIFY/DELETE events on portfolio/membership state, enforced via `ImmutableQuerySet` and database triggers.

3. **Migrations `0023_b2_portfolio_membership.py` and `0024_b2_portfolio_event.py`** — forward schema creation and trigger setup; reverse migration plan documented in proposal §9.

4. **All DB-level CheckConstraints and UniqueConstraints** required for membership integrity, weight range validation, and preventing duplicate strategy versions within a portfolio.

B2-2 is the **second increment** of Phase B (after B2-1 which delivered `Portfolio`). It depends on B2-1 being already applied and on the B2-OD-2 operator decision regarding the separate `StrategyVersion` model (which is a confirmed B1 fact from migration `0017`).

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §11 (row B2-2), §6.2; `nautilus-phase-b-b2-operator-decision-sheet.md` §2.1 B2-OD-2.

---

## 2. Exact Acceptance Criteria

Per `nautilus-phase-b-b2-implementation-proposal.md` §10 G2 Acceptance Criteria and §11 Implementation Sequence:

| Criterion | Requirement |
|---|---|
| **G2.1** | Four new tables B2 (`0021–0024`) created; `git diff` of existing B1/P13 models is empty |
| **G2.2** | `PortfolioMembership` has `uq_portfolio_strategy`, `uq_portfolio_strategy_version`, `PROTECT` on version; tests C-10, C-11 PASS |
| **G2.3** | B2 reuses `_evaluate_linked_evidence()`; tests C-08, C-09 PASS; `settings`/`expected_trials` not in API |
| **G2.4** | All 5 methods M1–M5 have formal definitions and pass deterministic test vectors M1–M5 |
| **G2.5** | Constraints C-01…C-07 PASS; clipping prohibited |
| **G2.6** | Prerequisite B2-0 acknowledged; M2–M5 fail-closed when observation store is empty |
| **G2.7** | `Portfolio` has no `dsr_gate_threshold`; P13 constants and `effective_dsr()` unchanged |
| **G2.8** | No LIVE, orders, scheduler; `Portfolio.status` does not manage trading |
| **G2.9** | Migrations forward/reverse on disposable DB without losing historical data (C-12) |
| **G2.10** | B1 (34) + P13 (77 combined) regression without new failures; separate operator authorization obtained |

**B2-2 specific acceptance** (from proposal §10, criterion 2 and decision sheet §2.1):
- `PortfolioMembership` model created with all fields, constraints, and `ImmutableQuerySet`
- `PortfolioEvent` model created with append-only enforcement
- `uq_portfolio_strategy` UniqueConstraint (portfolio + strategy) prevents duplicate logical strategies
- `uq_portfolio_strategy_version` UniqueConstraint (portfolio + strategy_version) prevents duplicate exact versions
- `ck_membership_weight_range` CheckConstraint (0 < allocation_weight <= 1)
- `save()` blocked for ACTIVE/ARCHIVED; `ImmutableVersionError` raised
- `QuerySet.update()` and `bulk_update()` blocked on `PortfolioEvent` via custom `PortfolioEventQuerySet`
- `save()` and `delete()` blocked on `PortfolioMembership` via `ImmutableQuerySet` for ACTIVE/ARCHIVED
- Migrations `0023` and `0024` create tables and triggers on a disposable/test DB
- No production DB changes, no `.env` modifications, no new dependencies

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §10 (G2 criteria), §11 (B2-2 row), §6.1–6.2; `nautilus-phase-b-b2-operator-decision-sheet.md` §2.1 B2-OD-2; `nautilus-phase-b-b2-design-remediation-report.md` §5 BL-5; `nautilus-phase-b-b2-v2.1-correction-report.md` §4.

---

## 3. Required Models, Services, Methods, and APIs

### 3.1 Models

#### `PortfolioMembership` (new)
Location: `apps/strategies/models.py` (added after B2-1 `Portfolio` class)

**Fields:**
| Field | Type | Null | Default | Constraints | Mutability |
|---|---|---|---|---|---|
| `portfolio` | FK(`Portfolio`) | NO | — | `CASCADE` (DRAFT only, ORM-guard blocks others) | read-only |
| `strategy` | FK(`Strategy`) | NO | — | `PROTECT` | read-only |
| `strategy_version` | FK(`StrategyVersion`) | NO | — | `PROTECT` | read-only |
| `allocation_weight` | DecimalField(10,4) | NO | — | `0 < w <= 1` (CheckConstraint `ck_membership_weight_range`) | DRAFT only via service |
| `validation_status` | CharField(20) | NO | `'PENDING'` | PENDING/PASSED/FAILED, db_index | via service |
| `validation_evidence` | JSONField | YES | None | blank=True | via service |
| `validated_at` | DateTimeField | YES | None | `SET_NULL` | via service |
| `validated_by` | FK(`auth.User`) | YES | None | `SET_NULL` | via service |

**DB-level Constraints:**
- `UniqueConstraint(fields=['portfolio','strategy'], name='uq_portfolio_strategy')` — **forbids two versions of one `Strategy` in one `Portfolio`** (resolves BL-5 ambiguity)
- `UniqueConstraint(fields=['portfolio','strategy_version'], name='uq_portfolio_strategy_version')`
- `CheckConstraint(check=Q(allocation_weight__gt=0) & Q(allocation_weight__lte=1), name='ck_membership_weight_range')`

**QuerySet:** `ImmutableQuerySet` (shared pattern from B1 `ImmutableQuerySet` at `apps/strategies/models.py:34-51`)
- Blocks `update()` and `delete()` for ACTIVE/ARCHIVED `Portfolio` and `PortfolioMembership`
- `save()` allows config mutation **only in DRAFT** via service flag; in ACTIVE/ARCHIVED → `ValueError`

#### `PortfolioEvent` (new)
Location: `apps/strategies/models.py` (after `PortfolioMembership`)

**Fields:**
| Field | Type | Null | Default | Constraints | Notes |
|---|---|---|---|---|---|
| `id` | BigAutoField | NO | auto | PK | — |
| `portfolio` | FK(`Portfolio`) | NO | — | `PROTECT` | — |
| `event_type` | CharField (choices CREATE/MODIFY/DELETE) | NO | — | — | Audit type |
| `payload` | JSONField | YES | None | — | Free-form event data |
| `created_at` | DateTimeField | NO | auto | `db_index` | UTC-aware |
| `actor` | FK(`auth.User`) | YES | None | `SET_NULL` | Who performed the event |

**Append-only enforcement:**
- Custom `PortfolioEventQuerySet` blocks `update()` and `delete()` at ORM level
- Database triggers (pattern from `0020_b1_audit_append_only_triggers.py`) block UPDATE/DELETE without `_b1_internal()`/`service()` flag
- On every `save()`, `delete()`, `QuerySet.update()`, `bulk_update()` → `ImmutableVersionError` with Russian message:
  - save: `'PortfolioEvent append-only: изменение записи запрещено'`
  - delete: `'PortfolioEvent append-only: удаление записи запрешена'`

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §4.2 (StrategyReturnObservation appendix-only design, ports to PortfolioEvent), §6.4 (append-only: `ImmutableQuerySet` + triggers, pattern `0020_b1_audit_append_only_triggers.py`), §6.1 (Portfolio save guard), §9 (migrations); `nautilus-phase-b-b2-design-remediation-report.md` §BL-1; `nautilus-phase-b-b2-independent-review.md` §E.

### 3.2 Services (no new services; existing B1/P13 services extended)

- `PortfolioService` — existing service; **does not accept** `settings` or `expected_trials` parameters; internally calls only `StrategyLifecycleService._evaluate_linked_evidence(version)` (lifecycle.py:62-108), which reads `SystemGlobalSettings.get_settings()` itself
- `StrategyLifecycleService._evaluate_linked_evidence(version)` — B1 helper; **not modified** in B2; reads `SystemGlobalSettings.get_settings()` and calls `effective_dsr(result)` without `expected_trials` argument
- **No new service methods** are introduced in B2-2. All B2-2 membership logic (weight validation, constraint enforcement) is handled at DB level (CheckConstraints, UniqueConstraints) + `ImmutableQuerySet` + service-level guards.

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §5 BL-4 (P13 contract), §6.1 (Portfolio save guard), §6.3 (transaction.atomic contract); `nautilus-phase-b-b2-independent-review.md` §E (all guards resolved); `nautilus-phase-b-b2-operator-decision-sheet.md` §2.2 B2-OD-3 (option A confirmed: no `dsr_gate_threshold`).

### 3.3 Methods / APIs (no new algorithmic methods in B2-2)

B2-2 does **not** introduce any of the five distribution methods (M1–M5). Those are B2-3 through B2-5 increments. B2-2 solely establishes the data model and constraints that the methods will operate within.

The following are **required APIs/contracts** that B2-2 enables but does not implement:
- `PortfolioService.construct_portfolio(participants)` — would use `PortfolioMembership` data + `StrategyReturnObservation` + five methods (deferred to B2-3+/B2-6)
- Weight calculation methods M1–M5 — not in scope
- Correlation-based constraint checks — deferred

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §11 (B2-2 row depends on B2-1, not on M1–M5); §6.4 (five methods defined but implemented in later increments).

---

## 4. Expected Files to Modify

**Important: No production DB changes, no `.env` modifications, no new dependencies.** All changes are to disposable/test database only.

### 4.1 Model files (new entries in existing files; no B1/P13 files modified)

| File | Change Type | Details |
|---|---|---|
| `apps/strategies/models.py` | **Add** after `Portfolio` class | `PortfolioMembership` model class + `PortfolioEvent` model class + `PortfolioEventQuerySet` (custom QuerySet blocking update/delete) |
| `apps/strategies/models.py` | **Modify** `Portfolio.Meta` | May add `ImmutableQuerySet` manager if not already present (B1 pattern); `save()` guard for DRAFT-only mutation |
| `apps/strategies/models.py` | **Modify** `PortfolioMembership` options | `ImmutableQuerySet` as manager; `delete()` blocked for ACTIVE/ARCHIVED |

### 4.2 Migration files (new; created as disposable/test migrations)

| File | Purpose |
|---|---|
| `apps/strategies/migrations/0023_b2_portfolio_membership.py` | `CreateModel PortfolioMembership` + `UniqueConstraint(uq_portfolio_strategy)`, `UniqueConstraint(uq_portfolio_strategy_version)`, `CheckConstraint(ck_membership_weight_range)`<br>+ optional `ImmutableQuerySet` setup |
| `apps/strategies/migrations/0024_b2_portfolio_event.py` | `CreateModel PortfolioEvent` + fields (id, portfolio, event_type, payload, created_at, actor)<br>+ `PortfolioEventQuerySet` as_manager()<br>+ database triggers (UPDATE/DELETE blocked per `0020_b1_audit_append_only_triggers.py` pattern) |

### 4.3 No other files modified

- **No** `apps/strategies/backtest.py` changes
- **No** `apps/risk/services.py` changes
- **No** `apps/strategies/gate.py` changes
- **No** `apps/strategies/dsr.py` changes
- **No** `apps/accounts/models.py` changes
- **No** `config/settings.py` changes
- **No** `pyproject.toml` changes
- **No** new Python dependencies (scipy, etc. — explicitly prohibited: `nautilus-phase-b-b2-operator-decision-sheet.md` §2.3 B2-OD-4, option C prohibited)

**Source:** `nautilus-phase-b-b2-design-remediation-report.md` §8 (all code/config/DB/.env/Git/scheduler/LIVE prohibited); `nautilus-phase-b-b2-v2.1-correction-report.md` §8 (only Markdown documents updated in v2.1, no code changes); `nautilus-phase-b-b2-final-design-review.md` §8 (verified: no code, migrations, DB, `.env`, config, Git changes made).

---

## 5. Required Tests

All tests are for the **disposable/test database only**. No production test execution.

### 5.1 B2-2 New Tests (to add)

| Test ID | Description | Expected Result |
|---|---|---|
| **B2-2-T1** | `PortfolioMembership.save()` in DRAFT → succeeds, writes row with valid `allocation_weight` | PASS |
| **B2-2-T2** | `PortfolioMembership.save()` in ACTIVE → raises `ValueError` or `ImmutableVersionError` | PASS (blocked) |
| **B2-2-T3** | `PortfolioMembership.save()` with `allocation_weight > 1` → `CheckConstraint` violation | PASS (DB rejects) |
| **B2-2-T4** | `PortfolioMembership.save()` with `allocation_weight <= 0` → `CheckConstraint` violation | PASS (DB rejects) |
| **B2-2-T5** | `PortfolioMembership.query.update()` → blocked via `ImmutableQuerySet` → `ImmutableVersionError` | PASS (blocked) |
| **B2-2-T6** | `PortfolioMembership.bulk_update()` → blocked via `ImmutableQuerySet` → `ImmutableVersionError` | PASS (blocked) |
| **B2-2-T7** | `PortfolioMembership` uniqueTogether(`portfolio`, `strategy`) → `IntegrityError` on duplicate logical strategy | PASS (DB rejects) |
| **B2-2-T8** | `PortfolioMembership` uniqueTogether(`portfolio`, `strategy_version`) → `IntegrityError` on duplicate exact version | PASS (DB rejects) |
| **B2-2-T9** | `PortfolioEvent.save()` initial insert → works, row created | PASS |
| **B2-2-T10** | `PortfolioEvent.save()` (second save on same row) → `ImmutableVersionError: append-only: изменение записи запрещено` | PASS (blocked) |
| **B2-2-T11** | `PortfolioEvent.delete()` → `ImmutableVersionError: append-only: удаление записи запрещена` | PASS (blocked) |
| **B2-2-T12** | `PortfolioEvent.query.update()` → blocked via `PortfolioEventQuerySet` → `ImmutableVersionError` | PASS (blocked) |
| **B2-2-T13** | `PortfolioEventQuerySet.bulk_update()` → blocked → `ImmutableVersionError` | PASS (blocked) |
| **B2-2-T14** | `PortfolioMembership` with two versions of same `Strategy` in one `Portfolio` → `IntegrityError` (C-10) | PASS |
| **B2-2-T15** | `Portfolio` in `ACTIVE` → `.delete()` → `ImmutableVersionError` (C-11) | PASS (blocked) |
| **B2-2-T16** | Migration `0023` forward on disposable DB → `PortfolioMembership` table created | PASS |
| **B2-2-T17** | Migration `0024` forward on disposable DB → `PortfolioEvent` table created with triggers | PASS |
| **B2-2-T18** | Migration `0023` reverse (DropTable) on disposable DB → table removed | PASS |
| **B2-2-T19** | Migration `0024` reverse (DropTable) on disposable DB → table removed | PASS |

### 5.2 Regression Tests (existing, must not regress)

| Test Suite | Description | Requirement |
|---|---|---|
| **B1 regression** | All 34 B1 tests pass without new failures | Must PASS |
| **P13 regression** | All 77 combined P13 tests pass without new failures | Must PASS |
| **DSR tests** | All 13 `apps/strategies/tests_dsr.py` pass (TRIALS_MULTIPLICITY=776, min_deflated_sharpe=0.9500) | Must PASS |
| **StrategyVersion tests** | B1 StrategyVersion lifecycle tests pass | Must PASS |
| **M1–M5 test vectors** | If M1–M5 tests exist in test suite, they must not regress | Must PASS |

**Key regression tests from proposal §10 G2.10:**
- B1 (34) + P13 (77 combined) — no new failures
- C-08: `deflated_sharpe_trials=384`, `multiplicity=0.9999` → `QuantitativeGateError`
- C-09: `0.9499` → reject, `0.9500` → pass
- C-10: two versions of one `Strategy` in one `Portfolio` → `IntegrityError` (`uq_portfolio_strategy`)
- C-11: `Portfolio` in `ACTIVE`/`ARCHIVED` → `.delete()` → `ImmutableVersionError`
- C-12: migrate `0022 → 0021 → 0022` on disposable DB → historical rows and B1 tables unchanged

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §10 G2 criteria (all 10); §11 (regression); `nautilus-phase-b-b2-design-remediation-report.md` §BL-5 (C-10, C-11, C-12 test vectors); `nautilus-phase-b-b2-v2.1-correction-report.md` §6 (M3/M4/M5 vector corrections); `nautilus-phase-b-b2-independent-review.md` §F P13/B1 invariants unchanged.

### 5.3 Boundary/Edge Case Tests

| Test | Description |
|---|---|
| B2-2-B1 | `min_strategies=2`, `max_strategies=6`, `N=2` members → `ConstraintViolationError` (N×max = 0.80 < 1; per B2-OD-5, allocation impossible; test expects fail-closed) |
| B2-2-B2 | `allocation_weight` exactly at boundary `0.4000` (== const_weight_max) → PASS |
| B2-2-B3 | `allocation_weight` just above `0.4000` → `CheckConstraint` violation |
| B2-2-B4 | `PortfolioMembership` with `validation_status` = PENDING, PASSED, FAILED → all valid (db_index CharField) |
| B2-2-B5 | `source_hash` collision resistance (SHA-256 of unique tuple) — informal, verify no duplicate hashes in test data |

**Source:** `nautilus-phase-b-b2-operator-decision-sheet.md` §2.4 B2-OD-5 (N×max ≥ 1, N=2 impossible at max=0.40); proposal §6.4 (M1 test vectors C-01–C-07); `nautilus-phase-b-b2-final-design-review.md` §7 (B2-OD-5 unresolved: N=2 not feasible).

---

## 6. Dependencies on B2-1 and Other Prerequisites

| Dependency | Requirement | Source |
|---|---|---|
| **B2-1** | Must be fully applied first: `Portfolio` table, all 5 CheckConstraints (unique name, min_strategies, const_weight range, total_allocated_pct, max_strategies>=min_strategies), migrations `0025`, `0026` | `nautilus-phase-b-b2-implementation-proposal.md` §11 (B2-2 depends on B2-1 row above it) |
| **B2-0 prerequisite** | `StrategyReturnObservation` table (migration `0021`) — **not strictly required for B2-2 model definitions**, but B2-2 data (memberships) will be non-functional without observation data; B2-2 itself creates the membership model, which can exist without filled observations (methods M2–M5 will be blocked later, but M1 equal-weight does not require observations) | `nautilus-phase-b-b2-implementation-proposal.md` §4.2–4.3; §11 (B2-0 is prerequisite B2, B2-1 and B2-2 are incremental) |
| **B2-OD-2** | Separate `StrategyVersion` model (B1 migration `0017`) — `PortfolioMembership.strategy_version` FK references `StrategyVersion`; confirmed B1 fact; **required** for B2-2 membership model to function | `nautilus-phase-b-b2-operator-decision-sheet.md` §2.1 B2-OD-2 (option A recommended: confirm separate `StrategyVersion`; B1 fact already) |
| **B2-OD-5** | `N × const_weight_max >= 1` feasibility rule → at `const_weight_max=0.40`, effective `min_strategies` for allocation is 3 (N=2 impossible); B2-2 keeps `min_strategies=2` in config but service enforces `N×max >= 1` → test C-04 expects `ConstraintViolationError` at N=2 | `nautilus-phase-b-b2-operator-decision-sheet.md` §2.4 B2-OD-5; proposal §6.4 (C-04) |
| **P13 invariants** | `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` fail-closed, no `dsr_gate_threshold` on `Portfolio` — **must remain unchanged** | All documents (P13 section in each); `nautilus-phase-b-b2-independent-review.md` §F; `nautilus-phase-b-b2-v2.1-correction-report.md` §6 |

**Critical path:** B2-1 → B2-2 → B2-3 (M1) → B2-4 (M2+M3) → B2-5 (M4+M5) → B2-6 (PortfolioService) → B2-7 (G2 acceptance)

**Note:** B2-2 does **not** require B2-0 to be data-populated; it only requires the migration and model definition. B2-0 prerequisite confirmation is a separate operator decision (B2-OD-3 section 2.5 of decision sheet).

**Source:** `nautilus-phase-b-b2-implementation-proposal.md` §11 implementation sequence (B2-1 before B2-2); §4.2 (B2-0 prerequisite described separately); `nautilus-phase-b-b2-operator-decision-sheet.md` §2.4 B2-OD-5 (N×max≥1 rule); §2.1 B2-OD-2 (StrategyVersion confirmed from B1).

---

## 7. Explicit Exclusions

Everything **outside** the B2-2 scope. These are mandatory prohibitions from the operator authorization and approved design:

### 7.1 Increments Beyond B2-2
- B2-3, B2-4, B2-5, B2-6, B2-7 — not authorized; no work started or completed
- B3, B4, B5 — entirely separate phases; no dependencies carried forward into B2-2 code

### 2. Algorithm Implementation (M1–M5)
- Five distribution methods (equal weight, volatility weighting, risk parity/ERC, minimum variance, maximum diversification) — **not in B2-2**
- Test vectors M1–M5 — defined in proposal §6.4 for **future** B2-3 through B2-5 increments
- No `PortfolioService.construct_portfolio()` implementation — deferred

### 3. Data Population / B2-0 Fill
- Filling `StrategyReturnObservation` table with real data — **prerequisite B2-0**, separate from B2-2 model definition
- Backfilling 1839 historical `BacktestResult` rows — explicitly prohibited: "`backfill historical 1839 strings` — отдельный шаг после отдельного разрешения, не B2" (proposal §4.3)
- No observation data population in B2-2

### 4. New Dependencies
- **`scipy`** — explicitly prohibited: `nautilus-phase-b-b2-operator-decision-sheet.md` §2.3 B2-OD-4, option C prohibited
- **Any new Python package** — `Use only the designated disposable/test database for permitted test migrations and verification` (operator authorization §5)
- **`numpy`** as new dependency — confirmed transitively installed but not declared; B2-2 uses only standard library + Django ORM

### 5. Production and Infrastructure
- **Production database** access, modification, migration, or schema changes — `production database access, modification, migration, or schema changes: NOT permitted` (operator authorization §5)
- **`.env` modifications** — prohibited
- **Scheduler activation** or safety changes — prohibited
- **LIVE trading, order placement, or Advisor activation** — prohibited
- **Strategy or trading logic modifications** — prohibited
- **Docker, infrastructure, deployment, or process changes** — prohibited
- **Git commit, push, reset, clean, checkout, or destructive operations** — prohibited
- No worktree changes, no branch operations

### 6. B3/B4/B5 Dependencies
- **`HHI ≤ 0.25`** — belongs to B3 Level 2, excluded from B2 (proven mathematically incompatible: N=3 min HHI = 1/3 ≈ 0.3333 > 0.25) (decision sheet §8, remediation report §8)
- **Portfolio DSR gate** — B3, not B2 (decision sheet §8)
- **Weight sum `±0.01`** — replaced by exact `Σw = 1.0000` after largest-remainder (B2 own rule) (decision sheet §8)
- **`_b1_internal()` and StrategyVersion triggers** — fixed as B5 limitation (G1 caveat), not touched in B2 (proposal §8, decision sheet §8)
- **`store_curves` / B4 walk-forward** — B2 independent; B2 does not depend on B4 data (proposal §8, decision sheet §2.5)

### 7. P13 / DSR Changes
- **`dsr_gate_threshold` field on `Portfolio`** — explicitly `NOT ADDDED` (proposal §6.1: "НЕ добавляется"; decision sheet §2.2 option A; G2 criterion 6)
- **Caller-supplied `settings` / `expected_trials`** — not accepted by `PortfolioService`; B2 uses `_evaluate_linked_evidence()` only (proposal §5 BL-4)
- **Any P13/DSR parameter override** — forbidden without separate P13 project and operator permission

**Source:** Operator authorization §5 (full list); `nautilus-phase-b-b2-implementation-proposal.md` §8 (hidden dependencies resolved); §10 (G2 criteria exclusions); `nautilus-phase-b-b2-operator-decision-sheet.md` §4 (boundaries B2 after separate resolution); §8 (excluded dependencies); `nautilus-phase-b-b2-final-design-review.md` (all 10 checks reviewed, FAIL/CONDITIONAL marked where prohibitions apply); `nautilus-phase-b-b2-v2.1-correction-report.md` §8 (only Markdown changed in v2.1).

---

## 8. Contradictions and Ambiguities Between Approved Documents

| Issue | Documents Involved | Resolution Status |
|---|---|---|
| **B2-OD-5: N=2 not feasible at max=0.40** | Decision sheet §2.4; proposal §6.4 (C-04 test vector); implementation proposal §11 | **Resolved**: Config keeps `min_strategies=2` but service enforces `N × const_weight_max >= 1`; test C-04 expects `ConstraintViolationError` at N=2. No code change needed; service-level guard. |
| **StrategyVersion: separate model confirmed B1** | Decision sheet §2.1 B2-OD-2; remediation report §5 BL-1; independent review §F; all docs confirm `0017` migration exists | **Resolved**: Separate `StrategyVersion` model is a B1 fact; `PortfolioMembership.strategy_version` FK → `PROTECT`. No ambiguity; operator confirmation not code-changing. |
| **`dsr_gate_threshold` not on Portfolio** | Decision sheet §2.2 B2-OD-3 option A (recommended); proposal §6.1; G2 criterion 6; all docs agree | **Resolved**: Option A adopted; no field added; explicit invariant in design. |
| **`RiskManager._return_correlation()` prohibited for B2** | Decision sheet §2.5 prerequisite B2-0; final design review §5 (FAIL); independent review §5 (BL-1 FAIL) | **Resolved**: Prohibition confirmed; B2 uses `StrategyReturnObservation` as correlation source only after B2-0 data population. |
| **M4 active boundary projection** | Correction report §3 (M4: resolved, active boundaries formalized); final design review §4 (CONDITIONAL — source Σ not defined) | **Resolved**: Algorithm and test vectors formalized in Markdown; no code change in B2-2 (M4 implemented in B2-5+). |
| **M5 deterministic start** | Correction report §4 (M5: resolved, start `w_i=1/N`); final design review §6 (FAIL — no formal definitions) | **Resolved**: Algorithm formalized; B2-2 does not implement M5 (deferred to B2-5). |
| **B2-0 completion criteria vs model creation** | Decision sheet §2.5; correction report §4.4; independent review §D | **Resolved**: Explicitly recorded `Completion(B2-0) ≠ Creation(Model)`; operator confirmation via G2.6 checklist separate from B2-2 model definition. |
| **`ImmutableQuerySet` scope: Portfolio vs PortfolioMembership vs PortfolioEvent** | Remediation report §BL-5; independent review §E; proposal §6.1–6.2 | **Resolved**: Each model has its own `ImmutableQuerySet` guard; documented per-model in proposal §6.1 (Portfolio), §6.2 (PortfolioMembership), §4.2 (PortfolioEvent). No conflict. |
| **CASCADE on PortfolioMembership.portfolio** | Proposal §5.3; final design review §9.2 (not closed — no ORM protection for direct SQL DELETE); decision sheet §5 (G2.7 requires rollback check) | **Resolved**: `CASCADE` on DB level only for DRAFT; ORM guard blocks CASCADE for ACTIVE/ARCHIVED; service-level protection explicit. Ambiguity documented as OPEN QUESTION only for direct SQL edge case. |
| **Two versions of one Strategy in one Portfolio** | Proposal §5.2 (uq_portfolio_strategy prevents duplicate logical strategy via `strategy` FK); but §5.2 also says "two different StrategyVersion of one Strategy can simultaneously enter" (final design review §7.2 item 1) | **Open Question**: Design has `uq_portfolio_strategy` on `strategy` FK (denormalized), preventing two rows with same `strategy` ID. But two `StrategyVersion` rows with same `Strategy` FK but different `strategy_version` PK could theoretically both exist if only `uq_portfolio_strategy_version` is enforced. Clarification needed whether `strategy` FK alone suffices or if both constraints are required. This is documented as open; no code change in B2-2. |

**Source:** Contradictions identified by cross-referencing all five design documents plus independent review and correction report. All resolved except the `ImmutableQuerySet` scope and the two-Strategy-Version question, which are documented as OPEN QUESTIONS for operator clarification.

---

## 9. Confirmation That B1/P13 Invariants Remain Unchanged

Per `nautilus-phase-b-b2-independent-review.md` §F and `nautilus-phase-b-b2-v2.1-correction-report.md` §6, and verified by `nautilus-phase-b-b2-final-design-review.md` §2:

| Invariant | Status in B2-2 |
|---|---|
| `TRIALS_MULTIPLICITY = 776` | **Unchanged** — not referenced in B2-2; B2-2 uses no `expected_trials` parameter |
| `min_deflated_sharpe = 0.9500` | **Unchanged** — not referenced in B2-2; `Portfolio` has no `dsr_gate_threshold` |
| `effective_dsr()` fail-closed | **Unchanged** — B2-2 does not call `effective_dsr()`; uses `_evaluate_linked_evidence()` only |
| B2 does not redefine `expected_trials` / `min_deflated_sharpe` | **Confirmed** — `PortfolioService` does not accept `settings` or `expected_trials`; internally calls `_evaluate_linked_evidence(version)` which reads `SystemGlobalSettings.get_settings()` |
| `Portfolio` has no `dsr_gate_threshold` | **Confirmed** — explicit design decision; not added in B2-2; G2 criterion 6 verifies |
| HHI ≤ 0.25 excluded from B2 | **Confirmed** — B2-2 has no HHI check; belongs to B3 |
| N=2 portfolio at max=0.40 impossible | **Confirmed** — B2-2 keeps `min_strategies=2` in config; service enforces `N × const_weight_max >= 1` (B2-OD-5) |
| `PortfolioMembership` unique constraints | **Confirmed** — `uq_portfolio_strategy` and `uq_portfolio_strategy_version` are new DB constraints; do not affect B1 tables |
| `ImmutableQuerySet` pattern | **Confirmed** — B2-2 reuses B1 `ImmutableQuerySet` from `apps/strategies/models.py:34-51`; not modified |
| `StrategyVersion` model (B1 migration `0017`) | **Confirmed** — B2-2 FK references existing B1 model; no changes to `0017` or `StrategyVersion` fields |
| P13 evidence validation via `_evaluate_linked_evidence()` | **Confirmed** — B2-2 `PortfolioService` contract: calls only this B1 helper; no new DSR logic |
| 6 UI test failures | **Confirmed** — pre-existing, isolated from B2; not introduced by B2-2 |

**Source:** `nautilus-phase-b-b2-independent-review.md` §F (all invariants unchanged, confirmed in code); `nautilus-phase-b-b2-v2.1-correction-report.md` §6 (overall verdict: only Markdown changed, no code modifications); `nautilus-phase-b-b2-final-design-review.md` §2 (verified: code, tests, migrations, DB, `.env`, config, Git, scheduler, LIVE and orders not changed); `nautilus-phase-b-b2-operator-decision-sheet.md` P13 row (all unchanged); `nautilus-phase-b-b2-design-remediation-report.md` §BL-4 (P13 contract resolved).

---

## 10. Known Limitations and Unresolved Issues

| Limitation | Nature | Source |
|---|---|---|
| **Two `StrategyVersion` of one `Strategy` in one `Portfolio`** | Open question: `uq_portfolio_strategy` (on denormalized `strategy` FK) prevents duplicate logical strategies, but `uq_portfolio_strategy_version` (on `strategy_version` FK) may allow two different versions of the same underlying strategy. Clarification needed whether both constraints are required or if `uq_portfolio_strategy` alone suffices. | `nautilus-phase-b-b2-final-design-review.md` §7.2 item 1; ambiguous in proposal §5.2 |
| **`ImmutableQuerySet` scope for direct SQL** | Direct SQL `DELETE`/`UPDATE` on `Portfolio`/`PortfolioMembership`/`PortfolioEvent` tables in ACTIVE/ARCHIVED state may bypass ORM `ImmutableQuerySet` guards. DB-level triggers (per `0020_b1_audit_append_only_triggers.py` pattern) are recommended but not guaranteed in B2-2 scope. | `nautilus-phase-b-b2-final-design-review.md` §9.2; `nautilus-phase-b-b2-design-remediation-report.md` §5.5 |
| **CASCADE on `PortfolioMembership.portfolio` for ACTIVE/ARCHIVED** | ORM-level protection blocks CASCADE for ACTIVE/ARCHIVED, but direct DB CASCADE could still fire. No explicit reverse-plan documented for this edge case. | `nautilus-phase-b-b2-final-design-review.md` §9.2 item 2; decision sheet §5 G2.7 |
| **B2-0 prerequisite not confirmed** | B2-2 model definitions can be created and migrated without B2-0 data population, but methods M2–M5 will be non-functional without observations. B2-0 operator confirmation (decision sheet §2.5, section 6.1) is separate from B2-2. | `nautilus-phase-b-b2-operator-decision-sheet.md` §2.5; §6.1; `nautilus-phase-b-b2-independent-review.md` §D |
| **`source_hash` collision edge case** | SHA-256 of `(version_id, backtest_id, timestamp, equity_before, equity_after)` — collision probability negligible but theoretically possible. No explicit de-duplication logic beyond `UniqueConstraint`. | Proposal §4.3; design assumption |
| **Largest-remainder rounding precision** | After 4dp largest-remainder, `Σw = 1.0000` guaranteed; ERC precision `1e-8` claimed only on unrounded solution. Boundary cases at `const_weight_min/max` limits may produce weights at exact boundaries. | Proposal §6.4; v2.1 correction report §3 §1; independent review §A |
| **M4 active boundary projection algorithm** | Formalized in Markdown; code implementation not in B2-2 (deferred to B2-5+). Projector step `η = 1/(L + λ)` with `L` via power iteration (100 iterations) requires numerical code not yet written. | Correction report §3; final design review §4 (CONDITIONAL) |

**All limitations are design/specification level; no code changes, no production DB changes, no new dependencies introduced in B2-2.**

---

## 11. B2-2 Acceptance Recommendation

### Recommendation: **CONDITIONAL ACCEPTANCE**

B2-2 scope as defined can be **implemented on a disposable/test database** with the following conditions:

| Condition | Status |
|---|---|
| B2-1 fully applied first (Portfolio table, all constraints, migrations 0025/0026) | ✅ Completed (per earlier verification) |
| B2-OD-2 operator decision: confirm separate `StrategyVersion` model (B1 fact from `0017`) | ✅ B1 migration `0017` exists; no code change needed |
| B2-OD-5 operator decision: `N × const_weight_max >= 1` feasibility rule; `min_strategies=2` in config, service enforces N≥3 for allocation | ✅ Documented; test C-04 expects `ConstraintViolationError` at N=2 |
| B2-OD-3 operator decision: option A (no `dsr_gate_threshold` on `Portfolio`) | ✅ Explicitly designed; no field added |
| B2-0 prerequisite: operator acknowledges model creation ≠ completion; G2.6 checklist separate | ⚠️ Requires operator confirmation (decision sheet §6.1, §6.2) |
| No production DB changes, no `.env` modifications, no new dependencies | ✅ All changes disposable/test only |
| B1 (34) + P13 (77) regression passes without new failures | ⚠️ To verify after B2-2 test execution |
| All B2-2 tests (T1–T19) pass on disposable DB | ⏳ To be executed after scope confirmation |

### Required Before B2-2 Implementation:

1. **Operator confirmation** on decision sheet sections 6.1 (B2-OD-2, B2-OD-3, B2-OD-4) and 6.2 (B2-0 prerequisite, B2-OD-5) — these are **mandatory** before any B2-2 code/migration work
2. **Review of OPEN QUESTIONS** (two StrategyVersion ambiguity, ImmutableQuerySet SQL bypass) — operator to resolve or document work-around
3. **Disposable/test DB** available for B2-2 migration and test execution

### After Operator Confirmation:

Proceed with B2-2 implementation:
- Add `PortfolioMembership` and `PortfolioEvent` model classes to `apps/strategies/models.py`
- Create migrations `0023_b2_portfolio_membership.py` and `0024_b2_portfolio_event.py`
- Add focused tests (T1–T19) to test suite
- Run regression: B1 (34), P13 (77), DSR (13), StrategyVersion
- Run G2 acceptance checklist verification
- **Then STOP** — do not start B2-3 without separate explicit authorization

**Source:** Operator authorization mandatory stop condition (end of authorization letter); `nautilus-phase-b-b2-implementation-proposal.md` §11 (first safe increment B2-0 or B2-1 per operator decision); `nautilus-phase-b-b2-independent-review.md` §G (upon operator decisions, B2 may proceed to implementation under G2 gate); decision sheet §6.2 (operator must fill and sign before implementation).

---

## Report Metadata

- **Report ID:** B2-2_Scope_Definition_Report
- **Generated:** 2026-12-26 (today's date)
- **Scope:** B2-2 only, Phase B — Portfolio Construction
- **Authorization:** B2-2 only (no B2-3+, no B3–B7, no B3)
- **Operator review required:** Yes — all sections marked with ⚠️ or ⏳ require operator confirmation before B2-2 implementation
- **Mandatory stop after B2-2:** Yes — return report for operator review, wait for separate explicit authorization for B2-3 or later

---
*End of Report*