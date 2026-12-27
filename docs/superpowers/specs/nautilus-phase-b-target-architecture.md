# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 2. Phase B Target Architecture

### 2.1 Architecture Philosophy: "Reuse Before Redesign"

The target architecture builds **on top of** the verified P13 foundation, not alongside or replacing it. Key principles:

1. **Reuse existing DSR gate** — `effective_dsr()`, `deflated_sharpe_multiplicity`, `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`
2. **Extend, don't replace** — Strategy model gets lifecycle fields; doesn't get replaced
3. **Enhance, don't bypass** — ResearchGate gets portfolio mode; doesn't get replaced
4. **Preserve fail-closed** — `effective_dsr()` returns None if trials != 776; unchanged
5. **Keep LIVE prohibited** — plan.md constraint, MANUAL/PAPER mode only
6. **Keep scheduler inactive** — S4.5-S4.7.6-C not complete

### 2.2 Target State Machine: Strategy Lifecycle

#### States

| State | Code Value | Description |
|---|---|---|
| `DRAFT` | `'draft'` | Strategy under development, not yet validated |
| `VALIDATED` | `'validated'` | Research complete, DSR gate passed, evidence collected |
| `APPROVED` | `'approved'` | Explicit approval by authorized agent |
| `ACTIVE` | `'active'` | Eligible for portfolio construction and manual execution |
| `ARCHIVED` | `'archived'` | No longer active; evidence preserved for audit |

#### State Transition Matrix

| From \ To | DRAFT | VALIDATED | APPROVED | ACTIVE | ARCHIVED |
|---|---|---|---|---|---|
| **DRAFT** | — | ✅ (research complete) | ✅ (self-approval) | ❌ | ❌ |
| **VALIDATED** | ❌ | — | ✅ (explicit approval) | ✅ (walk-forward passed) | ❌ |
| **APPROVED** | ❌ | ❌ | — | ✅ (manual execution ready) | ✅ (archive) |
| **ACTIVE** | ❌ | ❌ | ❌ | — | ✅ (archive with preservation) |
| **ARCHIVED** | ❌ | ❌ | ❌ | ❌ | — |

#### Transition Rules

| Transition | Initiator | Required Evidence | Conditions | Reverse |
|---|---|---|---|---|
| DRAFT → VALIDATED | Strategy owner | DSR gate pass (0.9682 > 0.9500), walk-forward complete, data quality ok | `effective_dsr()` returns 0.9682, trials=776 confirmed | Not reversible — requires new validation |
| VALIDATED → APPROVED | Authorized approver (tech lead) | Approval record, rationale, approval timestamp | Must have VALIDATED status | Reversible: APPROVED → VALIDATED (revoke approval) |
| APPROVED → ACTIVE | Strategy owner + risk check | Walk-forward out-of-sample validation, risk limit check | No active orders, MANUAL/PAPER mode only | Reversible: ACTIVE → APPROVED (deactivate) |
| ACTIVE → ARCHIVED | Strategy owner | Archive rationale, evidence preservation confirmation | No remaining active allocations | Irreversible — evidence preserved read-only |

#### Invalid Transitions (Blocked)

| Invalid Transition | Blocking Reason |
|---|---|
| DRAFT → APPROVED | Must pass validation first — skips evidence review |
| VALIDATED → ACTIVE | Without walk-forward validation — risks unvalidated strategy |
| APPROVED → DRAFT | Would delete approval record — requires revocation path |
| ACTIVE → DRAFT | Would change strategy after approval — invalidates evidence |
| Any → ARCHIVED | With active `approved_for_live=True` — must deactivate first |

### 2.3 Strategy Versioning & Immutable Evidence

#### Versioning Architecture

**Strategy Identity** — persists across versions (name, description, mode)
**Strategy Version** — immutable snapshot at each validation point
**Strategy Configuration** — code, parameters at version time

#### Version Lifecycle

```
Strategy (identity)
    ├── Version 1.0 (DRAFT) — initial creation
    │   └── Evidence: initial backtest results
    │
    ├── Version 1.1 (VALIDATED) — DSR gate passed
    │   └── Evidence: deflated_sharpe_multiplicity=0.9682, trials=776
    │
    ├── Version 1.2 (APPROVED) — explicit approval added
    │   └── Evidence: approval record, approver, timestamp
    │
    ├── Version 2.0 (ACTIVE) — re-validated after parameter change
    │   └── Evidence: new backtest with multiplicity adjustment
    │
    └── Version 3.0 (ARCHIVED) — retired, evidence preserved read-only
```

#### Immutable Evidence Binding

Each BacktestResult is bound to a specific Strategy Version at creation time. **Cannot** change strategy code after BacktestResult created with multiplicity-adjusted DSR.

**Key Rule:** `deflated_sharpe_multiplicity` and `deflated_sharpe_trials` on BacktestResult are **frozen** at creation. New strategy code → new BacktestResult with new multiplicity values.

#### Version Identifiers

| Identifier | Type | Example |
|---|---|---|
| `strategy_id` | UUID | `strat-trend-breakout-v1` |
| `version_number` | Integer | `1`, `2`, `3` |
| `created_at` | Datetime | `2026-12-20T14:32:43Z` |
| `dsr_at_version` | Decimal | `0.9682` |
| `trials_at_version` | Integer | `776` |
| `approved_by` | UUID or None | `user-tech-lead` |
| `approval_timestamp` | Datetime or None | `2026-12-20T15:00:00Z` |

### 2.4 Portfolio Construction Architecture

#### Portfolio Entity (New — Group C Model)

| Field | Type | Description |
|---|---|---|
| `id` | AutoField | PK |
| `name` | CharField (max_length=128) | Portfolio name |
| `description` | TextField (blank=True) | Optional description |
| `created_at` | DateTimeField (auto_now_add=True) | |
| `updated_at` | DateTimeField (auto_now=True) | |
| `status` | CharField (max_length=20) | DRAFT, ACTIVE, ARCHIVED |
| `const_weight_max` | Decimal (max_digits=10, decimal_places=4) | Max weight per strategy |
| `const_weight_min` | Decimal (max_digits=10, decimal_places=4) | Min weight per strategy |
| `min_strategies` | IntegerField | Minimum strategies for valid portfolio |
| `max_strategies` | IntegerField | Maximum strategies for valid portfolio |
| `correlation_threshold` | Decimal (max_digits=10, decimal_places=4) | Max pairwise correlation |
| `dsr_gate_threshold` | Decimal (max_digits=10, decimal_places=4) | Overrides 0.9500 if needed |
| `created_by` | ForeignKey(User) | Portfolio creator |

#### Portfolio Membership (Links Strategies to Portfolio)

| Field | Type | Description |
|---|---|---|
| `id` | AutoField | PK |
| `portfolio` | ForeignKey(Portfolio) | Link |
| `strategy_version` | ForeignKey(StrategyVersion) | Specific version |
| `allocation_weight` | Decimal (max_digits=10, decimal_places=4) | Portfolio weight (sum ≤ 100%) |
| `added_at` | DateTimeField (auto_now_add=True) | |
| `validation_status` | CharField | PASSED, FAILED, PENDING |
| `validation_evidence` | JSONField | DSR, correlation, risk metrics |

#### Portfolio Construction Methods (Configurable, Not Hardcoded)

| Method | Input | Formula | When to Use |
|---|---|---|---|
| **Equal Weight** | N selected strategies | `w_i = 1/N` | Simple; all strategies pass DSR gate |
| **Volatility Weighting** | N strategies | `w_i ∝ 1/vol_i` | Favor lower volatility strategies |
| **Risk Parity** | N strategies | `w_i ∝ 1/Risk_i` | Equal risk contribution |
| **Minimum Variance** | N strategies | Minimize `wᵀΣw` | Lowest portfolio volatility |
| **Maximum Diversification** | N strategies | `DI = σ_p / σ_i` | Maximize diversification index |

**Constraints (Configurable Parameters, Not Hardcoded):**
- `const_weight_max`: max weight per strategy (default: 0.40 → 40%)
- `const_weight_min`: min weight per strategy (default: 0.05 → 5%)
- `min_strategies`: minimum strategies required (default: 2)
- `max_strategies`: maximum strategies allowed (default: 6)
- `correlation_threshold`: max pairwise correlation (default: 0.7)

#### Portfolio Validation (3-Level)

| Level | Validation | Acceptance Criteria |
|---|---|---|
| **Level 1 — Individual** | Each strategy passes DSR gate | `effective_dsr() returns 0.9682`, trials=776 |
| **Level 2 — Composition** | Correlation/covariance constraints | Pairwise correlation < threshold; weight bounds observed |
| **Level 3 — Statistical** | Aggregate behavior | Portfolio volatility, drawdown within expected bounds; multiple testing corrected |

#### Portfolio-Level DSR Gate

**New Logic:** Portfolio passes DSR gate if:
1. **Minimum N strategies** pass individual DSR gate (e.g., at least 2 of 3)
2. **Weighted average DSR** > `min_deflated_sharpe` (0.9500)
   - `weighted_dsr = Σ(w_i * dsr_i) / Σ(w_i)`
3. **No single strategy exceeds** `const_weight_max` dominance

**Fail-Closed Behavior:** If any strategy in portfolio has `effective_dsr() = None` (trials != 776), entire portfolio fails DSR gate.

### 2.5 Walk-Forward Lifecycle Integration

#### Walk-Forward Validation Cycle

```
Strategy Creation (DRAFT)
    │
    ▼
Walk-Forward Validation Window 1
    │
    ├─ If pass → VALIDATED
    │   │
    │   └─→ APPROVED (explicit approval)
    │       │
    │       └─→ ACTIVE (eligible for portfolio)
    │
    └─ If fail → Reject (reset to DRAFT or ARCHIVED)
          │
          └─→ New version with corrected parameters
```

#### Key Properties

| Property | Specification |
|---|---|
| **Window Duration** | Configurable; typical 6-12 months OOS |
| **Rolling Windows** | Overlapping or non-overlapping (configurable) |
| **Out-of-Sample** | Must be separate from in-sample training |
| **Staleness Limit** | Evidence stale after 90 days without re-validation |
| **Pilot Window** | First ACTIVE allocation is "pilot" — can be reversed |

#### Walk-Forward Triggers

| Trigger | Action |
|---|---|
| New backtest result created | Re-evaluate walk-forward status |
| Strategy parameter change | Create new version, re-validate |
| DSR threshold change | Re-run gate on all active strategies |
| Portfolio rebalancing | Re-validate all constituent strategies |
| 90 days without activity | Mark evidence as stale; require re-validation |

### 2.6 Performance Monitoring & Comparison

#### Research Monitoring (MANUAL/PAPER mode)

| Metric | Source | Monitoring Frequency |
|---|---|---|
| DSR individual | `deflated_sharpe_multiplicity` per BacktestResult | Per backtest result |
| Portfolio DSR | Weighted average | On portfolio rebalance |
| Correlation drift | Pairwise correlation matrix | Weekly |
| Walk-forward status | Validation cycle | On each window completion |
| Stale evidence | 90-day threshold | Daily check |

#### Paper Monitoring (Same as Research, +)

| Additional Metric | Source |
|---|---|
| Expected vs realized | Paper execution logs |
| Drawdown tracking | Paper PnL records |
| Allocation drift | Portfolio weight changes |

#### Manual Execution Monitoring

| Metric | Source | Notes |
|---|---|---|
| Order fill rate | Order model `executed` flag | 0 records currently |
| Strategy signal compliance | Signal review pipeline | Inherits existing execution |

#### Key Bias Controls (Mandatory)

| Bias Type | Control |
|---|---|
| **Survivorship bias** | Only include strategies with complete history; no survivor filtering |
| **Look-ahead bias** | Walk-forward: in-sample ≠ out-of-sample data |
| **Selection bias** | Pre-specified universe; no retroactive addition |
| **Data snooping** | Multiple testing correction at portfolio level |
| **Overfitting** | DSR multiplicity N=776 guards against |
| **Regime shift** | Correlation monitoring; volatility drift alerts |

### 2.7 Auditability & Governance

#### Required Audit Records

| Event | Data Captured | Immutable |
|---|---|---|
| Strategy created | `strategy_id`, `created_by`, `created_at`, version 1.0 | ✅ Yes |
| Version promoted | `from_state`, `to_state`, `promoted_by`, `timestamp`, rationale | ✅ Yes |
| DSR gate pass | `effective_dsr()` result, `trials` count, `dsr_multiplicity` | ✅ Yes |
| Approval granted | `approved_by`, `approval_timestamp`, `approval_rationale` | ✅ Yes |
| Portfolio constructed | `portfolio_id`, `strategy_versions`, `allocation_weights`, `validation_status` | ✅ Yes |
| Portfolio deconstructed | `portfolio_id`, `reasons`, `evidence_preserved` | ✅ Yes |
| Strategy archived | `archived_by`, `timestamp`, `evidence_retention_confirmation` | ✅ Yes |

#### Audit Trail Properties

1. **Append-only** — No modification of historical records
2. **Tamper-evident** — Each record references previous (hash chain optional)
3. **Complete** — Every state transition has a record
4. **Retrievable** — Can reconstruct any strategy's history
5. **Retention** — Evidence preserved read-only; minimum 7 years

#### Governance Rules

| Rule | Enforcement |
|---|---|
| No backdating approvals | System timestamp required; manual override requires G5 gate |
| No post-approval strategy changes | Versioning: new code → new version → new backtest |
| No portfolio without approval | Portfolio construction requires at least APPROVED strategies |
| No LIVE without full validation | plan.md constraint; must pass all Phase B gates |
| No scheduler activation | S4.5-S4.7.6-C must be completed separately |

### 2.8 Target Architecture Summary Diagram (Mermaid)

```
graph TD
    %% Strategy Lifecycle
    subgraph Strategy_Lifecycle
        S1[DRAFT] -->|research complete| S2[VALIDATED]
        S2 -->|explicit approval| S3[APPROVED]
        S3 -->|walk-forward passed| S4[ACTIVE]
        S4 -->|archive| S5[ARCHIVED]
    end

    %% Strategy Versioning
    subgraph Versioning
        V1[Version 1.0] -->|DSR gate pass| V2[Version 1.1]
        V2 -->|approval added| V3[Version 1.2]
        V3 -->|re-validate| V4[Version 2.0]
    end

    %% Portfolio Construction
    subgraph Portfolio_Construction
        P1[Select Strategies] -->|DSR gate each| P2[Check Constraints]
        P2 -->|pass| P3[Allocate Weights]
        P3 -->|validate| P4[Portfolio ACTIVE]
        P4 -->|rebalance| P5[Portfolio REBALANCE]
    end

    %% Connections
    S1 -->|create version| V1
    V1 -->|backtest result| B1[BacktestResult]
    B1 -->|dsr=0.9682, trials=776| G1[DSR Gate: effective_dsr()]
    G1 -->|pass 0.9682 > 0.9500| S2
    S3 -->|portfolio eligible| P1
    P4 -->|portfolio DSR weighted avg| G2[Portfolio DSR Gate]
    G2 -->|weighted > 0.9500| P5

    style Strategy_Lifecycle fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px
    style Versioning fill:#e3f2fd,stroke:#1565c0,stroke-width:2px
    style Portfolio_Construction fill:#fff3e0,stroke:#ef6c00,stroke-width:2px
```

### 2.9 Open Questions — Requiring Operator Decision

| # | Question | Options | Default/Recommended |
|---|---|---|---|
| B1 | `const_weight_max` default value | 0.40 (40%), 0.50 (50%), other | **0.40** — prevents dominance |
| B2 | `min_strategies` minimum | 2, 3, other | **2** — diversification baseline |
| B3 | `max_strategies` maximum | 6 (strategy count), 8, other | **6** — matches current strategy count |
| B4 | `correlation_threshold` default | 0.70, 0.80, other | **0.70** — standard diversification |
| B5 | Walk-forward window duration | 6 months, 12 months, configurable | **Configurable** — per strategy |
| B6 | Stale evidence threshold | 90 days, 180 days, configurable | **90 days** — balance practicality |
| B7 | Portfolio revalidation trigger | On rebalance only, weekly, configurable | **On rebalance** — reduce computation |
| B8 | `approved_for_live` in portfolio | Inherited from constituent strategies, separate gate | **Inherited** — consistent with P13 |
| B9 | `dsr_gate_threshold` override per portfolio | Fixed 0.9500, per-portfolio configurable | **Fixed 0.9500** — P13 integrity |

---

## NEXT: Phase B Data Model & API Design (nautilus-phase-b-data-model-api-design.md)