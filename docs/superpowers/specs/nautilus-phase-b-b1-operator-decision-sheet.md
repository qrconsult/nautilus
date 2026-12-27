# NAUTILUS — PHASE B: B1 Operator Decision Sheet
## Strategy Versioning & Lifecycle | Post-G0 Sign-off

**IMPORTANT:** This decision sheet is UNSIGNED. G0 operator sign-off is PENDING. B1 implementation is UNAUTHORIZED. No code, tests, database, .env, processes, scheduler, or Git state changes have been made and NONE should be made until the operator completes sign-off.

**Decision Date:** 2026-12-26
**Gate:** G0 — Architecture Approval
**B1 Workstream:** Strategy Versioning & Lifecycle
**Status:** PENDING OPERATOR RESOLUTION
**Verdict:** PENDING — operator sign-off required

---

## 1. B1-OD-1: const_weight_max Final Value

This is the B1 conditional decision requiring operator resolution.

### 1.1 Exact Wording

| B1-OD-1 | `const_weight_max` final value after feedback |
|---|---|

### 1.2 Available Options

| Option | Value | Description |
|---|---|---|
| **A — 0.40 (40%)** | `const_weight_max = 0.40` | Prevents single-strategy dominance; standard portfolio risk management practice; aligns with DM-08 ACCEPT decision; configurable via Portfolio model |
| **B — 0.50 (50%)** | `const_weight_max = 0.50` | More lenient; allows up to 50% allocation to any single strategy; may reduce portfolio count validity; less diversification enforcement |
| **C — Other** | Custom value | Alternative threshold; would require explicit specification and rationale; may have compatibility implications |

### 1.3 Recommendation from Approved Design

**Recommended: Option A — 0.40 (40%)**

**Rationale:**
- Aligns with DM-08 ACCEPT decision already documented in the Phase B architecture
- Prevents single-strategy dominance in portfolio construction — core diversification principle
- Standard portfolio risk management practice; conservative but sound
- Configurable via Portfolio model; operators can adjust if business needs change
- Maintains consistency with already-approved architecture baseline
- Technical: Both 0.40 and 0.50 are valid DecimalField values; no code change needed to switch, but migration may be required for existing data

### 1.4 Technical Implications

| Aspect | Option A (0.40) | Option B (0.50) |
|---|---|---|
| **Diversification enforcement** | Stronger — max 40% per strategy | Weaker — max 50% per strategy |
| **Portfolio validity** | More portfolios may meet min/max constraints | Fewer portfolios valid; some combinations excluded |
| **Single-strategy risk** | Lower — no strategy can exceed 40% | Higher — one strategy could dominate 50% |
| **Configurability** | Via Portfolio model — same as currently designed | Via Portfolio model — same mechanism |
| **Migration impact** | Existing data may need re-allocation if upgrading from 0.40→0.50 | Existing data may need re-allocation if upgrading from 0.50→0.40 |
| **Code change required** | None — 0.40 is default from DM-08 | None — 0.50 also valid DecimalField; same code path |
| **Test impact** | Existing 346 test suites unchanged | Existing 346 test suites unchanged |

### 1.5 Security and Operational Implications

| Aspect | Option A (0.40) | Option B (0.50) |
|---|---|---|
| **Attack surface** | Smaller — less concentration risk in portfolio allocation | Larger — 50% concentration creates single-point risk |
| **Manipulation risk** | Lower — harder for single strategy to game allocation | Higher — 50% threshold easier to exploit |
| **Operational flexibility** | Less flexible; may require more strategies per portfolio | More flexible; fewer strategies needed for same allocation |
| **Compliance** | Aligns with risk-management best practices | May require additional compliance justification |
| **Audit clarity** | Clear 40% boundary — easy to audit and verify | 50% boundary — still clear but less conservative |
| **PortSwigger/WAF considerations** | No HTTP security implications | No HTTP security implications |

### 1.6 Compatibility with Existing Code

| Component | Current State | Option A Impact | Option B Impact |
|---|---|---|---|
| `const_weight_max` field | Default 0.40 from DM-08 ACCEPT | Zero — retains current default | Requires value change; migration if existing data |
| Portfolio allocation code | Uses `const_weight_max` from model | Zero — same code path, different default | Zero — same code path, different default |
| BacktestResult const_weight | Existing field; default not enforced at model level | Zero — unchanged | Zero — unchanged |
| DM-08 decision record | Documents 0.40 as ACCEPT | **Confirmed** — no change needed | Change required; document update needed |
| Database schema | `const_weight_max` DecimalField | Zero change needed | Zero change needed (same field, different default) |

**Compatibility summary:** Both options are technically compatible with existing code (same field type, same model structure). The difference is purely the default value. Option A (0.40) requires no changes whatsoever. Option B (0.50) would require updating the default value and potentially migrating existing portfolio data if the system is already running with allocations.

### 1.7 Recommended Decision

**Option A — 0.40 (40%)**

**Reasons:**
1. **Aligns with DM-08 ACCEPT** — already documented and approved in Phase B architecture
2. **No implementation required** — current code already defaults to 0.40
3. **Stronger diversification** — core Principle of Phase B design
4. **Zero migration risk** — existing data already uses 0.40 default
5. **Operational simplicity** — no need to change defaults or migrate data
6. **Security best practice** — conservative allocation prevents concentration risk

**Technical recommendation:** Retain `const_weight_max = 0.40` as default in the Portfolio model. No code changes needed. Document in B1 implementation that 0.40 is the confirmed value.

### 1.8 Whether the Decision Requires Explicit Operator Approval

**YES — B1-OD-1 requires explicit operator approval.**

This decision is classified as CONDITIONAL in the Phase B architecture decision record. The B1 workstream should not begin until the operator resolves this decision.

**Resolution required:** Operator must confirm Option A (0.40) or provide written justification for a different choice.

**If not resolved:** B1 implementation is blocked; workstream scope cannot be finalized.

---

## 2. Other B1 Conditional Decisions (Informational)

For completeness, the other CONDITIONAL decisions that will affect subsequent workstreams are documented here. B1-OD-1 is the only one directly affecting B1 scope.

| Decision ID | Title | Options | Status for B1 |
|---|---|---|---|
| **B2-OD-2** | Whether to create separate `StrategyVersion` model | Keep in BacktestResult (current), separate model | Does not affect B1 directly; B1 proposes new StrategyVersion model structure |
| **B3-OD-3** | `evaluate_portfolio_dsr()` threshold adjustment policy | Fixed 0.9500 vs per-portfolio configurable | B1 design uses fixed 0.9500 (P13 integrity); policy resolved in B3 |
| **B4-OD-4** | Portfolio `min_strategies` minimum | 2, 3, other | B1 designs with min_strategies=2 (per DM-11 ACCEPT); resolved in B4 |
| **B5-OD-5** | Statistical validation depth | Level 3 metrics only vs add Level 4 governance | B1 uses Level 3 metrics only (per design); resolved in B5 |
| **B6-OD-6** | API versioning strategy | Versioned API (v1/, v2/) vs unversioned with deprecation | B1 service design uses unversioned with deprecation optional; resolved in B6 |
| **B7-OD-7** | QA sign-off criteria threshold | 80% coverage vs 90% vs 100% pass | B1 test matrix designed for 90% coverage, no critical regressions; resolved in B7 |

**Note:** These are informational only. B1-OD-1 is the only decision that must be resolved before B1 starts. The others are resolved in their respective workstreams per the roadmap.

---

## 3. Proposed B1 Implementation Boundaries

### 3.1 What B1 DOES Address

| Boundary | Scope |
|---|---|
| Strategy version creation | ✓ Create StrategyVersion model; version numbering; config snapshots |
| Lifecycle state machine | ✓ DRAFT → PASSED → ACTIVE → ARCHIVED; valid/invalid transitions; preconditions |
| Quantitative gate integration | ✓ effective_dsr() fail-closed; trials=776; min_deflated_sharpe=0.9500; gate fail-closed |
| Backtest traceability | ✓ version FK on BacktestResult; config_snapshot; DSR evidence per version |
| Audit trail | ✓ Audit record on every state transition; who, what, when |
| Model reuse | ✓ BacktestResult.version (DM-01), BacktestResult.validation_status (DM-02), Strategy model |
| P13 invariants | ✓ TRIALS_MULTIPLICITY=776 unchanged; min_deflated_sharpe=0.9500 unchanged; effective_dsr() fail-closed; LIVE prohibition; scheduler inactivity |

### 3.2 What B1 DOES NOT Address (Excluded)

| Boundary | Reason (excluded) |
|---|---|
| LIVE trading activation | DM-15 ACCEPT — LIVE prohibited per plan.md; separate executive decision required |
| Scheduler activation | DM-14 ACCEPT — S4.5-S4.7.6-C not complete; risks safety violations |
| DSR threshold changes | DM-03 ACCEPT — min_deflated_sharpe=0.9500 immutable P13 constraint |
| TRIALS_MULTIPLICITY changes | DM-04 ACCEPT — 776 core P13 parameter; changing breaks gate mathematics |
| effective_dsr() logic modification | DM-16 ACCEPT — fail-closed behavior; any change undermines P13 safety |
| Production database migration with data loss | Zero data loss guarantee; all new fields null=True or fresh tables |
| Git state normalization | Dirty working tree preserved; no changes to core P13-verified files |
| Code modifications beyond B1 scope | Read-only proposal; no production changes |
| Test modifications | Existing 346 test suites must continue to pass unchanged |
| Unapproved production operations | No strategies activated; no orders placed; no LIVE mode |

---

## 4. G1 Acceptance Checklist (For Operator Review)

| # | Criterion | Operator Decision Required | Status |
|---|---|---|---|
| G1.1 | const_weight_max = 0.40 confirmed | **B1-OD-1** — confirm 0.40 or provide alternative | [Pending] |
| G1.2 | StrategyVersion model structure approved | Design review; model fields and relationships | [Pending B1-OD-1] |
| G1.3 | Lifecycle state machine validated | DRAFT→PASSED→ACTIVE→ARCHIVED transitions; invalid transitions rejected | [Pending] |
| G1.4 | DSR gate integration confirmed | effective_dsr() with trials=776; score≥0.9500 → PASSED; None → FAILED | [Confirmed — P13 invariants] |
| G1.5 | Backtest-version traceability verified | version FK on BacktestResult; config_snapshot retrievable | [Design confirmed] |
| G1.6 | Audit trail on every transition | Append-only records; who/what/when captured | [DM-17 ACCEPT — confirmed] |
| G1.7 | P13 invariants preserved | TRIALS_MULTIPLICITY=776; min_deflated_sharpe=0.9500; effective_dsr() fail-closed; LIVE prohibition; scheduler inactive | [Confirmed — all verified] |
| G1.8 | Test matrix covers critical paths | At least 1 test per mandatory G1 criterion; 346/346 suites still pass | [Design proposed] |

**Operator must sign off on each criterion before B1 implementation begins.**

---

## 5. Approval Section

**By signing below, the operator confirms:**

- [ ] G0 Architecture Approval verdict of PASS is accepted (independent review completed 2026-12-26)
- [ ] **B1-OD-1 const_weight_max final value resolved:** Option A (0.40) / Option B (0.50) / Other: ________________
- [ ] 18 ACCEPT decisions form the immutable foundation of Phase B design
- [ ] 7 CONDITIONAL decisions will be resolved during respective workstreams B1-B7
- [ ] All critical safety boundaries (immutable constraints) will not be modified
- [ ] B1 implementation boundaries respected (see Section 3.2 — Exclusions)
- [ ] P13 invariants remain preserved in the design (TRIALS_MULTIPLICITY=776, min_deflated_sharpe=0.9500, effective_dsr() fail-closed, LIVE prohibition, scheduler inactivity)
- [ ] No LIVE trading or scheduler activation is required for B1
- [ ] No unapproved production operation occurs during B1 implementation
- [ ] G1 acceptance criteria (Section 4) are understood and will be tested
- [ ] Operator acknowledges CONDITIONAL decisions are not G0 blockers but must be resolved before corresponding workstream completion

**Operator:** ________________________  
**Date:** ________________________  
**Verdict:** ________________________ (PASS / CONDITIONAL PASS / FAIL)

**Next:** Upon signed operator approval, proceed to B1 implementation per the roadmap with G1-G6 gates. Until then, B1 implementation is UNAUTHORIZED.

---

## 6. Document History

| Date | Version | Description | Author |
|---|---|---|---|
| 2026-12-26 | 0.1 | Initial creation — B1-OD-1 decision and boundaries | Senior Django Architect |
| 2026-12-26 | 0.2 | Added G0 sign-off status; explicit UNAUTHORIZED warning | Independent G0 Reviewer |

**Previous version:** N/A (initial)

**Dependencies:** 
- `nautilus-phase-b-g0-independent-review.md` — Independent G0 review (PASS)
- `nautilus-phase-b-g0-operator-decision-sheet.md` — G0 operator decision sheet (unsigned)
- `nautilus-phase-b-architecture-decisions.md` — Phase B architecture decision record
- `docs/superpowers/specs/nautilus-phase-b-b1-implementation-proposal.md` — This proposal (to be created)

**Important:** Do not implement B1 until operator sign-off is complete. This document is read-only preparation.