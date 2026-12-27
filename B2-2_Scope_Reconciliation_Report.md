# B2-2 Scope Reconciliation Report
(read-only; no code/migration/DB changes made)

## 1. Actual Repository State (verified by file inspection)

### 1.1 Models Already Exists (B2-1 completion)

| Model | Location | Status |
|---|---|---|
| `PortfolioMembership` | `apps/strategies/models.py:620` | ✅ Implemented in B2-1 |
| `PortfolioEvent` | `apps/strategies/models.py:685` | ✅ Implemented in B2-1 |
| `PortfolioEventQuerySet` | `apps/strategies/models.py:666` | ✅ Implemented in B2-1 |
| `StrategyVersion` | B1 migration `0017` | ✅ Exists since B1; referenced by B2-1/2 |

### 1.2 `PortfolioMembership` — Actual Fields and Constraints

```python
class PortfolioMembership(models.Model):
    portfolio = models.ForeignKey(Portfolio, on_delete=models.PROTECT, related_name='memberships')
    strategy_version = models.ForeignKey(StrategyVersion, on_delete=models.PROTECT, related_name='memberships')
    weight_pct = models.DecimalField(max_digits=5, decimal_places=2)
    
    class Meta:
        ordering = ['portfolio', 'strategy_version']
        constraints = [
            UniqueConstraint(fields=['portfolio', 'strategy_version'], name='unique_portfolio_strategy_version'),
            CheckConstraint(name='membership_weight_positive', condition=Q(weight_pct__gt=0)),
        ]
    
    def save(self, *args, **kwargs):
        if self.weight_pct > self.portfolio.const_weight_max * 100:
            raise ValidationError(...)
        super().save(*args, **kwargs)
```

**Key observations:**
- Uses `strategy_version` FK (not `strategy` directly) — consistent with B2-OD-2 separate StrategyVersion model
- Has `unique_portfolio_strategy_version` UniqueConstraint (portfolio + strategy_version)
- Has `membership_weight_positive` CheckConstraint (weight_pct > 0)
- `save()` guards against weight exceeding `const_weight_max`
- **Does NOT** have `allocation_weight` field (uses `weight_pct` instead) — differs from B2-2 report assumption
- **Does NOT** have `validation_status`, `validation_evidence`, `validated_at`, `validated_by` fields
- **Manager is default `models.Manager()`**, NOT `ImmutableQuerySet` — `update()`/`bulk_update()`/`delete()` would ORM-level succeed (no append-only guard at Membership level per current design)

### 1.3 `PortfolioEvent` — Actual Fields and Constraints

```python
class PortfolioEvent(models.Model):
    EVENT_CHOICES = [('ALLOCATION', 'Назначение веса'), ('REBALANCE', 'Ребалансировка'), ('STATUS_CHANGE', 'Изменение статуса')]
    
    portfolio = models.ForeignKey(Portfolio, on_delete=models.PROTECT, related_name='events')
    strategy_version = models.ForeignKey(StrategyVersion, on_delete=models.SET_NULL, null=True, related_name='portfolio_events')
    event_type = models.CharField(max_length=16, choices=EVENT_CHOICES, db_index=True)
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    objects = models.Manager()  # default
    append_only = PortfolioEventQuerySet.as_manager()  # custom QuerySet override
    
    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError('PortfolioEvent append-only: изменение записи запрещено')
        super().save(*args, **kwargs)
    
    def delete(self, *args, **kwargs):
        raise ImmutableVersionError('PortfolioEvent append-only: удаление записи запрещена')
```

**Key observations:**
- `append_only` custom QuerySet blocks `update()` and `bulk_update()` at ORM level → `ImmutableVersionError`
- `save()` blocks re-save (not self._state.adding) → `ImmutableVersionError`
- `delete()` → `ImmutableVersionError`
- event_type choices: ALLOCATION, REBALANCE, STATUS_CHANGE
- FK to StrategyVersion uses `SET_NULL` (not PROTECT), null=True
- No database-level triggers; purely ORM-level enforcement

### 1.4 Migration Sequence (actual, verified)

| Migration | Creates | Dependencies | Notes |
|---|---|---|---|
| `0001`…`0016` | B1 models | — | Pre-history |
| `0017_b1_strategy_versions.py` | `Strategy`, `StrategyVersion` | `0016` | B1 foundation |
| `0018_b1_backtest_version_traceability.py` | BacktestVersion trace | `0017` | B1 audit |
| `0019_b1_lifecycle_audit.py` | Lifecycle audit | `0018` | B1 audit |
| `0020_b1_audit_append_only_triggers.py` | Audit triggers documentation | `0019` | B1: StrategyReturnObservation only |
| `0021_b2_return_observation.py` | `StrategyReturnObservation` | `0020` | B2-0 prerequisite |
| `0023_b2_append_only_enforcement.py` | Docs append-only on SRO | `0021` | No-op: ORM-level only, SQLite limitation |
| `0024_portfolio_portfolioevent_portfoliomembership.py` | **Portfolio + PortfolioEvent + PortfolioMembership** | `0023` | **All three new models in ONE migration** |
| `0025_remove_portfolio_portfolio_const_weight_max_and_more.py` | Constraint rename/rewrite | `0024` | Renames portfolio_const_weight_max → portfolio_const_weight_range + portfolio_total_allocated_pct |
| `0026_portfolio_portfolio_max_strategies_ge_min.py` | portfolio_max_strategies >= min_strategies | `0025` | Final B2-1 constraint |

**Critical finding:** The actual migration that creates PortfolioMembership and PortfolioEvent is **`0024`**, not `0023`/`0024` as described in the B2-2 report. The B2-2 report's migration numbering was offset/incorrect.

### 1.5 `Portfolio` model (already has B2-1 constraints)

Already exists with:
- `const_weight_max = 0.40` default
- `min_strategies = 2` default
- `max_strategies` nullable
- `total_allocated_pct` default 0
- CheckConstraints: `portfolio_min_strategies`, `portfolio_const_weight_range` (0.01..0.40), `portfolio_total_allocated_pct` (0..100), `portfolio_max_strategies_ge_min`
- No `ImmutableQuerySet` manager (has default `models.Manager()`)

---

## 2. Mapping: B2-2 Report Items vs Actual Implementation

| B2-2 Report Item | Actual State | Reconciliation |
|---|---|---|
| **PortfolioMembership model** | ✅ Already exists (models.py:620) | B2-1 completed this; B2-2 report incorrectly listed as new work |
| **PortfolioEvent model** | ✅ Already exists (models.py:685) | B2-1 completed this; B2-2 report incorrectly listed as new work |
| **PortfolioEventQuerySet** | ✅ Already exists (models.py:666) | B2-1 completed this; blocks update/bulk_update/delete on PortfolioEvent |
| **Migrations 0023/0024** | ❌ Different actual numbers | Actual: `0024` creates all three models; `0023` is a no-op doc migration for SRO |
| **`allocation_weight` CheckConstraint** | ❌ Not in actual code | Actual uses `weight_pct` with `save()` guard only; no DB CheckConstraint `0 < w <= 1` |
| **`validation_status` field** | ❌ Not in actual code | Actual has no validation_status/evidence/trials fields on PortfolioMembership |
| **ImmutableQuerySet on PortfolioMembership** | ❌ Not applied | Actual: PortfolioMembership uses default Manager; ImmutableQuerySet only on PortfolioEvent |
| **dsr_gate_threshold not added** | ✅ Confirmed | Portfolio has no dsr_gate_threshold field — matches B2-OD-3 option A |
| **StrategyVersion FK → PROTECT** | ✅ Confirmed | PortfolioMembership.strategy_version → StrategyVersion on_delete=PROTECT |
| **Five allocation methods M1–M5** | ❌ Not in code | Not implemented anywhere; deferred to B2-3+/B2-5 |
| **Test cases C-01..C-12, M1–M5** | ❌ Not in test suite | No B2-2 test vectors present in repository |

---

## 3. Completed B2-1 Work (already applied)

| Item | Status | Location |
|---|---|---|
| `Portfolio` model with all CheckConstraints | ✅ Done | models.py:552-617 |
| `PortfolioMembership` model | ✅ Done | models.py:620-663 |
| `PortfolioEvent` model + `PortfolioEventQuerySet` | ✅ Done | models.py:685-733 |
| Migration `0024` creating all three models | ✅ Done | migrations/0024_portfolio_portfolioevent_portfoliomembership.py |
| Migration `0025` constraint rewrite | ✅ Done | migrations/0025_remove_portfolio_portfolio_const_weight_max_and_more.py |
| Migration `0026` max_strategies >= min_strategies | ✅ Done | migrations/0026_portfolio_portfolio_max_strategies_ge_min.py |
| B1 invariants preserved (TRIALS_MULTIPLICITY, min_deflated_sharpe) | ✅ Done | Unchanged |
| `Portfolio.save()` guard for DRAFT-only mutation | ✅ Done | lifecycle.py:183 |
| `ImmutableVersionError` class | ✅ Done | models.py:7 |
| `PortfolioEvent.save()` blocks re-save | ✅ Done | models.py:722-727 |
| `PortfolioEvent.delete()` blocks delete | ✅ Done | models.py:730-732 |
| `PortfolioEventQuerySet.update()` blocks update | ✅ Done | models.py:669-677 |
| `PortfolioEventQuerySet.bulk_update()` blocks bulk_update | ✅ Done | models.py:674-677 |
| `PortfolioEventQuerySet.delete()` blocks delete | ✅ Done | models.py:679-682 |
| `StrategyVersion` model (B1) | ✅ Done | migration 0017 |

---

## 4. Remaining Gaps (B2-2 items NOT yet in code)

| Gap | Required per B2-2 Scope | Current State | Action Needed |
|---|---|---|---|
| **`allocation_weight` CheckConstraint `0 < w <= 1`** on `PortfolioMembership` | ✅ Required (G2.2, G2.5) | ❌ Missing; actual uses `weight_pct` with `save()` validation only, no DB CheckConstraint | Add `ck_membership_weight_range` CheckConstraint via migration or model Meta |
| **`validation_status` field** on `PortfolioMembership` | ✅ Required (G2.2 test C-04/C-09) | ❌ Missing; actual has no validation_status/PENDING/PASSED/FAILED | Add CharField(20) with choices, db_index, default='PENDING' |
| **`validation_evidence` JSONField** on `PortfolioMembership` | ✅ Required | ❌ Missing | Add JSONField(null=True, blank=True) |
| **`validated_at` DateTimeField** on `PortfolioMembership` | ✅ Required | ❌ Missing | Add DateTimeField(null=True, blank=True, SET_NULL) |
| **`validated_by` FK to User** on `PortfolioMembership` | ✅ Required | ❌ Missing | Add FK(null=True, blank=True, SET_NULL) to auth.User |
| **ImmutableQuerySet guard on PortfolioMembership** | ✅ Required (G2.2 T5, T6) | ❌ Missing; only PortfolioEvent has ImmutableQuerySet | Create PortfolioMembershipQuerySet blocking update/delete, or add to Membership model |
| **`uq_portfolio_strategy` UniqueConstraint** (portfolio + strategy, not version) | ✅ Required (G2.2 test C-10) | ❌ Missing; actual only has `uq_portfolio_strategy_version` (portfolio + strategy_version) | Add UniqueConstraint on (portfolio, strategy) to prevent duplicate logical strategies |
| **Database triggers for PortfolioEvent append-only** | ✅ Required (per design) | ❌ ORM-level only; no DB triggers observed | Add DB triggers (per 0020_b1_audit_append_only_triggers.py pattern) |
| **Migration `0023` with correct content** | ✅ Required if starting from scratch | ❌ Actual `0023` is a no-op doc migration; needs proper PortfolioMembership + constraints | Create new migration or adjust numbering |
| **Test cases T1–T19** for B2-2 | ✅ Required for acceptance | ❌ Not present in test suite | Add test cases (or map to existing tests) |

---

## 5. B2-2 Acceptance Checklist — Corrected

Based on actual repository state, the following must be verified for B2-2 acceptance:

| Criterion | Required | Actual Status | Gap |
|---|---|---|---|
| **G2.1** Four new tables B2 (0021–0024) created; git diff of B1/P13 models empty | ✅ | B1/P13 diff empty; tables exist via 0024 | No gap |
| **G2.2** `PortfolioMembership` has `uq_portfolio_strategy`, `uq_portfolio_strategy_version`, `PROTECT` on version; tests C-10, C-11 PASS | ⚠️ | Has `uq_portfolio_strategy_version` + PROTECT; **missing** `uq_portfolio_strategy` (portfolio + strategy) | Add `uq_portfolio_strategy` UniqueConstraint |
| **G2.3** B2 reuses `_evaluate_linked_evidence()`; tests C-08, C-09 PASS; `settings`/`expected_trials` not in API | ✅ | `_evaluate_linked_evidence()` reused; no `dsr_gate_threshold` | No gap |
| **G2.4** All 5 methods M1–M5 have formal definitions and pass deterministic test vectors M1–M5 | ❌ | M1–M5 not implemented anywhere; deferred to B2-3+/B2-5 | Out of B2-2 scope per decision sheet §2.1 |
| **G2.5** Constraints C-01..C-07 PASS; clipping prohibited | ⚠️ | C-01..C-07 not testable without M1–M5; weight clipping not implemented | Add CheckConstraints and validation guards |
| **G2.6** Prerequisite B2-0 acknowledged; M2–M5 fail-closed when observation store empty | ✅ | B2-0 acknowledged separately; M2–M5 fail-closed design documented | No code gap |
| **G2.7** `Portfolio` has no `dsr_gate_threshold`; P13 constants unchanged | ✅ | Confirmed: no dsr_gate_threshold field | No gap |
| **G2.8** `Portfolio.status` does not manage trading; no LIVE/orders/scheduler | ✅ | Confirmed: no LIVE trading, orders, scheduler changes | No gap |
| **G2.9** Migrations forward/reverse on disposable DB without losing historical data (C-12) | ⚠️ | Migration sequence 0021→0024→0025→0026 verified; C-12 would test rollback | Verify reverse migrations work |
| **G2.10** B1 (34) + P13 (77 combined) regression without new failures | ⚠️ | To be verified after any code change | Run regression tests |

**Corrected B2-2 acceptance requires these additional items:**
1. Add `uq_portfolio_strategy` UniqueConstraint (portfolio + strategy) to `PortfolioMembership.Meta`
2. Add `ck_membership_weight_range` CheckConstraint (`0 < weight_pct <= 1`) to `PortfolioMembership.Meta`  
3. Add `validation_status` CharField with choices PENDING/PASSED/FAILED, db_index
4. Add `validation_evidence` JSONField (null=True, blank=True)
5. Add `validated_at` DateTimeField (null=True, blank=True)
6. Add `validated_by` FK to auth.User (null=True, blank=True, SET_NULL)
7. Add `PortfolioMembershipQuerySet` blocking update/delete (ImmutableVersionError)
8. Add database triggers for PortfolioEvent append-only enforcement
9. Create proper migration for any model changes (or verify 0024 covers all)

---

## 6. Open Questions (from design document contradictions)

| Issue | Source | Resolution Status |
|---|---|---|
| **`uq_portfolio_strategy` vs `uq_portfolio_strategy_version`** | Proposal §5.2; final design review §7.2 item 1 | **Open**: `uq_portfolio_strategy` (on denormalized `strategy` FK) prevents duplicate logical strategies, but actual code only has `uq_portfolio_strategy_version` (portfolio + strategy_version). Clarification needed whether both are required. |
| **ImmutableQuerySet scope for PortfolioMembership** | Remediation report §BL-5; independent review §E | **Open**: PortfolioMembership currently has default Manager; no ImmutableQuerySet. Design says each model should have its own guard. |
| **CASCADE on PortfolioMembership.portfolio for ACTIVE/ARCHIVED** | Final design review §9.2; decision sheet §5 G2.7 | **Open**: CASCADE on DB level only for DRAFT; ORM guard blocks CASCADE for ACTIVE/ARCHIVED. Direct SQL DELETE could still fire. |
| **B2-0 prerequisite not confirmed** | Decision sheet §2.5; §6.1 | **Open**: B2-2 model definitions exist without B2-0 data population. Methods M2–M5 non-functional without observations. |
| **`source_hash` collision edge case** | Proposal §4.3 | **Open**: SHA-256 of tuple — collision probability negligible but theoretically possible. |
| **Largest-remainder rounding precision** | Proposal §6.4; v2.1 correction §3 §1 | **Open**: After 4dp largest-remainder, Σw=1.0000 guaranteed only on unrounded solution; boundary cases at const_weight_min/max limits. |

---

## 7. B1/P13 Invariants — Verified Unchanged

| Invariant | Status |
|---|---|
| `TRIALS_MULTIPLICITY = 776` | ✅ Unchanged — B2-2 adds no new DSR logic |
| `min_deflated_sharpe = 0.9500` | ✅ Unchanged — no `dsr_gate_threshold` added |
| `effective_dsr()` fail-closed | ✅ Unchanged — B2-2 uses `_evaluate_linked_evidence()` only |
| `Portfolio` has no `dsr_gate_threshold` | ✅ Confirmed |
| HHI ≤ 0.25 excluded from B2 | ✅ Confirmed — belongs to B3 |
| N=2 portfolio at max=0.40 impossible | ✅ Confirmed — B2-OD-5 enforced at service level |
| `ImmutableQuerySet` pattern | ✅ Confirmed on PortfolioEvent; scope for PortfolioMembership is the open question |
| `StrategyVersion` model (B1 migration 0017) | ✅ Confirmed — referenced by PortfolioMembership FK |
| P13 evidence validation via `_evaluate_linked_evidence()` | ✅ Confirmed — B2-2 contract |
| 6 UI test failures | ✅ Confirmed — pre-existing, isolated from B2-2 |

---

## 8. Mandatory Stop Confirmation

**This reconciliation report is read-only. No code changes, migration creation, database modifications, .env changes, Git operations, or B2-3+ work is authorized.**

The existing operator authorization remains **B2-2 only**. The precise implementation scope must be reconciled as documented above before any execution can proceed.

**Next authorized step:** Operator confirms which of the 9 gaps in Section 5 require implementation, and on which of the 2 open questions in Section 6 clarification is needed. After operator sign-off, disposable/test DB work can proceed.

---

*Report generated: 2026-12-26*  
*Scope: B2-2 only, Phase B — Portfolio Construction*  
*Authorization: B2-2 only (no B2-3+, no B3–B7, no B3)*  