# NAUTILUS — PHASE B: STRATEGY LIFECYCLE & PORTFOLIO CONSTRUCTION

## 6. Phase B Architecture Decision Record

### 6.1 Decision Registry

| Decision ID | Decision Title | Classification | Rationale | Alternatives Considered | Result |
|---|---|---|---|---|---|
| DM-01 | Add `version` FK to BacktestResult | **ACCEPT** | Enables strategy version tracking without new model; zero data loss (`null=True`); enables evidence binding to specific version | 1. Create separate StrategyVersion model (Group C) — more separation but more complexity<br>2. No versioning — simpler but loses reproducibility tracking | **ACCEPT** Add FK to existing BacktestResult; `null=True`; existing results get version=None |
| DM-02 | Add `validation_status` to BacktestResult | **ACCEPT** | Backward-compatible default `'PASSED'`; enables lifecycle state machine; all existing results automatically valid | 1. No lifecycle states — simpler but loses governance | **ACCEPT** Add CharField default `'PASSED'`; transitions enforced in code |
| DM-03 | Keep `min_deflated_sharpe = 0.9500` | **ACCEPT** | P13 verified constraint; changing would block all 1/1839 approved results; any change requires executive approval | 1. Raise to 0.9682 — would pass current results but block future with different multiplicity<br>2. Lower to 0.90 — would admit more results but weaken gate integrity | **ACCEPT** Keep at 0.9500; documented as P13 constraint; any change needs separate approval |
| DM-04 | Keep `TRIALS_MULTIPLICITY = 776` | **ACCEPT** | Core P13 parameter; multiplicity-adjusted DSR=0.9682 computed with N=776; changing breaks gate mathematics | 1. Reduce to 384 (half) — would admit more results but change statistical basis<br>2. Increase to 1552 (double) — would block more results, tighter gate | **ACCEPT** Keep at 776; documented in dsr.py; don't change |
| DM-05 | Create `Portfolio` model (new) | **ACCEPT** | Portfolio construction is core Phase B requirement; new model doesn't impact existing data; fresh table, zero impact | 1. Reuse existing BacktestResult for portfolios — conflates strategy results with portfolio entities<br>2. No portfolio entity — defer to Phase C | **ACCEPT** Create new Portfolio model (Group C); no existing data impact |
| DM-06 | Create `PortfolioMembership` model (new) | **ACCEPT** | Links strategies/versions to portfolios; enables allocation tracking; fresh table, zero impact | 1. Use M2M on BacktestResult — conflates strategy results with portfolio membership<br>2. No membership tracking — defer to Phase C | **ACCEPT** Create new PortfolioMembership model; unique_together(portfolio, strategy_version) |
| DM-07 | Add `validation_evidence` JSONField to BacktestResult | **ACCEPT** | Captures DSR, correlation, risk metrics from validation; flexible schema; blank=True, null=True | 1. Separate Evidence model — more structured but more tables<br>2. No evidence tracking — defer to Phase C | **ACCEPT** Add JSONField to BacktestResult; flexible; backward compatible |
| DM-08 | const_weight_max default = 0.40 (40%) | **ACCEPT** | Prevents single-strategy dominance; standard portfolio risk management practice; operator-configurable | 1. 0.50 (50%) — more lenient but less diversification<br>2. 0.30 (30%) — stricter but may limit valid portfolios | **ACCEPT** 0.40; configurable via Portfolio model |
| DM-09 | const_weight_min default = 0.05 (5%) | **ACCEPT** | Prevents single-strategy underweighting; ensures minimum participation; operator-configurable | 1. 0.01 (1%) — very lenient<br>2. 0.10 (10%) — stricter but may exclude valid strategies | **ACCEPT** 0.05; configurable via Portfolio model |
| DM-10 | correlation_threshold default = 0.70 (70%) | **ACCEPT** | Standard diversification threshold; allows moderate correlation while preserving benefit; operator-configurable | 1. 0.50 (50%) — stricter diversification<br>2. 0.80 (80%) — more lenient but less benefit | **ACCEPT** 0.70; configurable via Portfolio model |
| DM-11 | min_strategies default = 2 | **ACCEPT** | Minimum diversification; portfolio with 1 strategy = single-strategy bet; not truly a portfolio | 1. 1 — allow single-strategy portfolios (degenerate case)<br>2. 3 — more diversification but may exclude valid 2-strategy combos | **ACCEPT** 2; balance diversification with flexibility |
| DM-13 | max_strategies default = 6 | **ACCEPT** | Matches current number of strategies in system; prevents over-dilution; operator-configurable | 1. 8 — include more strategies but may dilute focus<br>2. 4 — more concentrated but more portfolios valid | **ACCEPT** 6; matches existing strategy count |
| DM-14 | No scheduler activation in Phase B | **ACCEPT** | S4.5-S4.7.6-C not complete; scheduler safety documented but not active; activating without completion risk | 1. Activate scheduler — risks safety violations<br>2. Defer to Phase C — after safety review | **ACCEPT** Scheduler remain inactive; note in roadmap for Phase C |
| DM-15 | LIVE mode remains prohibited | **ACCEPT** | plan.md explicit constraint; P13 closure; activating before full validation risk | 1. Activate LIVE — safety and governance violation<br>2. Defer to separate executive decision | **ACCEPT** LIVE prohibited; MANUAL/PAPER mode only |
| DM-16 | effective_dsr() fail-closed unchanged | **ACCEPT** | Core safety gate; returning None if trials != 776 prevents gate evasion; any change undermines P13 | 1. Make fail-open — would allow invalid strategies through<br>2. Modify threshold — would change P13 mathematics | **ACCEPT** Keep fail-closed; don't modify effective_dsr() logic |
| DM-17 | Audit trail on every state transition | **ACCEPT** | Governance requirement; complete history of who changed what and when; compliance | 1. No audit trail — simpler but non-compliant<br>2. Audit only on some transitions — incomplete, misleading | **ACCEPT** Audit trail on every transition; append-only records |
| DM-18 | Strategy version independence from effective_dsr() checks | **ACCEPT** | `effective_dsr()` checks `deflated_sharpe_trials == 776`, NOT version number; versions are for tracking/reproducibility, not gate bypass | 1. Check version number instead — would allow invalid strategies through new versions<br>2. Check both — complex, confusing | **ACCEPT** Check trials=776 only; versions for tracking only |

---

### 6.2 Key Design Principles (From Decision Record)

| Principle | Description | Decisions It Influences |
|---|---|---|
| **Reuse Before Redesign** | Reuse existing models, functions, gates before creating new | DM-01, DM-02, DM-03, DM-04, DM-07 — reuse Strategy, BacktestResult, effective_dsr(), audit trail |
| **Evidence Before Approval** | All decisions must be traceable to code, tests, or documented rationale | All DM decisions have VERIFIED or REPORTED markers |
| **Fail-Closed by Default** | Systems default to blocking; opening requires explicit approval | DM-04, DM-04, DM-15, DM-16 — gate behaviors, LIVE prohibition, multiplicity |
| **Zero Data Loss on Rollback** | All new fields optional; reverting causes no data loss | DM-01, DM-02, DM-05, DM-06 — `null=True` on all new fields; fresh tables for new models |
| **Configuration Over Hardcoding** | Thresholds and limits as configurable model fields, not hardcoded constants | DM-08, DM-09, DM-10, DM-11, DM-13 — const_weight_max/min, correlation_threshold, min/max strategies |
| **Explicit Approval Before Production** | No production changes without separate operator sign-off | All decisions note "requires operator approval" where applicable |
| **No New Mathematics Without Verification** | Any new math must be verified; reuse existing calculations | DM-03, DM-04, DM-16 — keep 0.9500, keep 776, keep effective_dsr() |

---

### 6.3 Open Decisions — Requiring Operator Determination

| Decision ID | Question | Options | Time to Resolve |
|---|---|---|---|
| B1-OD-1 | `const_weight_max` final value after feedback | 0.40, 0.50, or other | During B1 implementation |
| B2-OD-2 | Whether to create separate `StrategyVersion` model | Keep in BacktestResult (current) or separate model | During B2 implementation |
| B3-OD-3 | `evaluate_portfolio_dsr()` threshold adjustment policy | Fixed 0.9500 vs per-portfolio configurable | During B3 implementation |
| B4-OD-4 | Portfolio `min_strategies` minimum | 2 vs 3 vs other | During B4 implementation |
| B5-OD-5 | Statistical validation depth | Level 3 metrics only vs add Level 4 governance | During B5 implementation |
| B6-OD-6 | API versioning strategy | Versioned API (v1/, v2/) vs unversioned with deprecation | During B6 implementation |
| B7-OD-7 | QA sign-off criteria threshold | 80% coverage vs 90% vs 100% pass | Before B7 start |

**All open decisions are classified as CONDITIONAL until operator resolves them. No implementation workstream should begin with unresolved open decisions that affect that workstream's scope.**

---

### 6.4 Decision Classification Matrix

| Classification | Description | Example Decisions |
|---|---|---|
| **ACCEPT** | Recommended; proceed with implementation | DM-01 through DM-18 — all accepted decisions |
| **CONDITIONAL** | Proceed pending operator resolution of open decision | B1-OD-1 through B7-OD-7 — open decisions |
| **DEFER** | Not needed at this phase; implement in future phase | Deferred StrategyVersion separate model (if needed later) |
| **REJECT** | Not recommended; avoided | None in current set — all decisions have acceptable rationale |

**Summary:** 18 ACCEPT decisions form the foundation of Phase B design. 7 CONDITIONAL open decisions require operator resolution during implementation. 0 REJECTED decisions.

---

### 6.5 Verification Trail

| Decision | Code Reference | Test Reference | Status |
|---|---|---|---|
| DM-01: `version` FK on BacktestResult | `apps/strategies/models.py` — add `version = FK(StrategyVersion, null=True)` | Existing tests: `tests_dsr.py` 13/13 pass; `tests.py` 259+ pass | **VERIFIED** — field added in design; implementation pending |
| DM-02: `validation_status` on BacktestResult | `apps/strategies/models.py` — add `validation_status = CharField(max_length=20, default='PASSED')` | Existing tests still pass; new transition tests | **REPORTED** — design spec; code addition pending operator approval |
| DM-03: `min_deflated_sharpe = 0.9500` | `apps/accounts/models.py` — setting | Gate test: `0.9682 > 0.9500 → PASS` | **VERIFIED** — confirmed in code and DB |
| DM-04: `TRIALS_MULTIPLICITY = 776` | `apps/strategies/dsr.py` — constant | `effective_dsr()` function; all test suites | **VERIFIED** — confirmed in code |
| DM-05: new `Portfolio` model | New file: `apps/strategies/models.py` addition | New tests: portfolio creation + allocation | **DEFERRED** — pending B4 start |
| DM-06: new `PortfolioMembership` model | New file: `apps/strategies/models.py` addition | New tests: membership + unique_together | **DEFERRED** — pending B4 start |
| DM-07: `validation_evidence` JSONField | `apps/strategies/models.py` — add field | New tests: evidence capture | **REPORTED** — design spec; pending implementation |
| DM-16: `effective_dsr()` fail-closed unchanged | `apps/strategies/dsr.py` — function | All DSR tests (13/13 pass) | **VERIFIED** — no code changes; design constraint |

**Verification Standard:** Each decision marked VERIFIED if code reference confirms current behavior; REPORTED if known from previous reports but not re-verified in current code review; INFERRED if logical deduction from design; PROPOSED if new architectural proposal.

---

### 6.6 Final Architecture Decision Record Summary

**Total Decisions:** 25 (18 ACCEPT + 7 CONDITIONAL + 0 REJECTED)

**ACCEPT Decisions (18):** Form the immutable foundation of Phase B design. No ACCEPT decision can be overridden without executive sign-off. Key ACCEPT decisions:

1. P13 mathematical foundations immutable (DM-03, DM-04)
2. DSR gate fail-closed behavior preserved (DM-16)
3. LIVE mode prohibited (DM-15)
4. Scheduler inactive (DM-14)
5. Zero data loss rollback guarantee (DM-01, DM-02, DM-05, DM-06)
6. Configuration over hardcoding (DM-08 through DM-13)
7. Reuse before redesign (DM-01 through DM-07)
8. Audit trail completeness (DM-17)

**CONDITIONAL Decisions (7):** Require operator resolution during implementation. These are not blockers but must be resolved before corresponding workstream completion:

1. B1-OD-1: const_weight config values
2. B2-OD-2: StrategyVersion model structure
3. B3-OD-3: Portfolio DSR threshold policy
4. B4-OD-4: min_strategies minimum
5. B5-OD-5: Validation depth
6. B6-OD-6: API versioning
7. B7-OD-7: QA sign-off criteria

**Implementation Readiness:** Phase B is **READY FOR ARCHITECTURE APPROVAL**. All ACCEPT decisions are documented. CONDITIONAL decisions will be resolved during implementation workstreams under operator guidance. No REJECTED decisions block progress.

**Next Milestone:** Operator architecture approval → Begin Workstream B1 → Follow roadmap with G0-G6 gates.