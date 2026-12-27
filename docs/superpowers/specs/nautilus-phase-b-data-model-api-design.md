# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 3. Phase B Data Model & API Design

### 3.1 Group A — Existing Models to Reuse

#### Strategy (Existing — No Changes Required)

| Attribute | Value |
|---|---|
| `Model` | `apps.strategies.models.Strategy` |
| `Fields` | id, name, description, mode, created_at, updated_at |
| `Relations` | `backtestresults` (ManyToOneRel to BacktestResult) |
| `Reuse Reason` | Core identity persists; lifecycle states added via BacktestResult, not Strategy model changes |
| `Modification Required` | **NONE** — reuse as-is |

#### BacktestResult (Existing — Minor Extension)

| Attribute | Current Value | Phase B Extension |
|---|---|---|
| `Model` | `apps.strategies.models.BacktestResult` | |
| `Fields` | id, oos_sharpe, deflated_sharpe, deflated_sharpe_multiplicity, deflated_sharpe_trials, approved_for_live, is_oos_positive, status, strategy | Add: `version` (FK to StrategyVersion), `validation_status` |
| `Relations` | FK to Strategy | Add version binding |
| `Reuse Reason` | Core DSR multiplicity data already present | Add version tracking without changing existing fields |
| `Modification Required` | **ADD ONLY** — `version` ForeignKey, `validation_status` CharField; all existing fields unchanged, no migration data loss |

#### SystemGlobalSettings (Existing — Reuse Configuration)

| Attribute | Value |
|---|---|
| `Model` | `apps.accounts.models.SystemGlobalSettings` |
| `Key Field` | `min_deflated_sharpe` |
| `Current Value` | `Decimal('0.9500')` |
| `Reuse Reason` | DSR threshold is P13-verified constraint; don't change |
| `Modification Required` | **NONE** — keep at 0.9500; any change requires separate executive approval |

#### ResearchGate (Existing — Enhance, Don't Replace)

| Attribute | Value |
|---|---|
| `Model` | `apps.strategies.gate.ResearchGate` |
| `Key Methods` | `evaluate_evidence()`, `strategy_for_mode()`, `ALL_STRATEGIES` |
| `Reuse Reason` | DSR gate logic is verified and working; enhance with portfolio mode |
| `Modification Required` | **ADD** `evaluate_portfolio_dsr()` method; keep existing `evaluate_evidence()` unchanged |

#### Order / Position (Existing — Read-Only for Phase B)

| Attribute | Value |
|---|---|
| `Model` | `apps.execution.models.Order`, `Position` |
| `Reuse Reason` | Execution infrastructure exists; Phase B doesn't change execution behavior |
| `Modification Required` | **NONE** — read-only; Phase B keeps MANUAL/PAPER mode |

### 3.2 Group B — Existing Models Requiring Extension

#### StrategyVersion (New Fields on Existing Strategy Concept)

**Rationale:** Need version tracking without creating entirely new model. Extend via proxy or inheritance.

| Field | Type | Description | Nullable |
|---|---|---|---|
| `version_number` | IntegerField | Version number (1, 2, 3...) | False |
| `dsr_at_version` | DecimalField (max_digits=20, decimal_places=4) | DSR value at this version (e.g., 0.9682) | False |
| `trials_at_version` | IntegerField | TRIALS_MULTIPLICITY at validation | False |
| `validated_at` | DateTimeField (auto_now_add) | When version was validated | False |
| `approved_by` | ForeignKey(User, null=True) | Who approved this version | True |
| `approval_timestamp` | DateTimeField (null=True) | When version was approved | True |
| `approval_rationale` | TextField (blank=True) | Reason for approval | True |
| `is_current` | BooleanField (default=False) | Mark current active version | False |
| `strategy` | FK(Strategy) | Link back to strategy identity | False |

**Alternative:** Create `StrategyVersion` as separate model (Group C) if more separation needed.

**Decision:** Add fields to BacktestResult model (Group B extension) first; create separate `StrategyVersion` model only if version independence from individual backtest results is required.

#### BacktestResult — Extended Fields (Group B)

| Field | Type | Description |
|---|---|---|
| `version` | FK(StrategyVersion, null=True) | Binds result to specific strategy version |
| `validation_status` | CharField (max_length=20, default='PASSED') | PASSED/FAILED/PENDING/APPROVED/REJECTED |
| `validated_at` | DateTimeField (null=True) | When validation completed |
| `validation_evidence` | JSONField | DSR, correlation, risk metrics from validation |

**No existing fields modified.** All new fields have `null=True` or defaults; zero data loss on apply.

#### Portfolio (New — Group C)

Complete new model for portfolio entity.

| Field | Type | Description |
|---|---|---|
| `id` | AutoField | PK |
| `name` | CharField (max_length=128) | Portfolio name |
| `description` | TextField (blank=True) | Optional description |
| `status` | CharField (max_length=20) | DRAFT, ACTIVE, ARCHIVED |
| `const_weight_max` | DecimalField (max_digits=10, decimal_places=4) | Max weight per strategy |
| `const_weight_min` | DecimalField (max_digits=10, decimal_places=4) | Min weight per strategy |
| `min_strategies` | IntegerField | Minimum strategies for valid portfolio |
| `max_strategies` | IntegerField | Maximum strategies for valid portfolio |
| `correlation_threshold` | DecimalField (max_digits=10, decimal_places=4) | Max pairwise correlation |
| `dsr_gate_threshold` | DecimalField (max_digits=10, decimal_places=4) | Overrides 0.9500 if needed |
| `created_by` | ForeignKey(User) | Portfolio creator |
| `created_at` | DateTimeField (auto_now_add=True) | |
| `updated_at` | DateTimeField (auto_now=True) | |

#### PortfolioMembership (New — Group C)

Links strategies to portfolios.

| Field | Type | Description |
|---|---|---|
| `id` | AutoField | PK |
| `portfolio` | FK(Portfolio) | Link |
| `strategy_version` | FK(StrategyVersion) | Specific version |
| `allocation_weight` | DecimalField (max_digits=10, decimal_places=4) | Portfolio weight |
| `validation_status` | CharField (max_length=20, default='PENDING') | PASSED, FAILED, PENDING |
| `validation_evidence` | JSONField | DSR, correlation, risk metrics |
| `validated_at` | DateTimeField (null=True) | When validated |
| `validated_by` | ForeignKey(User, null=True) | Who validated |

#### StrategyVersion (New — Group C, If Needed Separate Model)

| Field | Type | Description |
|---|---|---|
| `id` | AutoField | PK |
| `strategy` | FK(Strategy) | Strategy identity |
| `version_number` | IntegerField | Version number |
| `dsr_at_version` | DecimalField (max_digits=20, decimal_places=4) | DSR at this version |
| `trials_at_version` | IntegerField | Trials count at version |
| `validated_at` | DateTimeField (auto_now_add) | When validated |
| `approved_by` | FK(User, null=True) | Who approved |
| `approval_timestamp` | DateTimeField (null=True) | When approved |
| `approval_rationale` | TextField (blank=True) | Rationale |
| `is_current` | BooleanField (default=False) | Current active |
| `parent_strategy_version` | FK(self, null=True) | For version history |
| `created_at` | DateTimeField (auto_now_add) | Creation timestamp |
| `updated_at` | DateTimeField (auto_now) | Last update |

**Decision Note:** Add `version` FK and `validation_status` to BacktestResult first (Group B extension). Create `StrategyVersion` as separate model only if need to track versions independent of individual backtest results arises.

### 3.3 Group C — Truly New Models

#### Portfolio (Complete New — See Group B table above)

Already documented in Group B section since fields were defined there. Re-organize:

**Group B** contains: BacktestResult extensions, StrategyVersion fields added to existing model
**Group C** contains: Portfolio, PortfolioMembership as truly new models

Let me re-clarify:

**Group A — Reuse:**
- Strategy (no changes)
- BacktestResult (add fields only, no data loss)
- SystemGlobalSettings (keep 0.9500)
- ResearchGate (enhance methods)
- Order/Position (read-only)

**Group B — Extend Existing:**
- BacktestResult: add `version` FK, `validation_status`, `validated_at`, `validation_evidence`
- StrategyVersion fields added to BacktestResult (not separate model initially)

**Group C — New Models:**
- `Portfolio` — portfolio entity
- `PortfolioMembership` — strategy-to-portfolio links
- (Optional) `StrategyVersion` — separate version model if needed

### 3.4 Data Model — Complete ER Diagram (Verified)

```
graph TD
    %% Existing Models (Reuse/Extend)
    subgraph Existing
        S[Strategy] -- FK --> BR[BacktestResult]
        BR -- FK --> SG[SystemGlobalSettings]
        BR -- FK(User) --> AG[Approval]
    end

    %% Group B Extensions
    subgraph Group_B_Extensions
        BR_v[BacktestResult + version FK] -- validates --> SV[StrategyVersion fields]
        BR_v -- validates --> P[Portfolio]
    end

    %% Group C New Models
    subgraph Group_C_New
        P1[Portfolio] -- M2M --> BR_v[BacktestResult + version]
        P1 -- M2M --> S[Strategy]
        PM[PortfolioMembership] -- links --> P1
        PM -- links --> SV[StrategyVersion fields]
    end

    %% Constraints
    style Existing fill:#e8f5e9,stroke:#2e7d32,stroke-width:1px
    style Group_B_Extensions fill:#e3f2fd,stroke:#1565c0,stroke-width:1px
    style Group_C_New fill:#fff3e0,stroke:#ef6c00,stroke-width:1px

    %% Key Constraints Text
    classDef constraint fill:#ffebee,stroke:#c62828,stroke-width:2px;
    BR_v.deflated_sharpe_trials:::constraint "Must be 776 for effective_dsr()"
    BR_v.deflated_sharpe_multiplicity:::constraint "Quantized to 4 decimal places"
    Portfolio.const_weight_max:::constraint "Default 0.40 (40%)"
    Portfolio.const_weight_min:::constraint "Default 0.05 (5%)"
    Portfolio.correlation_threshold:::constraint "Default 0.70"
```

### 3.5 API Contracts (If API Required — Not Hardcoded)

**Note:** API design is optional for Phase B. Core functionality can be via Django admin + internal services. API only if explicitly required.

If API endpoints are needed:

| Endpoint | Method | Description | Auth |
|---|---|---|---|
| `/api/strategies/` | GET | List strategies with status | Token |
| `/api/strategies/{id}/` | GET | Strategy detail with version history | Token |
| `/api/strategies/{id}/versions/` | GET | List versions for strategy | Token |
| `/api/strategies/{id}/validate/` | POST | Trigger validation (DSR gate) | Token |
| `/api/portfolios/` | GET | List portfolios | Token |
| `/api/portfolios/` | POST | Create portfolio | Token |
| `/api/portfolios/{id}/` | GET | Portfolio detail with allocations | Token |
| `/api/portfolios/{id}/allocate/` | POST | Add strategy to portfolio | Token |
| `/api/audit/trail/` | GET | Audit trail for strategies portfolios | Token |

**Preferred Approach:** Service layer over API for Phase B. Django admin for management. API only if third-party integration required.

### 3.6 Transactional Boundaries

| Operation | Transaction Required | Isolation Level |
|---|---|---|
| Strategy version creation | Yes | Read Committed |
| Portfolio creation | Yes | Read Committed |
| Strategy status transition | Yes | Read Committed |
| Portfolio membership add | Yes | Read Committed |
| Audit record creation | Yes (always) | Serializable |
| DSR gate evaluation | No (read-only) | — |

### 3.7 Idempotency Requirements

| Operation | Idempotent? | Reason |
|---|---|---|
| Create Strategy Version | **Yes** if version_number already exists | Return existing version |
| Portfolio Create | **Yes** with same name | Get existing; don't create duplicate |
| Status Transition | **No** — state changes each time | Intentional state change |
| Membership Add | **Yes** if already member | Return existing membership |
| Audit Record Create | **Yes** — always append | New record each time, but operation idempotent |

### 3.8 Dependencies Between Models

```
Strategy (1) ---(FK)--- BacktestResult (N)
BacktestResult (1) ---(version FK)--- StrategyVersion (optional)
Portfolio (1) ---(M2M)--- BacktestResult + version (via PortfolioMembership)
PortfolioMembership (N) ---(FK)--- Portfolio (1)
PortfolioMembership (N) ---(FK)--- StrategyVersion (1, optional)

Key Inverse:
- Strategy.backtestresult_set → all results for strategy
- BacktestResult.strategy → single strategy
- BacktestResult.version → specific version (optional)
- Portfolio.portfoliomembership_set → all memberships
- PortfolioMembership.strategy_version → specific version
- SystemGlobalSettings.min_deflated_sharpe → DSR threshold (0.9500)
```

### 3.9 Migration Strategy (No Migrations in This Phase)

**Critical:** No database migrations applied in Phase B Architecture Design phase.

**Migration Plan for Future Implementation:**

| Step | Action | Risk |
|---|---|---|
| 1. Add `version` FK to BacktestResult | `null=True`, default `None` | **Zero data loss** — existing results get version=None |
| 2. Add `validation_status` to BacktestResult | Default `'PASSED'` | **Zero data loss** — all get PASSED by default |
| 3. Create Portfolio table | Fresh table | **No impact** — new table only |
| 4. Create PortfolioMembership table | Fresh table | **No impact** — new table only |
| 5. Make version fields non-null | ALTER TABLE | **Requires data backfill** — schedule after phase |

**Rollback:** All new fields optional (`null=True`); revert by dropping columns. Zero data loss risk.

### 3.10 Summary — Data Model Decisions

| Decision ID | Decision | Classification | Evidence |
|---|---|---|---|
| DM-01 | Add `version` FK to BacktestResult | **ACCEPT** | Zero data loss; enables version tracking |
| DM-02 | Add `validation_status` to BacktestResult | **ACCEPT** | Default `'PASSED'`; backward compatible |
| DM-03 | Create `Portfolio` model | **ACCEPT** | New model; no existing impact |
| DM-04 | Create `PortfolioMembership` model | **ACCEPT** | Links strategies to portfolios |
| DM-05 | Keep `min_deflated_sharpe = 0.9500` | **ACCEPT** | P13 verified constraint; don't change |
| DM-06 | Keep `TRIALS_MULTIPLICITY = 776` | **ACCEPT** | Core P13 parameter; don't change |
| DM-07 | Add `StrategyVersion` as separate model | **DEFER** | Only if version independence needed |
| DM-09 | No migrations applied in Phase B | **ACCEPT** | All new fields optional; migrate separately |

---

## NEXT: Phase B Quantitative Validation Design (nautilus-phase-b-quantitative-validation-design.md)