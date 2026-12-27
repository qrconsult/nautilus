# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 5. Phase B Implementation Roadmap

### 5.1 Workstream Overview

| Workstream | Focus | Key Deliverables | Owner | Status |
|---|---|---|---|---|
| **B1** | Strategy Versioning & Lifecycle | Version fields on BacktestResult; status machine; audit trail | Strategy Team | ⚠️ Conditional (OD-1, OD-2) |
| **B2** | Portfolio Construction Engine | Portfolio model; membership; allocation methods | Risk Team | ⚠️ Conditional (OD-3 through OD-6) |
| **B3** | DSR & Gate Enhancement | Portfolio-level DSR; evaluate_portfolio_dsr() method | DSR Team | ✅ Built on L1 verified gate |
| **B4** | Walk-Forward Lifecycle | Validation windows; stale evidence; re-triggers | Execution Team | ⚠️ Conditional (OD-5) |
| **B5** | Governance & Audit | Complete audit trail; approval governance | Compliance Team | ⚠️ Conditional (OD-7) |
| **B6** | API & Service Layer | Optional API endpoints; service layer over Django admin | Platform Team | ⚠️ Conditional (OD-6) |
| **B7** | QA Sign-Off & Release | Test coverage thresholds; release criteria | QA Team | ⚠️ Conditional (OD-7) |

### 5.2 Workstream B1: Strategy Versioning & Lifecycle

#### B1.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B1.1 | Add `version` FK to BacktestResult | `version = ForeignKey(StrategyVersion, null=True)` on BacktestResult model | 0.5 day | DM-01 accepted |
| B1.2 | Add `validation_status` to BacktestResult | `validation_status = CharField(max_length=20, default='PASSED')` | 0.5 day | DM-02 accepted |
| B1.3 | Create StrategyVersion fields within BacktestResult context | Add `dsr_at_version`, `trials_at_version`, `validated_at`, `approved_by`, `approval_timestamp`, `approval_rationale`, `is_current` | 1 day | DM-01, DM-02 |
| B1.4 | Implement status transition logic | DRAFT → VALIDATED → APPROVED → ACTIVE → ARCHIVED with guards | 2 days | B1.1-B1.3 |
| B1.5 | Implement audit trail on every transition | Append-only record: `from_state`, `to_state`, `promoted_by`, `timestamp`, `rationale` | 1 day | B1.4 governance requirement |
| B1.6 | Block invalid transitions | DRAFT→APPROVED without validation; ACTIVE→DRAFT after approval; any→ARCHIVED with active approved_for_live | 1 day | B1.5 |

#### B1.2 Implementation Details

**BacktestResult model additions (all `null=True` or with defaults, zero data loss):**

```python
version = models.ForeignKey(
    StrategyVersion,  # will be defined in B1.3 or as separate model
    on_delete=models.SET_NULL,
    null=True, blank=True,
    help_text="Strategy version this backtest result binds to",
)

validation_status = models.CharField(
    max_length=20,
    default='PASSED',
    help_text="Validation status of this backtest result",
)
```

**StrategyVersion fields (added to BacktestResult context, not separate model initially per DM-07 decision):**

- `dsr_at_version` = DecimalField(max_digits=20, decimal_places=4) — DSR recorded at validation time
- `trials_at_version` = IntegerField — TRIALS_MULTIPLICITY at validation (must be 776)
- `validated_at` = DateTimeField(auto_now_add) — when validation completed
- `approved_by` = ForeignKey(User, null=True) — who approved
- `approval_timestamp` = DateTimeField(null=True) — when approved
- `approval_rationale` = TextField(blank=True) — reason for approval
- `is_current` = BooleanField(default=False) — mark current active version

**Status Transition Matrix (enforced in code, not DB):**

| From → To | Condition | Initiator |
|---|---|---|
| DRAFT → VALIDATED | effective_dsr() returns 0.9682, trials=776, walk-forward complete | Strategy owner |
| VALIDATED → APPROVED | Explicit approval by authorized agent | Authorized approver |
| APPROVED → ACTIVE | Walk-forward passed, risk check, no active orders | Strategy owner + risk |
| ACTIVE → ARCHIVED | Archive rationale, evidence preservation confirmation | Strategy owner |
| Any → DRAFT | Blocked (would delete approval record) | N/A |
| APPROVED → DRAFT | Blocked (requires revocation path) | N/A |

**Invalid transitions blocked in code:**

```python
def clean(self):
    # DRAFT → APPROVED without validation
    if self.status == 'approved' and self.validation_status != 'validated':
        raise ValidationError("Must pass validation before approval")
    
    # ACTIVE → DRAFT after approval
    if self.status == 'active' and self.approved_for_live:
        raise ValidationError("Must deactivate before archiving")
    
    # Any with active approved_for_live → ARCHIVED
    if self.status == 'archived' and self.approved_for_live:
        raise ValidationError("Cannot archive approved-for-live strategy without deactivation")
```

#### B1.3 Success Criteria

- [ ] BacktestResult has `version` FK (nullable, default None) — existing records get version=None
- [ ] BacktestResult has `validation_status` default 'PASSED' — backward compatible
- [ ] All 5 status transitions implementable via clean() or save() method
- [ ] Invalid transitions raise ValidationError
- [ ] Audit trail record created on each transition
- [ ] All existing 1839 BacktestResult records maintain integrity (no data loss)

### 5.3 Workstream B2: Portfolio Construction Engine

#### B2.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B2.1 | Create Portfolio model | New model with all fields from target architecture (name, status, const_weight_max/min, min/max strategies, correlation_threshold, dsr_gate_threshold, created_by, timestamps) | 1 day | DM-05 accepted |
| B2.2 | Create PortfolioMembership model | Links Portfolio ↔ StrategyVersion via version FK; allocation_weight; validation_status; validation_evidence JSON; timestamps | 1 day | DM-06 accepted |
| B2.3 | Implement equal-weight allocation method | `w_i = 1/N` for N selected strategies | 0.5 day | B2.1-B2.2 |
| B2.4 | Implement volatility-weighting allocation | `w_i ∝ 1/vol_i` normalized to sum=100% | 0.5 day | B2.1-B2.2 |
| B2.5 | Implement risk-parity allocation | `w_i ∝ 1/Risk_i` — equal risk contribution | 1 day | B2.1-B2.2 |
| B2.6 | Implement minimum-variance allocation | Minimize `wᵀΣw` — lowest portfolio volatility | 2 days | B2.1-B2.2 (requires numpy/scipy) |
| B2.7 | Implement maximum-diversification allocation | `DI = σ_p / σ_i` — maximize diversification index | 1 day | B2.1-B2.2 |
| B2.8 | Add constraint validation | const_weight_max/bound, const_weight_min/bound, correlation_threshold/bound, HHI check, weight sum check | 1 day | B2.1-B2.2 |

#### B2.2 Portfolio Model Fields (from target architecture)

| Field | Type | Default | Description |
|---|---|---|---|
| `name` | CharField(max_length=128) | — | Portfolio name |
| `description` | TextField(blank=True) | — | Optional description |
| `status` | CharField(max_length=20) | 'draft' | DRAFT/ACTIVE/ARCHIVED |
| `const_weight_max` | DecimalField(max_digits=10, decimal_places=4) | 0.40 | Max weight per strategy (40%) |
| `const_weight_min` | DecimalField(max_digits=10, decimal_places=4) | 0.05 | Min weight per strategy (5%) |
| `min_strategies` | IntegerField | 2 | Minimum strategies for valid portfolio |
| `max_strategies` | IntegerField | 6 | Maximum strategies allowed |
| `correlation_threshold` | DecimalField(max_digits=10, decimal_places=4) | 0.70 | Max pairwise correlation |
| `dsr_gate_threshold` | DecimalField(max_digits=10, decimal_places=4) | 0.9500 | Overrides 0.9500 if needed |
| `created_by` | ForeignKey(User) | — | Portfolio creator |
| `created_at` | DateTimeField(auto_now_add=True) | — | |
| `updated_at` | DateTimeField(auto_now=True) | — | |

#### B2.3 PortfolioMembership Fields

| Field | Type | Default | Description |
|---|---|---|---|
| `allocation_weight` | DecimalField(max_digits=10, decimal_places=4) | — | Portfolio weight (sum ≤ 100%) |
| `validation_status` | CharField(max_length=20, default='PENDING') | 'PENDING' | PASSED/FAILED/PENDING |
| `validation_evidence` | JSONField(blank=True, null=True) | — | DSR, correlation, risk metrics |
| `validated_at` | DateTimeField(null=True) | — | When validated |
| `validated_by` | ForeignKey(User, null=True) | — | Who validated |

#### B2.4 Success Criteria

- [ ] Portfolio model created with all fields; `created_by` FK to User
- [ ] PortfolioMembership model created with unique_together(portfolio, strategy_version)
- [ ] 5 allocation methods implemented: equal, volatility, risk-parity, min-var, max-div
- [ ] Constraint validation: weight bounds, correlation, HHI, weight sum
- [ ] Portfolio creation API service (Django admin + optional internal service)
- [ ] Zero existing data impact — fresh tables only

### 5.4 Workstream B3: DSR & Gate Enhancement

#### B3.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B3.1 | Implement `evaluate_portfolio_dsr()` method | On ResearchGate; weighted average DSR across constituent strategies | 1 day | L1 gate verified |
| B3.2 | Implement portfolio-level DSR gate logic | 3-level check: individual DSR, weighted avg, concentration | 1 day | B3.1 |
| B3.3 | Ensure fail-closed propagation | If any constituent has effective_dsr()=None → entire portfolio fails | 0.5 day | DM-16 accepted |
| B3.4 | Add Bonferroni-style optional adjustment | `adjusted_dsr = dsr - (0.05 / N_strategies)` — conservative | 0.5 day | OD-3 resolution |
| B3.5 | Test portfolio DSR against existing 1/1839 rate | Verify consistency with P13 empirical rate | 1 day | B3.1-B3.4 |

#### B3.2 Portfolio DSR Gate Logic

**Level 1 — Individual DSR Gate (non-negotiable, built on verified P13 math):**

```
FOR each strategy in portfolio:
    dsr = effective_dsr(backtest_result)
    IF dsr is None:  # trials != 776
        RETURN FAIL — entire portfolio fails
    IF dsr < min_deflated_sharpe (0.9500):
        RETURN FAIL
RETURN PASS — all strategies pass individual DSR gate
```

**Level 2 — Composition Constraints (configurable):**

```
Weight bound check: all allocation_weight_i ∈ [const_weight_min, const_weight_max]
Correlation check: all pairwise_correlation_ij ≤ correlation_threshold
HHI check: Σ(allocation_weight_i^2) ≤ 0.25
Weight sum check: |Σ(allocation_weight_i) - 1.0| ≤ 0.01
```

**Level 3 — Statistical Validation (configurable):**

```
Portfolio Sharpe > 0 (positive expectation)
Portfolio annual vol < configured limit
Max drawdown < configured limit (e.g., 20%)
Sortino ratio > 1.0
Diversification: σ_portfolio < Σ(weight_i * σ_i)
```

**Portfolio Pass Criteria (all 3 levels must pass):**

```
IF Level 1 FAIL → entire portfolio fails (non-negotiable)
ELSE IF Level 2 FAIL → portfolio fails (configurable thresholds)
ELSE IF Level 3 FAIL → portfolio fails (configurable thresholds)
ELSE → portfolio passes all gates
```

#### B3.3 Success Criteria

- [ ] `evaluate_portfolio_dsr()` method implemented on ResearchGate
- [ ] Portfolio DSR gate: Level 1 (individual), Level 2 (composition), Level 3 (statistical)
- [ ] Fail-closed: if any constituent has effective_dsr()=None → portfolio fails
- [ ] Weighted average DSR > 0.9500 threshold
- [ ] Test suite: portfolio creation + DSR validation passes
- [ ] Consistent with 1/1839 approved_for_live empirical rate

### 5.5 Workstream B4: Walk-Forward Lifecycle

#### B4.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B4.1 | Implement walk-forward validation cycle | Configurable window duration; rolling or overlapping windows | 2 days | B1 lifecycle |
| B4.2 | Implement staleness detection | 90-day threshold; daily check; re-validation required after stale | 1 day | B1 lifecycle |
| B4.3 | Implement pilot window pattern | First ACTIVE allocation is "pilot" — can be reversed | 1 day | B1 lifecycle, B2 portfolio |
| B4.4 | Trigger on backtest creation | Re-evaluate walk-forward status when new BacktestResult created | 1 day | B1.1 (version FK) |
| B4.5 | Trigger on portfolio rebalancing | Re-validate all constituent strategies | 1 day | B2 portfolio membership |

#### B4.2 Walk-Forward Cycle Specification

```
┌─────────────────────────────────────────────────────────────┐
│  Strategy Creation (DRAFT)                                    │
│                                                                 │
│   ▼                                                           │
│┌─────────────────────┐  Walk-Forward Window 1 (6-12 months) │
││  Walk-Forward Validation          │  OOS validation period       │
││  │  If pass → VALIDATED           │────────────────────────────│
││  │  If fail → Reject → DRAFT      │  New version with corrected  │
││  └─────────────────────┘  parameters                        │
│                                                                 │
│   ▼                                                           │
│┌─────────────────────┐  Explicit Approval                 │
││  VALIDATED → APPROVED   │  by authorized agent         │
││  └─────────────────────┘                              │
│                                                                 │
│   ▼                                                           │
│┌─────────────────────┐  ACTIVE (eligible for portfolio)   │
││  APPROVED → ACTIVE      │  Walk-forward passed       │
││  └─────────────────────│  No active orders          │
│                          MANUAL/PAPER mode only            │
│                                                                 │
│   ▼                                                           │
│┌─────────────────────┐  Archive                             │
││  ACTIVE → ARCHIVED      │  Archive rationale         │
││  └─────────────────────│  Evidence preservation     │
│                          confirmation                  │
└─────────────────────────────────────────────────────────────┘
```

#### B4.3 Success Criteria

- [ ] Walk-forward validation cycle operational (configurable window duration)
- [ ] Stale evidence detection: 90-day threshold with daily check
- [ ] Pilot window: first ACTIVE allocation reversible
- [ ] Trigger on new BacktestResult creation
- [ ] Trigger on portfolio rebalancing
- [ ] Zero scheduler activation — remains inactive per DM-14

### 5.6 Workstream B5: Governance & Audit

#### B5.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B5.1 | Implement append-only audit trail on every state transition | Records: from_state, to_state, promoted_by, timestamp, rationale | 2 days | B1.5 audit trail |
| B5.2 | Implement approval governance rules | No backdating; no post-approval strategy changes; no portfolio without approval; no LIVE without full validation | 1 day | B1.5 transitions |
| B5.3 | Implement version consistency checks | validated_at after version creation; dsr_at_version recorded; DSR drift detection | 1 day | B1.2 (validation_status), B3.1 |
| B5.4 | Implement stale evidence detection | 90-day threshold; warning if stale; re-validation required | 1 day | B4.2 staleness |
| B5.5 | Complete audit trail for all strategy/portfolio events | Creation, version promotion, approval, portfolio construction, validation, archival | 2 days | B1.5, B2.8, B4.3 |

#### B5.2 Audit Trail Record Schema

| Event | Required Fields | Immutable |
|---|---|---|
| Strategy created | strategy_id, created_by, created_at, version 1.0 | ✅ Yes |
| Version promoted | from_state, to_state, promoted_by, timestamp, rationale | ✅ Yes |
| DSR gate pass | effective_dsr() result, trials count, dsr_multiplicity | ✅ Yes |
| Approval granted | approved_by, approval_timestamp, approval_rationale | ✅ Yes |
| Portfolio constructed | portfolio_id, strategy_versions, allocation_weights, validation_status | ✅ Yes |
| Portfolio deconstructed | portfolio_id, reasons, evidence_preserved | ✅ Yes |
| Strategy archived | archived_by, timestamp, evidence_retention_confirmation | ✅ Yes |

#### B5.3 Success Criteria

- [ ] Audit trail record created on every state transition (5 workstream B1 transitions)
- [ ] All 7 audit event types have complete required fields
- [ ] No backdating approvals (system timestamp required)
- [ ] No post-approval strategy changes without new version
- [ ] No portfolio without APPROVED strategies
- [ ] No LIVE activation without full Phase B validation
- [ ] Audit trail tamper-evident (append-only, hash chain optional)

### 5.7 Workstream B6: API & Service Layer

#### B6.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B6.1 | Design API contract (if required) | Endpoints for strategy management, portfolio creation, DSR validation, audit trail retrieval | 1 day | OD-6 resolution |
| B6.2 | Implement service layer over Django admin | Business logic separated from admin; reusable by API later | 2 days | B1-B5 complete |
| B6.3 | Create API endpoints (if required) | /api/strategies/, /api/portfolios/, /api/audit/trail/ with token auth | 2 days | B6.2 |
| B6.4 | Add API versioning strategy | v1/ versioned vs unversioned with deprecation | 1 day | OD-6 resolution |
| B6.5 | Test API endpoints | POSTman/ pytest integration tests for all endpoints | 2 days | B6.3 |

#### B6.2 Service Layer Design Principle

**Preferred Approach for Phase B:** Service layer over Django admin. API only if third-party integration explicitly required.

**Service Layer Responsibilities:**

| Layer | Responsibility |
|---|---|
| **Django Admin** | Management UI; CRUD operations; human-driven workflow |
| **Service Layer** | Business logic; validation; gate evaluation; audit trail orchestration |
| **API Layer** (optional) | External integration; third-party consumption; versioned contracts |

**Service Layer Methods (example):**

```python
# Strategy services
strategy_service.create_version(strategy, user)
strategy_service.promote_to_validated(version, user, rationale)
strategy_service.approve_version(version, user, rationale)
strategy_service.activate_version(version, user, risk_check_result)
strategy_service.archive_version(version, user)

# Portfolio services
portfolio_service.create_portfolio(name, description, created_by, config)
portfolio_service.add_strategy_to_portfolio(portfolio, strategy_version, allocation_weight)
portfolio_service.validate_portfolio(portfolio)
portfolio_service.rebalance_portfolio(portfolio)
portfolio_service.archive_portfolio(portfolio)
```

#### B6.3 Success Criteria

- [ ] Service layer implemented and tested (unit tests)
- [ ] Django admin fully operational for all new models
- [ ] API endpoints designed (contract only if OD-6 says "API required")
- [ ] API versioning strategy documented
- [ ] All service methods have pytest coverage

### 5.8 Workstream B7: QA Sign-Off & Release

#### B7.1 Tasks

| # | Task | Description | Effort | Dependencies |
|---|---|---|---|---|
| B7.1 | Run full test suite | All existing tests + new B1-B6 tests | 1 day | B1-B6 complete |
| B7.2 | Verify 346/346 test suites still pass | No regressions from Phase B changes | 1 day | B7.1 |
| B7.3 | QA sign-off criteria | Determine threshold: 80% coverage vs 90% vs 100% pass (OD-7) | 0.5 day | B7.2 |
| B7.4 | Prepare release notes | Document all Phase B changes; migration path if needed | 0.5 day | B7.3 |
| B7.5 | Operator approval gate | Final sign-off before Phase B production deployment | — | B7.3 |

#### B7.2 QA Sign-Off Criteria (Open Decision B7-OD-7)

| Option | Threshold | Recommended |
|---|---|---|
| **80% coverage, any pass** | 80% test coverage; no critical regressions | ⚠️ Faster but less rigorous |
| **90% coverage, any pass** | 90% test coverage; no critical/regressions | ✅ **Recommended** — balance rigor and pace |
| **100% coverage, any pass** | 100% test coverage; zero regressions | ⚠️ Slowest; may block reasonable changes |

**Recommended:** 90% coverage, no critical regressions. All new code must have test coverage; existing test suites must not regress.

#### B7.3 Success Criteria

- [ ] Full test suite: 346/346 suites pass (verified no regressions)
- [ ] Test coverage ≥ 90% for all new code (B1-B6)
- [ ] No critical or blocking regressions in existing suites
- [ ] Release notes documented for all Phase B changes
- [ ] Operator approval obtained (final gate)

### 5.9 Milestone Gates (G0-G6)

```
G0 — Architecture Approval: Operator approves all 18 ACCEPT decisions + resolves CONDITIONALs
G1 — B1 Complete: Strategy versioning & lifecycle operational (version FK, validation_status, transitions, audit trail)
G2 — B2 Complete: Portfolio construction engine operational (5 allocation methods, constraint validation)
G3 — B3 Complete: DSR & gate enhancement (evaluate_portfolio_dsr(), 3-level gate, fail-closed propagation)
G4 — B4 Complete: Walk-forward lifecycle operational (validation cycles, staleness, pilot windows)
G5 — B5 Complete: Governance & audit (append-only audit trail, approval governance, version consistency)
G6 — B7 Complete: QA sign-off (346/346 suites pass, ≥90% coverage, operator approval)
```

### 5.10 Roadmap Summary

| Phase | Status | Key Deliverable | Completion Criterion |
|---|---|---|---|
| **Phase B Discovery** | ✅ Complete | All factual verified; gaps documented | 7 mandatory docs in `docs/superpowers/specs/` |
| **Phase B Architecture** | ✅ Complete | Target architecture + decision record | 18 ACCEPT + 7 CONDITIONAL decisions documented |
| **Phase B Data Model** | ✅ Complete | Group A/B/C model definitions | DM-01 through DM-18 documented |
| **Phase B Implementation** | 🔄 In Progress | Workstreams B1-B7 | G0-G6 gates progressing |
| **Phase B QA** | ⏳ Pending | Test suite + sign-off | 346/346 pass, ≥90% coverage, operator approval |

**Roadmap readiness:** Phase B is READY FOR G0 (Architecture Approval). Operator sign-off on 18 ACCEPT decisions and 7 CONDITIONAL open decisions required to begin workstream implementation.

**Critical safety boundaries (immutable throughout Phase B):**
- `TRIALS_MULTIPLICITY = 776` — must NOT change
- `min_deflated_sharpe = 0.9500` — must NOT change
- `effective_dsr()` fail-closed — must NOT modify
- LIVE mode — MUST remain prohibited per plan.md
- Scheduler — MUST remain inactive per DM-14
- Zero data loss on rollback — all new fields `null=True` or fresh tables

**All 18 ACCEPT decisions form the immutable foundation. No ACCEPT decision can be overridden without executive sign-off.**