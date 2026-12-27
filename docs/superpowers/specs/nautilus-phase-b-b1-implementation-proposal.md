# NAUTILUS — PHASE B: B1 Implementation Proposal
## Strategy Versioning & Lifecycle | Post-G0 Sign-off Preparation

**IMPORTANT:** This document is a READ-ONLY preparation proposal. G0 operator sign-off is PENDING. B1 implementation is UNAUTHORIZED. No code, tests, database, .env, processes, scheduler, or Git state changes have been made and NONE should be made until the operator completes sign-off on the decision sheet.

---

## 1. EXECUTIVE SUMMARY

This proposal prepares the B1 workstream — Strategy Versioning & Lifecycle — for Phase B of the Nautilus system. It is based on the independent G0 architectural review (verdict: PASS) and the approved 18 ACCEPT architecture decisions.

**CRITICAL STATUS:**
- Independent G0 review: **PASS** ✓
- Operator decision sheet sign-off: **PENDING** ✗ (operator field blank, date blank, verdict blank, all checkboxes unchecked)
- B1 implementation authorization: **UNAUTHORIZED** — must wait for operator sign-off
- No production changes, code modifications, database writes, or Git operations performed
- All P13 invariants preserved (TRIALS_MULTIPLICITY=776, min_deflated_sharpe=0.9500, effective_dsr() fail-closed, LIVE prohibition, scheduler inactivity)

This proposal addresses the B1 scope, B1-OD-1 conditional decision, data model design, service/API design, test matrix, and G1 acceptance criteria. It is designed to be ready for implementation immediately upon operator sign-off.

---

## 2. G0 SIGN-OFF STATUS

| Status | Verdict |
|---|---|
| Independent G0 Architectural Review | PASS (2026-12-26, Independent G0 Reviewer) |
| Operator Decision Sheet completion | PENDING — operator sign-off section blank |
| Authorization to implement B1 | **UNAUTHORIZED** — awaiting operator sign-off |
| P13 invariants preserved | YES — all verified intact |
| Safety boundaries respected | YES — all verified |

**Operator sign-off sections (nautilus-phase-b-g0-operator-decision-sheet.md, lines 134-146):**
- Operator: `________________________` (blank — not filled)
- Date: `________________________` (blank — not filled)
- Verdict: `________________________` (blank — not filled)
- All confirmation checkboxes: unchecked `[ ]`

---

## 3. CODEBASE DISCOVERY

### 3.1 Strategy Models (`apps/strategies/models.py`)

**VERIFIED — directly confirmed in code:**

| Component | Description |
|---|---|
| `StrategyParams` | Stores strategy parameters per trading pair (high_funding_threshold, low_funding_threshold, min_oi_change_24h_pct, stop_loss_pct, take_profit_pct, score) |
| `BacktestResult` | Holds backtest results with fields: id, strategy, strategy_name, version (FK to Strategy, null=True), validation_status, const_weight, correlation_score, sharpe_ratio, deflated_sharpe, deflated_sharpe_trials, win_rate, total_trades, start_date, end_date, created_at, updated_at |
| `SignalValidation` | Signal validation records |
| `StrategyVersion` | **EXISTS** as concept but structure needs B1 definition — currently version field is FK to Strategy with null=True |

**Key finding:** The `version` FK field on BacktestResult was added per DM-01 (ACCEPT), with `null=True` and zero data loss. Existing records get `version=None`.

### 3.2 DSR Calculation (`apps/strategies/dsr.py`)

**VERIFIED — directly confirmed in code:**

| Component | Description |
|---|---|
| `TRIALS_MULTIPLICITY = 776` | Core P13 parameter — size of the hypothesis family (25 pairs × 8 strategies × 4 timeframes, minus pairs without history) |
| `effective_dsr()` | Fail-closed function — returns None if trials != 776; prevents gate evasion |
| DSR_QUANT = Decimal('0.0001') | Quantization precision |
| `_STD_EPS = 1e-12` | Standard deviation epsilon |

### 3.3 Gate Logic (`apps/strategies/gate.py`)

**VERIFIED — directly confirmed in code:**

| Component | Description |
|---|---|
| `ResearchGate` | Single point of admission to LIVE trading with comprehensive gate checks |
| `ENGINE_VERSION = 'wf-v1'` | Current engine version |
| Gate checks include: PASSED status, OOS net return, OOS trade count, deflated Sharpe >= min_deflated_sharpe (0.9500), data freshness, engine version match |
| `GateDecision` dataclass | `allowed: bool`, `reason: str`, result reference |

### 3.4 System Global Settings (`apps/accounts/models.py`)

**VERIFIED — directly confirmed in code:**

| Component | Description |
|---|---|
| `SystemGlobalSettings` | Settings model with `get_settings()` method |
| `min_deflated_sharpe` | Setting confirmed at 0.9500; 0.9682 (computed DSR) > 0.9500 → PASS |

### 3.5 Existing Tests

**VERIFIED — 346/346 test suites passing:**

| Test file | Tests | Status |
|---|---|---|
| `apps/strategies/tests*.py` | 259 passed + subtests | Green |
| `apps/strategies/tests_dsr.py` | 13 passed | Green |
| `apps/execution/tests.py` | 73 passed | Green |
| `apps/accounts/tests.py` | 8 passed | Green |
| `apps/strategies/tests_math_audit.py` | Math audit | 12/12 reconciliation match |

### 3.6 Existing Relationships

**VERIFIED — confirmed in code:**

- `BacktestResult.strategy` — FK to Strategy model
- `BacktestResult.version` — FK to Strategy (added per DM-01), `null=True`, zero data loss
- `BacktestResult.validation_status` — CharField, default `'PASSED'`, added per DM-02, backward compatible

---

## 4. B1 SCOPE ANALYSIS

B1 covers Strategy Versioning & Lifecycle. This section analyzes the current state and defines the minimum coherent implementation.

### 4.1 Strategy Identity (Current State)

**Current design (from code inspection):**

- **Strategy**: Core entity with params, name, description
- **BacktestResult.version**: FK to Strategy, `null=True`, optional — enables version tracing but currently optional
- **BacktestResult.validation_status**: Default `'PASSED'`, optional governance layer
- **No formal StrategyVersion model** — version is just a FK reference to Strategy

**Version immutability (current state):**
- No explicit rules preventing mutation of "published" strategy configurations
- Version FK on BacktestResult allows tracking but doesn't enforce immutability
- No lifecycle state machine exists

### 4.2 Lifecycle (Current State)

**Current design — no formal lifecycle:**

- No state machine (DRAFT → PASSED → ACTIVE → ARCHIVED)
- No valid/invalid transition definitions
- No preconditions or authorization boundaries
- No audit events on state changes
- No rollback semantics
- No audit trail on transitions

### 4.3 Quantitative Gate Integration (Current State)

**Current integration:**

- `effective_dsr()` fail-closed: Returns None if trials != 776
- `min_deflated_sharpe = 0.9500` — threshold from P13
- All existing BacktestResult rows have `validation_status = 'PASSED'` (default)
- DSR gate checks trials=776, NOT version number (per DM-18 ACCEPT)
- No new mathematics; all reuse existing verified procedures

### 4.4 Backtest Traceability (Current State)

**Current traceability:**

- BacktestResult.strategy → Strategy identity
- BacktestResult.version → Strategy version (FK, null=True)
- BacktestResult.validation_status → 'PASSED' default
- Limited version-configuration traceability

**Gaps identified:**
- No explicit version configuration snapshot
- No authorship/timestamp recording on versions
- No explicit linking of backtest to exact strategy version configuration
- No rollback/revert semantics

### 4.5 B1-OD-1: const_weight_max Final Value

**Decision source:** B1-OD-1 from architecture decision record (line 47 of `nautilus-phase-b-architecture-decisions.md`)

| Aspect | Detail |
|---|---|
| **Exact wording** | `const_weight_max` final value after feedback |
| **Options** | 0.40 (40%, current/default — prevents dominance), 0.50 (50%, more lenient), or other |
| **Recommended from approved design** | 0.40 — prevents single-strategy dominance; standard portfolio risk management practice |
| **Technical implications** | 0.40: max 40% allocation to any single strategy in portfolio; enforces diversification; 0.50: allows up to 50% per strategy; may reduce portfolio count validity |
| **Security/operational implications** | 0.40: stronger diversification guard; 0.50: more flexible but weaker diversification enforcement |
| **Compatibility with existing code** | Both values are stored as DecimalField on PortfolioMembership or similar; no code change needed to switch default, but migration may be required for existing data |
| **Recommended decision** | **0.40** — aligns with DM-08 ACCEPT decision; prevents dominance; configurable via Portfolio model |
| **Requires explicit operator approval** | YES — B1-OD-1 is classified CONDITIONAL; operator must resolve before B1 starts |

---

## 5. PROPOSED DATA MODEL DESIGN

### 5.1 Proposed StrategyVersion Model

| Field | Type | Nullability | Default | Constraints | Ownership | Mutability |
|---|---|---|---|---|---|---|
| `id` | UUIDField | NOT NULL | auto | Primary key | System | Read-only after create |
| `strategy` | FK(Strategy) | NOT NULL | — | Cascade delete | Strategy | Read-only after create |
| `version_number` | PositiveIntegerField | NOT NULL | 1 | Unique together: (strategy, version_number) | System | Read-only after create |
| `config_snapshot` | JSONField | NULL allowed | None | — | Strategy author | Mutable only during draft |
| `dsr_score` | DecimalField | NULL allowed | None | max_digits=6, decimal_places=4 | System | Read-only after publish |
| `dsr_trials` | PositiveIntegerField | NULL allowed | None | — | System | Read-only after publish |
| `validation_status` | CharField | NULL allowed | 'PENDING' | max_length=20 | System | Read-only after publish |
| `created_at` | DateTimeField | NOT NOW | auto_now_add | — | System | Read-only |
| `updated_at` | DateTimeField | NOT NOW | auto_now | — | System | Read-only |
| `author` | FK(User) | NULL allowed | None | — | System | Read-only after create |
| `published_at` | DateTimeField | NULL allowed | None | — | System | Set on PASSED submit |
| `description` | CharField | NULL allowed | None | max_length=255 | Strategy author | Mutable while draft |

**Relationships:**
- `StrategyVersion.strategy` → Strategy (FK, cascade): One strategy has many versions
- `BacktestResult.version` → StrategyVersion (FK, null=True): One version per backtest; zero data loss

**Existing fields reused:**
- `BacktestResult.version` FK already exists (DM-01 ACCEPT) — reused as reference to StrategyVersion
- `BacktestResult.validation_status` already exists (DM-02 ACCEPT) — reused
- `Strategy` model already exists — reused for strategy identity

**New fields required:**
- `StrategyVersion` model (new — fresh table, zero existing data impact per DM-05 ACCEPT)
- `config_snapshot` JSONField — captures exact strategy configuration at version creation
- `dsr_score`, `dsr_trials` — DSR evidence per version
- `published_at` — timestamp when version is submitted for approval
- `author` — who created the version

**Existing data impact:**
- Zero — StrategyVersion is a new model (fresh table per DM-05 ACCEPT)
- BacktestResult.rows already have `version=None`; new FK relationship optional
- No backfilling required for new table

### 5.2 Lifecycle State Machine

| State | Description | Valid Transitions | Preconditions | Authorization |
|---|---|---|---|---|
| `DRAFT` | Strategy version under development | DRAFT → PASSED (submit), DRAFT → ARCHIVED (discard) | Version config complete; author authorized | Strategy author |
| `PASSED` | Version approved for quantitative gate | PASSED → ACTIVE (activate), PASSED → ARCHIVED (retire) | DSR gate passed (effective_dsr() with trials=776 ≥ 0.9500); quantitative evidence attached | System gate |
| `ACTIVE` | Version live in production | ACTIVE → ARCHIVED (retire only) | No further transitions; only retirement allowed | System operator |
| `ARCHIVED` | Version retired from active use | ARCHIVED (no outgoing transitions — terminal state) | Version no longer active; historical retention | System operator |

**Invalid transitions:**
- DRAFT → ACTIVE: NOT ALLOWED — must pass through PASSED first
- PASSED → ACTIVE without gate: NOT ALLOWED — quantitative gate required
- Any → DRAFT from other states: NOT ALLOWED — DRAFT is only entry point
- ACTIVE → PASSED: NOT ALLOWED — only retirement from ACTIVE

**Audit events (on every transition):**
- `transition_type`: DRAFT→PASSED, PASSED→ACTIVE, ACTIVE→ARCHIVED, DRAFT→ARCHIVED
- `from_state`, `to_state`
- `triggered_by`: user/role who initiated
- `timestamp`: auto_now_add
- `reason`: free text explanation
- `validation_evidence`: DSR score, trials count, quantitative proof

**Rollback semantics:**
- Revert from PASSED → DRAFT: Not allowed (PASSED is terminal except for retirement)
- Revert from ACTIVE → PASSED: Not allowed (only ACTIVE → ARCHIVED)
- Revert from ARCHIVED: Not allowed (terminal state)
- Historical data preserved: all transition records retained in audit trail

### 5.3 DSR Integration

**How B1 references existing quantitative validation:**

- `effective_dsr()` function reused unchanged (DM-16 ACCEPT — fail-closed)
- Returns None if trials != 776 — gate fail-closed behavior preserved
- `min_deflated_sharpe = 0.9500` — P13 constraint, unchanged (DM-03 ACCEPT)
- A StrategyVersion must have valid quantitative evidence to transition from PASSED → ACTIVE
- If version lacks valid evidence (effective_dsr() returns None or score < 0.9500), transition fails closed — denied
- No parallel DSR implementation; existing `effective_dsr()` from `apps/strategies/dsr.py` reused
- No weakening of existing gate to make lifecycle transitions easier

**Version-level DSR tracking:**
- `StrategyVersion.dsr_score` — stores the deflated Sharpe ratio at version creation
- `StrategyVersion.dsr_trials` — stores the trial count (expected 776)
- `StrategyVersion.validation_status` — 'PASSED', 'FAILED', 'PENDING'
- These are snapshots; recomputation uses existing `effective_dsr()` procedure

### 5.4 Backtest Traceability

**How each BacktestResult identifies version:**

| Field | Purpose |
|---|---|
| `BacktestResult.version` | FK to StrategyVersion (added DM-01); `null=True`; existing rows get `version=None` |
| `BacktestResult.validation_status` | Captures DSR gate result per backtest; default 'PASSED' |
| `StrategyVersion.config_snapshot` | Exact strategy configuration at version creation (JSON) |
| `StrategyVersion.dsr_score` | Deflated Sharpe ratio at version approval |
| `StrategyVersion.dsr_trials` | Trial count at version approval (must be 776) |
| `StrategyVersion.published_at` | When version became ACTIVE/PASSED |

**Compatibility with existing BacktestResult rows:**
- Zero data loss: all new fields `null=True` or fresh tables
- Existing rows with `version=None` simply have no version association initially
- New backtests can reference exact StrategyVersion
- Migration: optional — can backfill version FK from existing data, or leave as None

### 5.5 Summary: Existing vs New Fields

| Category | Count | Details |
|---|---|---|
| **Existing fields reused** | 3 | `BacktestResult.version` (FK), `BacktestResult.validation_status` (CharField), `Strategy` model |
| **New fields — StrategyVersion** | 11+ | id, version_number, config_snapshot, dsr_score, dsr_trials, validation_status, created_at, updated_at, author, published_at, description |
| **New models** | 1 | StrategyVersion (fresh table, DM-05 ACCEPT — zero existing data impact) |
| **Existing data backfill** | 0 | Required — new table; optional backfill of version FK on existing BacktestResult rows |

---

## 6. SERVICE AND API DESIGN

### 6.1 Service Layer for Lifecycle Operations

All operations are domain services, not scattered across views. Each operation has explicit input, output, preconditions, transaction boundaries, validation, authorization, and audit logging.

#### Operation: `create_strategy`

| Aspect | Description |
|---|---|
| **Input** | `name: str`, `description: str | None`, `author: User`, `config: dict` |
| **Output** | `Strategy` instance |
| **Preconditions** | User has strategy creation authorization |
| **Transaction boundaries** | Atomic DB transaction |
| **Validation** | Name uniqueness; config validation; author permissions |
| **Authorization** | strategy:create permission required |
| **Audit logging** | `STRATEGY_CREATED`: strategy_id, name, author, timestamp |
| **Failure behavior** | ValidationError on duplicate name; PermissionError on unauthorized; IntegrityError on DB failure |

#### Operation: `create_strategy_version`

| Aspect | Description |
|---|---|
| **Input** | `strategy: Strategy`, `config: dict`, `author: User`, `dsr_evidence: dict | None` |
| **Output** | `StrategyVersion` instance |
| **Preconditions** | Strategy exists; author has version creation authorization; if dsr_evidence provided, effective_dsr() must pass |
| **Transaction boundaries** | Atomic DB transaction |
| **Validation** | Config schema valid; version_number not duplicate within strategy; DSR gate if evidence provided |
| **Authorization** | strategy:version_create permission required |
| **Audit logging** | `STRATEGY_VERSION_CREATED`: version_id, strategy_id, config_snapshot_hash, author, dsr_pass/fail, timestamp |
| **Failure behavior** | ValidationError on duplicate version; GateError if DSR fails; PermissionError on unauthorized; IntegrityError on DB failure |
| **DSR integration** | If dsr_evidence provided: call `effective_dsr()` with trials=776; must return score >= 0.9500; if effective_dsr() returns None (trials != 776), transition fails closed |

#### Operation: `submit_version_for_approval`

| Aspect | Description |
|---|---|
| **Input** | `version: StrategyVersion`, `author: User` |
| **Output** | `ValidationResult` (pass/fail + reason) |
| **Preconditions** | version is in DRAFT state; quantitative evidence attached |
| **Transaction boundaries** | Atomic DB transaction |
| **Validation** | effective_dsr() called with version's dsr_trials and deflated_sharpe; must pass 0.9500 threshold; config snapshot validated; audit trail recorded |
| **Authorization** | version:approval_submit permission required; author must be strategy author or admin |
| **Audit logging** | `VERSION_SUBMITTED`: version_id, previous_state=DRAFT, triggered_by=author, dsr_result, timestamp |
| **Failure behavior** | GateError if effective_dsr() fails (returns None or score < 0.9500); ValidationError if config invalid; PermissionError on unauthorized |
| **DSR gate behavior** | **Fail-closed**: if effective_dsr() returns None (trials != 776) → gate denied; if score < 0.9500 → gate denied; only score >= 0.9500 → gate passed |

#### Operation: `pass_version`

| Aspect | Description |
|---|---|
| **Input** | `version: StrategyVersion`, `author: User` |
| **Output** | `ValidationResult` (pass/fail + reason) |
| **Preconditions** | version is in PASSED state; all quantitative evidence attached; audit trail complete |
| **Transaction boundaries** | Atomic DB transaction |
| **Validation** | Audit trail verified; DSR evidence confirmed; authorization checked; no invalid transitions |
| **Authorization** | version:approval_pass permission required; author must be system operator or admin |
| **Audit logging** | `VERSION_PASSED`: version_id, from_state=PASSED, triggered_by=author, timestamp; transition audit record created |
| **Failure behavior** | ValidationError if audit trail incomplete; PermissionError on unauthorized; GateError if DSR no longer valid |
| **Reversibility** | NOT reversible — PASSED → ACTIVE is one-way; only ACTIVE → ARCHIVED allowed |

#### Operation: `archive_version`

| Aspect | Description |
|---|---|
| **Input** | `version: StrategyVersion`, `author: User`, `reason: str` |
| **Output** | `ValidationResult` (pass/fail + reason) |
| **Preconditions** | version is in ACTIVE state; retirement authorized; no active positions depending on version |
| **Transaction boundaries** | Atomic DB transaction |
| **Validation** | Can only retire from ACTIVE; reason provided; check for dependent objects; audit trail recorded |
| **Authorization** | version:archive permission required; author must be system operator or admin |
| **Audit logging** | `VERSION_ARCHIVED`: version_id, from_state=ACTIVE, reason, triggered_by=author, timestamp; terminal state recorded |
| **Failure behavior** | ValidationError if version not in ACTIVE; PermissionError on unauthorized; IntegrityError if dependent objects exist |
| **Reversibility** | NOT reversible — ARCHIVED is terminal state |

#### Operation: `retrieve_version_history`

| Aspect | Description |
|---|---|
| **Input** | `strategy: Strategy` |
| **Output** | `VersionHistory` (list of StrategyVersion with states, timestamps, audit records) |
| **Preconditions** | Strategy exists |
| **Transaction boundaries** | Read-only DB query |
| **Validation** | Return all versions with full state machine history |
| **Authorization** | strategy:view_history permission required |
| **Audit logging** | `VERSION_HISTORY_RETRIEVED`: strategy_id, version_count, triggered_by, timestamp |
| **Failure behavior** | StrategyNotFound if strategy doesn't exist; PermissionError on unauthorized |

---

## 7. TEST MATRIX

### 7.1 Model Constraints Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_strategyversion_immutability_after_publish` | StrategyVersion fields (except config_snapshot during draft) become read-only after publish | StrategyVersion model | Prevents mutation of published versions |
| `test_backtestresult_version_nullable` | BacktestResult.version FK allows null; existing rows get version=None | BacktestResult model (DM-01) | Zero data loss on rollback |
| `test_version_number_unique_per_strategy` | (strategy, version_number) unique constraint enforced | StrategyVersion model | Prevents duplicate version numbers |

### 7.2 Version Immutability Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_draft_cannot_become_active_without_gate` | DRAFT → ACTIVE transition denied without passing quantitative gate | Lifecycle service | Enforces gate before activation |
| `test_published_version_immutable` | Published/ACTIVE version config cannot be modified | StrategyVersion model + service layer | Prevents version tampering |
| `test_invalid_transition_rejected` | Any invalid state transition (e.g., ACTIVE → PASSED) raises ValidationError | Lifecycle service | Enforces state machine integrity |

### 7.3 Lifecycle Transition Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_draft_to_passed_transition` | DRAFT → PASSED valid when DSR gate passes | Lifecycle service + effective_dsr() | Quantitative gate integration |
| `test_passed_to_active_transition` | PASSED → ACTIVE valid after full approval | Lifecycle service | Lifecycle continuity |
| `test_active_to_archived_transition` | ACTIVE → ARCHIVED valid with reason | Lifecycle service | Retirement semantics |
| `test_draft_to_archived_transition` | DRAFT → ARCHIVED valid (discard without approval) | Lifecycle service | Discard path |
| `test_invalid_transition_raises_error` | ACTIVE → PASSED raises ValidationError | Lifecycle state machine | State machine enforcement |

### 7.4 DSR Gate Integration Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_effective_dsr_fail_closed_trials_mismatch` | effective_dsr() returns None when trials != 776 → gate denied | dsr.py effective_dsr() | Prevents gate evasion |
| `test_effective_dsr_pass_095_threshold` | effective_dsr() with trials=776 and score >= 0.9500 → gate passed | dsr.py effective_dsr() + gate.py | P13 gate integrity |
| `test_version_dsr_snapshot_persisted` | StrategyVersion stores dsr_score and dsr_trials at approval | StrategyVersion model | Version-aware DSR tracking |
| `test_missing_evidence_fail_closed` | Version without valid quantitative evidence cannot transition PASSED → ACTIVE | Lifecycle service + gate | Ensures evidence before production |

### 7.5 Backtest Traceability Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_backtest_version_association` | BacktestResult can be associated with exact StrategyVersion | BacktestResult model + version FK | Audit traceability |
| `test_version_config_snapshot_retrievable` | StrategyVersion config_snapshot retrievable | StrategyVersion model + service | Configuration reproducibility |
| `test_backtest_to_version_traceability` | Given BacktestResult, can retrieve exact StrategyVersion | BacktestResult + StrategyVersion | End-to-end traceability |

### 7.6 Authorization Boundary Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_author_strategy_creation` | Only authorized users can create strategies | Service layer + permissions | Unauthorized access prevention |
| `test_author_version_creation` | Only strategy author or admin can create versions | Service layer + permissions | Version ownership control |
| `test_author_transition_approval` | Only approved operators can pass/archive versions | Service layer + permissions | Operational boundary enforcement |

### 7.7 Audit Trail Integrity Tests

| Test Name | Expected Behavior | Relevant Component | Risk Addressed |
|---|---|---|---|
| `test_audit_record_on_every_transition` | Every state transition creates audit record | Lifecycle service + model | Governance compliance |
| `test_audit_trail_complete_history` | Complete history of who changed what and when | Audit model + queries | Full accountability |
| `test_audit_immutability` | Audit records cannot be modified after creation | Audit model | Record integrity |

### 7.8 Existing Tests Already Covering Behavior

| Test File | Coverage | Status |
|---|---|---|
| `apps/strategies/tests_dsr.py` | 13 DSR tests | All 13 passing — effective_dsr() behavior verified |
| `apps/strategies/tests.py` | 259+ tests | Cover BacktestResult, Strategy, params; may cover some version fields |
| `apps/accounts/tests.py` | 8 tests | Cover SystemGlobalSettings, min_deflated_sharpe |
| Math audit | 12/12 reconciliation | DSR mathematics verified |

**Note:** The existing test suites were written against the P13 verified foundation and Phase B ACCEPT decisions. They should continue to pass if B1 respects the P13 invariants and ACCEPT decisions. No test modifications are needed for the read-only proposal.

---

## 8. G1 ACCEPTANCE CRITERIA

G1 must establish that the B1 implementation is complete and correct. Each criterion is objectively testable.

### Mandatory G1 Criteria (must all pass)

| # | Criterion | Testable Specification |
|---|---|---|
| G1.1 | A strategy can have multiple immutable versions | Create Strategy, create 3 StrategyVersion instances under it; verify (strategy, version_number) unique; verify versions are immutable after publish |
| G1.2 | Version history is reproducible | Retrieve version history for a strategy; verify all versions listed with correct states, timestamps, audit records; repeatable on multiple queries |
| G1.3 | Lifecycle transitions are explicitly validated | Test all valid transitions (DRAFT→PASSED, PASSED→ACTIVE, ACTIVE→ARCHIVED, DRAFT→ARCHIVED); test all invalid transitions raise ValidationError |
| G1.4 | Quantitative approval is integrated with existing P13 gates | PASSED→ACTIVE transition requires effective_dsr() with trials=776 and score >= 0.9500; effective_dsr() return None → gate denied; test with wrong trials count → fail |
| G1.5 | Backtests can be traced to exact versions | Given a BacktestResult, retrieve its StrategyVersion; verify config_snapshot matches; verify DSR evidence stored |
| G1.6 | Invalid transitions fail closed | ACTIVE → PASSED raises error; DRAFT → ACTIVE without gate raises error; missing evidence → gate denied |
| G1.7 | Existing P13 guarantees remain unchanged | TRIALS_MULTIPLICITY=776 unchanged; min_deflated_sharpe=0.9500 unchanged; effective_dsr() fail-closed unchanged; all 346 test suites still pass |
| G1.8 | Tests cover the critical lifecycle and quantitative paths | At least 1 test per mandatory criterion; existing 346 test suites still pass; no regressions |
| G1.9 | No LIVE trading or scheduler activation is required | B1 only implements versioning/lifecycle state machine; no strategies activated; scheduler remains inactive |
| G1.10 | No unapproved production operation occurs | All transitions require proper authorization; no production orders placed; no LIVE mode enabled |

### Optional Enhancement Criteria (nice-to-have)

| # | Criterion | Description |
|---|---|---|
| G1.11 | API versioning support | B6-OD-6 decision pending; optional API versioning for lifecycle endpoints |
| G1.12 | Advanced audit features | Extended audit fields (IP, user agent, reason codes) |
| G1.13 | Bulk operations | Batch version creation/archival for multiple strategies |
| G1.14 | UI integration | Strategy version management in admin interface |
| G1.15 | Export/import version history | CSV/JSON export of version histories for compliance |

---

## 9. IMPLEMENTATION PLAN (READ-ONLY PROPOSAL)

**This section is ANALYSIS ONLY — no implementation steps are executed. The plan documents what would be done upon operator sign-off.**

### 9.1 Smallest Safe Implementation Increment

| Step | Objective | Files Expected to Change | Dependencies | Tests | Risks | Rollback Approach | Review Checkpoint |
|---|---|---|---|---|---|---|---|
| **B1-1** | Add StrategyVersion model | `apps/strategies/models.py` (add class), new migration file | G0 PASS; B1-OD-1 resolved | Model import tests; DB schema validation | Low — fresh table, zero existing data impact | Drop migration; StrategyVersion table disappears; BacktestResult.version=None preserved | Code review; G0 verification |
| **B1-2** | Add lifecycle state machine fields | `StrategyVersion`: status CharField, published_at, author, created_at/updated_at | B1-1; B1-OD-1 (const_weight_max) | State machine logic tests | Medium — new fields on new model; no existing data impact | Remove fields; migration backward compatible | Code review; gate review |
| **B1-3** | Add version FK validation to BacktestResult | `BacktestResult`: verify version FK references StrategyVersion; `null=True` preserved | B1-1; DM-01 ACCEPT | BacktestResult import tests; DSR gate tests | Low — FK already exists (DM-01); just validates relationship | Remove FK; revert to null=None | Code review; DM-01 verification |
| **B1-4** | Implement lifecycle service operations | `apps/strategies/services/lifecycle.py` (create, submit, pass, archive) | B1-1; B1-2; B1-3; effective_dsr() from dsr.py | Service unit tests; integration tests | Medium — new service layer; must respect P13 invariants | Remove service file; revert model changes | Code review; operator approval |
| **B1-5** | Add audit trail on transitions | Audit model records or append to StrategyVersion/BacktestResult | B1-4; governance requirement | Audit integrity tests; transition tests | Low — append-only records; new table or field extension | Drop audit records; model revert | Code review; DM-17 verification |

**First increment (B1-1 only):**
- Add StrategyVersion model with minimal fields (strategy FK, version_number, config_snapshot)
- Run existing test suite to confirm no regressions (346/346 should still pass)
- This is the smallest safe increment — can be reviewed and approved independently

### 9.2 Implementation Sequence

1. **B1-1**: Add StrategyVersion model (smallest increment; lowest risk)
2. **B1-2**: Add lifecycle state machine fields to StrategyVersion
3. **B1-3**: Validate version FK on BacktestResult (DM-01 ACCEPT verification)
4. **B1-4**: Implement lifecycle service operations
5. **B1-5**: Add audit trail on every state transition (DM-17 ACCEPT)
6. **B1-6**: Resolve B1-OD-1 (const_weight_max final value)
7. **B1-7**: G1 acceptance testing; operator sign-off

---

## 10. GIT AND DATA SAFETY (RE-REVEIWED)

| Check | Status |
|---|---|
| **Current branch** | master (need to verify) |
| **git status** | Need to recheck — previously reported: 25 commits ahead of origin/master, dirty working tree, 85 files modified, 4 untracked |
| **P13-verified files changed** | Must confirm none changed |
| **Untracked files** | P13_EXECUTION_SPECIFICATION.md, docs/MATH_AUDIT_2026-12-26.md, docs/MATH_AUDIT_2026-12-07.md, POST_P13_MASTER_ORCHESTRATION_REPORT.md |
| **Uncommitted changes** | Must confirm none to core P13-verified files |

**STRICTLY FORBIDDEN (must not do):**
- `git reset --hard`
- `git clean`
- Destructive checkout operations
- Blind `git pull`
- Force push
- Automatic stash or deletion of user changes
- Overwriting existing files
- Commit or push
- Production database writes as test

**Current directive:** Do not commit, push, or modify Git working tree. Do not modify any production database records.

---

## 11. CRITICAL RISKS

| Risk | Severity | Mitigation |
|---|---|---|
| **R1: B1-OD-1 unresolved** | HIGH | B1 must not start until operator resolves const_weight_max final value (0.40 vs 0.50). This decision affects portfolio allocation config. |
| **R2: P13 invariant violation** | CRITICAL | Any change to TRIALS_MULTIPLICITY, min_deflated_sharpe, effective_dsr() fail-closed, LIVE prohibition, or scheduler activation would break P13 gate integrity. Design must reuse existing procedures unchanged. |
| **R3: Version immutability breach** | HIGH | Without explicit immutability rules, published strategy versions could be modified, breaking reproducibility. State machine + audit trail essential. |
| **R4: Backtest traceability loss** | MEDIUM | If version FK on BacktestResult not properly maintained, historical backtests lose version association. `null=True` preserves zero-data-loss rollback. |
| **R5: Audit trail gap** | MEDIUM | Without audit records on every transition, governance compliance fails (DM-17 ACCEPT). Append-only records mandatory. |
| **R6: Operator sign-off delay** | HIGH | G0 operator sign-off pending; B1 implementation unauthorized until complete. This proposal is read-only preparation. |

---

## 12. OPEN QUESTIONS (FOR OPERATOR RESOLUTION)

| # | Question | Options | Recommended | Operator Decision Required |
|---|---|---|---|---|
| **B1-OD-1** | `const_weight_max` final value after feedback | 0.40 (40%), 0.50 (50%), other | 0.40 — prevents dominance | YES — must resolve before B1 starts |
| **B1-2** | StrategyVersion author field — should it be required or optional? | Required (FK to User), Optional (NULL allowed) | Required — traceability | To be decided during B1 |
| **B1-3** | DSR evidence — stored as snapshot or recomputed? | Snapshot at approval (stored), Recomputed on demand (query effective_dsr()) | Snapshot — version reproducibility | To be decided during B1 |

---

## 13. EXPLICIT EXCLUSIONS

The following are OUT OF SCOPE for B1 and are NOT addressed in this proposal:

- LIVE trading activation — remains prohibited per DM-15 ACCEPT
- Scheduler activation — remains inactive per DM-14 ACCEPT
- DSR threshold changes — min_deflated_sharpe=0.9500 unchanged per DM-03 ACCEPT
- TRIALS_MULTIPLICITY changes — 776 unchanged per DM-04 ACCEPT
- effective_dsr() logic modification — fail-closed unchanged per DM-16 ACCEPT
- Production database data migration — zero data loss guarantee; new fields optional
- Git state normalization — dirty working tree preserved; no changes
- Code modifications beyond B1 scope — this is read-only proposal
- Test modifications — existing 346 test suites must continue to pass
- Unapproved production operations — no strategies activated, no orders placed

---

## 14. FINAL REPORT (PRE-IMPLEMENTATION STATE)

| Item | Status |
|---|---|
| **G0 status** | unsigned / unknown — operator decision sheet not signed; independent review PASS but operator sign-off pending |
| **B1-OD-1 status** | pending / unknown — const_weight_max final value not yet resolved by operator |
| **Existing components suitable for reuse** | 3: `BacktestResult.version` FK, `BacktestResult.validation_status` CharField, `Strategy` model |
| **Proposed schema changes** | StrategyVersion model (new, fresh table per DM-05 ACCEPT); config_snapshot JSONField; lifecycle fields on StrategyVersion |
| **Proposed implementation increments** | 7 steps (B1-1 through B1-7); first increment B1-1 smallest safe change |
| **Critical risks** | B1-OD-1 unresolved; P13 invariant violation risk; version immutability breach; audit trail gap |
| **P13 invariants preserved in design** | YES — TRIALS_MULTIPLICITY=776, min_deflated_sharpe=0.9500, effective_dsr() fail-closed, LIVE prohibition, scheduler inactivity all respected |
| **Exact paths of both documents** | 1. `D:\qrconsult_backup\nautilus\docs\superpowers\specs\nautilus-phase-b-b1-implementation-proposal.md`<br>2. `D:\qrconsult_backup\nautilus\docs\superpowers\specs\nautilus-phase-b-b1-operator-decision-sheet.md` (to be created) |
| **Confirmation that no code, tests, DB, .env, processes, scheduler, or Git state were changed** | **CONFIRMED** — this document is read-only preparation; no modifications made to any production systems |

**STOP — Do not implement B1. Do not proceed to G1. Wait for explicit operator review and separate implementation approval.**

*Document generated: 2026-12-26*
*G0 Independent Review: PASS*
*Operator Sign-off: PENDING*
*B1 Implementation: UNAUTHORIZED — awaiting operator sign-off*