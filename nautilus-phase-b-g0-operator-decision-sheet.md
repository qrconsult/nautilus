# NAUTILUS — PHASE B: Operator Decision Sheet — G0 Architecture Approval

**Decision Date:** 2026-12-26  
**Gate:** G0 — Architecture Approval  
**Operator:** [Operator Name/ID]  
**Status:** PENDING OPERATOR RESOLUTION  

---

## 1. Decision Summary

| Classification | Count | Description |
|---|---|---|
| **ACCEPT** | 18 | Immutable foundation of Phase B design |
| **CONDITIONAL** | 7 | Open decisions requiring operator resolution during implementation |
| **REJECTED** | 0 | None |

**Verdict:** PASS (independent G0 review completed)  
**Next Step:** Operator resolves 7 CONDITIONAL decisions during workstream implementation

---

## 2. ACCEPT Decisions — Confirmed and Irreversible (No Operator Action Required)

These 18 decisions form the immutable foundation of Phase B. No ACCEPT decision can be overridden without executive sign-off.

| Decision ID | Title | Classification | Operator Action |
|---|---|---|---|
| DM-01 | Add `version` FK to BacktestResult | ACCEPT | Confirmed — proceed with implementation |
| DM-02 | Add `validation_status` to BacktestResult | ACCEPT | Confirmed — proceed with implementation |
| DM-03 | Keep `min_deflated_sharpe = 0.9500` | ACCEPT | Confirmed — immutable P13 constraint |
| DM-04 | Keep `TRIALS_MULTIPLICITY = 776` | ACCEPT | Confirmed — immutable P13 parameter |
| DM-05 | Create `Portfolio` model (new) | ACCEPT | Confirmed — new model, zero existing data impact |
| DM-06 | Create `PortfolioMembership` model (new) | ACCEPT | Confirmed — links strategies/versions to portfolios |
| DM-07 | Add `validation_evidence` JSONField to BacktestResult | ACCEPT | Confirmed — flexible schema, backward compatible |
| DM-08 | const_weight_max default = 0.40 (40%) | ACCEPT | Confirmed — configurable via Portfolio model |
| DM-09 | const_weight_min default = 0.05 (5%) | ACCEPT | Confirmed — configurable via Portfolio model |
| DM-10 | correlation_threshold default = 0.70 (70%) | ACCEPT | Confirmed — standard diversification threshold |
| DM-11 | min_strategies default = 2 | ACCEPT | Confirmed — diversification baseline |
| DM-13 | max_strategies default = 6 | ACCEPT | Confirmed — matches current strategy count |
| DM-14 | No scheduler activation in Phase B | ACCEPT | Confirmed — scheduler inactive per DM-14 |
| DM-15 | LIVE mode remains prohibited | ACCEPT | Confirmed — MANUAL/PAPER mode only per plan.md |
| DM-16 | effective_dsr() fail-closed unchanged | ACCEPT | Confirmed — core safety gate, do not modify |
| DM-17 | Audit trail on every state transition | ACCEPT | Confirmed — governance requirement |
| DM-18 | Strategy version independence from effective_dsr() checks | ACCEPT | Confirmed — check trials=776 only; versions for tracking |

**Operator Determination:** NONE — All ACCEPT decisions are confirmed and irrevocable without executive sign-off.

---

## 3. CONDITIONAL Decisions — Require Operator Resolution

These 7 decisions are classified as CONDITIONAL. They require operator determination during implementation workstreams B1-B7. Resolving them is necessary before corresponding workstream completion, but they do not block G0 architecture approval.

| Decision ID | Title | Options / Choices | Recommended / Default | Operator Action Required |
|---|---|---|---|---|
| **B1-OD-1** | `const_weight_max` final value after feedback | 0.40 (40%), 0.50 (50%), other | 0.40 — prevents dominance | Resolve during B1 implementation. Choose final value. |
| **B2-OD-2** | Whether to create separate `StrategyVersion` model | Keep in BacktestResult (current), separate model | Keep in BacktestResult (current) per DM-07 | Resolve during B2 implementation. Decide on model structure. |
| **B3-OD-3** | `evaluate_portfolio_dsr()` threshold adjustment policy | Fixed 0.9500 vs per-portfolio configurable | Fixed 0.9500 — P13 integrity | Resolve during B3 implementation. Set threshold policy. |
| **B4-OD-4** | Portfolio `min_strategies` minimum | 2, 3, other | 2 — diversification baseline | Resolve during B4 implementation. Set minimum strategy count. |
| **B5-OD-5** | Statistical validation depth | Level 3 metrics only vs add Level 4 governance | Level 3 metrics only (Level 4 optional) | Resolve during B5 implementation. Determine validation depth. |
| **B6-OD-6** | API versioning strategy | Versioned API (v1/, v2/) vs unversioned with deprecation | Unversioned with deprecation — optional API | Resolve during B6 implementation. Choose API versioning strategy. |
| **B7-OD-7** | QA sign-off criteria threshold | 80% coverage vs 90% vs 100% pass | 90% coverage, no critical regressions ✅ | Resolve before B7 start. Set QA sign-off criteria. |

**Operator Determination Required:** All 7 CONDITIONAL decisions must be resolved by the operator during implementation.

---

## 4. Decision Classification Matrix

| Classification | Description | Example |
|---|---|---|
| **ACCEPT** | Recommended; proceed with implementation | DM-01 through DM-18 — all accepted decisions |
| **CONDITIONAL** | Proceed pending operator resolution of open decision | B1-OD-1 through B7-OD-7 — open decisions |
| **DEFER** | Not needed at this phase; implement in future phase | Deferred StrategyVersion separate model |
| **REJECT** | Not recommended; avoided | None in current set — all decisions have acceptable rationale |

**Summary:** 18 ACCEPT decisions form the foundation of Phase B design. 7 CONDITIONAL open decisions require operator resolution during implementation. 0 REJECTED decisions.

---

## 5. G0 Verdict and Gates

| Gate | Status | Criterion |
|---|---|---|
| **G0 — Architecture Approval** | **PASS** | Independent review completed; 18 ACCEPT + 7 CONDITIONAL documented |
| **G1 — B1 Complete** | Pending | Strategy versioning & lifecycle operational (version FK, validation_status, transitions, audit trail) |
| **G2 — B2 Complete** | Pending | Portfolio construction engine operational (5 allocation methods, constraint validation) |
| **G3 — B3 Complete** | Pending | DSR & gate enhancement (evaluate_portfolio_dsr(), 3-level gate, fail-closed propagation) |
| **G4 — B4 Complete** | Pending | Walk-forward lifecycle operational (validation cycles, staleness, pilot windows) |
| **G5 — B5 Complete** | Pending | Governance & audit (append-only audit trail, approval governance, version consistency) |
| **G6 — B7 Complete** | Pending | QA sign-off (346/346 suites pass, ≥90% coverage, operator approval) |

**G0 Verdict:** PASS — Operator may now begin workstream implementation under the roadmap.

---

## 6. Critical Safety Boundaries (Immutable — No Operator Action on These)

These constraints must not be changed during or after operator resolution of CONDITIONAL decisions:

| Boundary | Status | Consequence of Violation |
|---|---|---|
| `TRIALS_MULTIPLICITY = 776` | Must NOT change | Breaks gate mathematics; all DSR gate checks fail |
| `min_deflated_sharpe = 0.9500` | Must NOT change | Weakens P13 gate integrity; empirical rate 1/1839 changes |
| `effective_dsr()` fail-closed | Must NOT modify | Allows gate evasion; undermines P13 safety |
| LIVE mode | MUST remain prohibited | Safety and governance violation per plan.md |
| Scheduler activation | MUST remain inactive | S4.5-S4.7.6-C not complete; safety violations risk |
| Zero data loss on rollback | Guaranteed | All new fields `null=True` or fresh tables |
| No new mathematics without verification | Guaranteed | All procedures reuse existing verified calculations |

**Operator Must Not** modify any of the above immutable boundaries when resolving CONDITIONAL decisions.

---

## 7. Implementation Readiness

| Workstream | Status | Dependencies | Operator Decision Dependencies |
|---|---|---|---|
| **B1** | Ready to start | G0 PASS | B1-OD-1 (const_weight_max), B2-OD-2 (StrategyVersion structure) |
| **B2** | Ready to start | G0 PASS | B1-OD-1, B2-OD-2, B3-OD-3, B4-OD-4, B5-OD-5 |
| **B3** | Ready to start | G0 PASS | B3-OD-3 (threshold policy), B4-OD-4, B5-OD-5 |
| **B4** | Ready to start | G0 PASS | B4-OD-4 (min_strategies), B5-OD-5 |
| **B5** | Ready to start | G0 PASS | B5-OD-5 (validation depth), B6-OD-6, B7-OD-7 |
| **B6** | Ready to start | G0 PASS | B6-OD-6 (API versioning) |
| **B7** | Ready after B6 | B7.2 (346/346 pass), B7.3 (QA criteria) | B7-OD-7 (QA sign-off criteria) |

**All workstreams B1-B7 are READY TO START** after G0 operator sign-off. Each workstream has success criteria and dependencies documented.

---

## 8. Operator Sign-Off

**By signing below, the operator confirms:**

- [ ] G0 Architecture Approval verdict of PASS is accepted
- [ ] 18 ACCEPT decisions are confirmed as immutable foundation
- [ ] 7 CONDITIONAL decisions will be resolved during implementation workstreams B1-B7
- [ ] All critical safety boundaries (immutable constraints) will not be modified
- [ ] Phase B implementation can begin per roadmap with G1-G6 gates
- [ ] QA sign-off criteria (B7-OD-7) will be resolved before B7 start
- [ ] Operator acknowledges CONDITIONAL decisions are not G0 blockers but must be resolved before corresponding workstream completion

**Operator:** ________________________  
**Date:** ________________________  
**Verdict:** ________________________ (PASS / CONDITIONAL PASS / FAIL)

---

**Next:** Operator signs off on this decision sheet, then proceeds to G1 (B1 Complete — Strategy Versioning & Lifecycle operational). All 7 CONDITIONAL decisions will be resolved under operator guidance during workstream implementation.