# M5-2B — Blocker Contract Operator Decisions

## Status

**OPERATOR DECISIONS RECORDED — IMPLEMENTATION NOT AUTHORIZED.**

This addendum records the operator's explicit decisions on O-01, O-02 and F-IMP-03.
It is a separate historical addendum; the mathematical specification, implementation
plan, blocker analysis and B2 operator decision record are not rewritten.

## References

- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-implementation-plan.md`
  — SHA-256 `ba306c4b74c6133ed78fa43084b1b7be1e293b44520884ec8465273ba01818f1`;
- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-implementation-blockers-resolution.md`
  — SHA-256 `8cda19da0a37e056c0b096431944a74c463c019d68fa8398f3e163427a348644`;
- `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md`
  — SHA-256 `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42`;
- `docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md`
  — SHA-256 `4cfe3bf8809585695edcf577167c1e1a220103410d614386df03ec8cc604c9bb`.

## Decision 1 — O-01 latest-window data contract — ACCEPT

**Operator decision:** accept the recommended data-contract clarification.

For each explicitly supplied StrategyVersion, apply `period='1h'` and the optional
`pair_id` filter first. Read at most 721 rows ordered by `timestamp DESC`. If a 721st
row exists and the 720th and 721st rows have the same timestamp, raise
`InvalidObservationError` instead of choosing among cutoff ties. Otherwise select the
latest 720 rows, or all rows when fewer than 720 exist, and perform the mandatory
distinct-pair and duplicate-timestamp validation before the exact UTC inner join.

No `id`/`pair_id` cutoff tie-break, random pair selection, `as-of`, migration or B2-0
change is introduced. Multiple pairs outside the selected window are not mixed into
the calculation. A stricter rule rejecting every multi-pair version history requires
a separate operator decision.

**Effect:** clarifies the data contract while preserving latest-window semantics and
the eight accepted mathematical decisions. It does not authorize implementation.

## Decision 2 — F-IMP-03 public M5 error contract — ACCEPT

**Operator decision:** accept `apps.strategies.portfolio_alloc.py` exceptions as the
canonical public M5 error contract.

The canonical types are `ConstraintViolationError`, `InsufficientOverlapError`,
`ZeroVarianceError` and `InvalidObservationError` from `portfolio_alloc.py`.
Ambiguous cutoff, multiple selected pairs, duplicate timestamps, NaN/Inf and singular
raw covariance use `InvalidObservationError`; insufficient overlap and zero variance
use their corresponding canonical types; constraint and convergence failures use
`ConstraintViolationError`.

Existing exception names, class identities and inheritance in `portfolio_alloc.py`
and `observation_windows.py` remain unchanged. M1–M4 and PortfolioService error
contracts are not changed. An optional M5-boundary translation from
`observation_windows.py` exceptions is only a compatibility fallback, with the original
exception preserved as its cause; it is not a reason to reuse an incompatible helper.

**Effect:** establishes one predictable public error contract without changing existing
contracts. It does not authorize implementation.

## Decision 3 — O-02 bounds and scope limitation — ACCEPT WITH STANDALONE ONLY LIMITATION

**Operator decision:** preserve standalone M5 mathematical bounds `[0.05, 0.40]`.
The permitted M5 computation scope is **standalone only**.

PortfolioService integration is **not authorized**. Reoptimization under
`portfolio.const_weight_max` or under `min(0.40, portfolio.const_weight_max)` is
**not authorized** and would change the mathematical optimization problem; it requires
a separate mathematical specification and operator decision.

No clipping, hidden normalization, weight redistribution or replacement of the
approved standalone result is permitted. Any future integration must remain a separate
operator decision and must not weaken `Portfolio.const_weight_max` or alter M1–M4.

**Effect:** fixes the scope boundary without changing the eight accepted mathematical
decisions. It does not authorize implementation or service integration.

## Boundaries and next decision

Acceptance of these three blocker-contract decisions is **not** authorization to
implement M5-2B. A separate explicit operator decision is required before any code or
test implementation.

B2-7 has not been started and G2 remains `NOT PASSED`. B1, P13, DSR, B2-0 and M1–M4
are not reopened by this addendum. No models, migrations, DB, `.env`, scheduler,
infrastructure, PAPER-1, Git or production operations are authorized.

**M5-2B BLOCKER CONTRACTS ACCEPTED — IMPLEMENTATION NOT AUTHORIZED**
