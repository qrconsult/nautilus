# M5-2B — Implementation blockers resolution

## 0. Status, sources and authorization boundary

**Status: ANALYSIS AND DOCUMENTATION ONLY — IMPLEMENTATION NOT AUTHORIZED.**

This document resolves the three open implementation-plan questions O-01, O-02 and
F-IMP-03 as recommendations. It does not implement M5, change the accepted
mathematics, change M1–M4, register M5 in `PortfolioService`, start B2-7, or change
G2.

Verified source documents:

| Document | SHA-256 |
|---|---|
| `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-implementation-plan.md` | `ba306c4b74c6133ed78fa43084b1b7be1e293b44520884ec8465273ba01818f1` |
| `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md` | `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42` |
| `docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md` | `4cfe3bf8809585695edcf577167c1e1a220103410d614386df03ec8cc604c9bb` |

Verified protected source hashes:

| Source | SHA-256 |
|---|---|
| `apps/strategies/portfolio_alloc.py` | `7e7c39a81ebb12d17b6940bcee3814e57c30dc1a78c60eb3a58440dcc368e2b4` |
| `apps/strategies/observation_windows.py` | `f853b57a31b61070475d07eb250a9367f2166ecda7893dbca17fb9bbe9a45d9c` |
| `apps/strategies/portfolio_service.py` | `7eacb153214238cd0a0406bd15b9a1b2ad65447c68ecb6d2251690d7a95c616e` |
| `apps/strategies/models.py` | `a80b4fbfad8cf88fc060f5bb57fd4ebca9f7cc4503fe85582c1bfb68520fe846` |

SpannerCG was used for code discovery. Targeted read/search fallback was used for
exact current working-tree source verification because some relevant files are
untracked or may be stale in the index. No tests, migrations, DB operations, Git
mutations, `.env`, scheduler or infrastructure changes were performed.

## 1. O-01 — Deterministic ordering for the latest 720 observations

### 1.1 Current state of the sources

- `apps/strategies/models.py:834-883` defines `StrategyReturnObservation` with
  `period='1h'`, UTC `timestamp`, `net_return`, `pair`, and the uniqueness constraint
  `(strategy_version, pair, timestamp, period)`. Thus a single pair/version/period
  cannot have two rows at the same timestamp through the normal DB constraint.
- `apps/strategies/portfolio_alloc.py:153-166` implements `aligned_return_series`.
  It filters by version and `period='1h'`, optionally by `pair_id`, orders only by
  `-timestamp`, slices to 720 rows, and returns `(timestamp, net_return)` pairs. It
  does not return `pair_id` and does not perform distinct-pair validation.
- `apps/strategies/portfolio_alloc.py:374-405` implements
  `aligned_observation_matrix` on top of that loader. It detects duplicate timestamps
  within a selected series, but it cannot detect multiple distinct pairs when their
  timestamp sets are disjoint.
- `apps/strategies/observation_windows.py:50-70` has a pair-specific fetch with an
  explicit timestamp range. `compute_series_for_strategy_pair` at lines 114-165 uses
  `datetime.now(timezone.utc)` and a calendar-day window. It is not suitable unchanged
  for M5 latest-720/no-as-of semantics.
- The accepted specification requires a per-version latest-720 window before the
  exact UTC inner join, followed by mandatory distinct-pair validation. It does not
  define how to choose among rows tied at the 720/721 cutoff.

### 1.2 Found problem

With more than 720 rows and no `pair_id`, timestamp-only ordering can leave the
720th and 721st rows at the same timestamp. Selecting 720 rows then requires an
unspecified choice among tied rows. Because the uniqueness constraint is per pair,
those tied rows can belong to different pairs. Different database row order can
therefore produce different selected pair sets, different join inputs, or different
errors.

Checking only duplicate timestamps inside the selected series is insufficient:
multiple pairs with disjoint timestamps can produce a valid-looking series containing
more than one pair, and multiple pairs can also appear without duplicate timestamps.
A secondary key such as `id` or `pair_id` would make the query repeatable but would
silently choose a pair/row at the cutoff, which is not an approved semantic rule.

### 1.3 Recommended solution

Use a **cutoff-ambiguity fail-closed rule**, not a pair-selection tie-break.

For each explicitly supplied `StrategyVersion`:

1. Apply `period='1h'` and the optional `pair_id` filter first, as required by the
   accepted per-version window semantics.
2. Read at most **721** rows ordered by `timestamp DESC`. Do not use `id`, `pair_id`,
   insertion order, or any other secondary key to choose rows at the cutoff.
3. If a 721st row exists and the timestamps of the 720th and 721st rows are equal,
   raise `InvalidObservationError` before selecting a window. Suggested stable
   diagnostic content: `M5 ambiguous latest-720 cutoff`, the strategy key/version,
   and the cutoff UTC timestamp. This is the only case where the 720-row set is not
   uniquely determined by timestamp ordering.
4. Otherwise select the first 720 rows, or all rows when fewer than 720 exist, and
   reverse them to ascending timestamp order for the exact UTC inner join. Ties wholly
   inside the selected set do not change the set; duplicate timestamps are rejected by
   the following validation.
5. Validate the selected rows before joining:
   - more than one distinct `pair_id` → `InvalidObservationError`, even when timestamp
     sets are disjoint;
   - duplicate timestamps within one selected version series →
     `InvalidObservationError`;
   - zero rows → the subsequent join/overlap check produces
     `InsufficientOverlapError`;
   - exactly one distinct pair and no duplicate timestamps → proceed.
6. Only after this validation perform the exact UTC inner join across participants and
   enforce `T >= 30` common observations.

This rule does not randomly or arbitrarily choose a pair. If the selected window
contains multiple pairs, it fails closed. If other pairs exist only outside the
selected latest-720 window, they are not mixed into the calculation; this preserves
the approved **after-window** distinct-pair semantics. If the operator instead wants
any multi-pair version history to be rejected even when only one pair occurs in the
selected window, that is a stricter alternative requiring a separate explicit
decision.

When `pair_id` is supplied, filtering happens before window selection and there is no
fallback to another pair if that pair has insufficient data. The same cutoff and
validation checks remain defensive.

No migration, B2-0 model change, `as-of` parameter, system-time lookup, or change to
`LOOKBACK_BARS=720` is needed.

### 1.4 Considered alternatives

| Alternative | Assessment |
|---|---|
| Reject every version having multiple pairs anywhere in its 1h history when `pair_id` is absent | Simple and conservative, but stricter than the accepted after-window rule; it can reject a version whose selected window unambiguously contains one pair. Requires an explicit contract change. |
| Order by `(timestamp, pair_id, id)` and take 720 rows | Deterministic at the database level, but silently chooses among cutoff ties and can hide the ambiguity. Not recommended. |
| Choose the pair with the most observations or best overlap | Changes latest-window semantics and introduces an undocumented pair-selection objective. Rejected. |
| Select pair-level windows and then join | Can mix pairs or change the per-version window contract. Rejected unless separately specified. |
| **Recommended cutoff-tie failure plus post-window distinct-pair validation** | Preserves latest-720 semantics, avoids arbitrary pair selection, requires no schema change, and fails closed precisely where selection is ambiguous. |

### 1.5 Impact on the eight accepted decisions

- Decision 5 (latest-window semantics) is preserved: the selected window is still the
  latest 720 available rows per version, without `as-of`.
- Decision 7 (distinct-pair validation) is preserved and made effective by retaining
  `pair_id` internally and validating after window selection.
- Decision 2 (deterministic arithmetic/comparisons) is supported by removing DB
  row-order dependence; its arithmetic contract is unchanged.
- Decisions 1, 3, 4, 6 and 8 are unaffected. No objective, regularization,
  control point, documentation note, or M2–M4 convention is changed.

### 1.6 Additional operator authorization

The recommended rule is a data-contract clarification, not a new mathematical
objective. Operator confirmation of this clarification is required before implementing
the M5 DB loader. Any stricter multi-pair rejection rule, any secondary-key cutoff
choice, or any change to latest-window semantics requires a separate operator decision.
Implementation itself remains separately unauthorized.

### 1.7 Acceptance criteria for O-01

1. A single-pair version with fewer than 720 rows, exactly 720 rows, and more than 720
   rows with distinct cutoff timestamps selects the same latest rows independent of
   insertion order.
2. A 721st row with the same timestamp as the 720th row causes
   `InvalidObservationError`; no result or DB write is produced.
3. Multiple distinct pairs inside the selected window cause
   `InvalidObservationError` for both overlapping and disjoint timestamp sets.
4. Multiple pairs existing only outside the selected window do not cause mixing; the
   selected one-pair window proceeds if all other join/validation checks pass.
5. A supplied `pair_id` restricts selection to that pair; no fallback to another pair
   occurs.
6. Duplicate timestamps within a selected series fail closed.
7. Repeating the calculation with shuffled insertion order produces the same selected
   timestamps or the same fail-closed error.
8. No `as-of`, system-time dependence, migration, B2-0 change, or cross-pair join is
   introduced.

## 2. O-02 — Bounds compatibility

### 2.1 Current state of the sources

- The approved standalone M5 specification fixes `min_weight=0.05` and
  `max_weight=0.40`, with feasibility conditions `N × min_weight <= 1` and
  `1 <= N × max_weight`.
- `apps/strategies/models.py:982-1016` defines
  `Portfolio.const_weight_max` as a two-decimal `DecimalField`, default `0.40`, with
  a DB check allowing `0.01 <= const_weight_max <= 0.40`.
- `apps/strategies/models.py:1140-1150` enforces membership
  `weight_pct <= portfolio.const_weight_max * 100` in addition to the DB range check.
- `apps/strategies/portfolio_service.py:39` currently exposes only M1–M4. Its
  `_compute_weights` method at lines 158-164 passes `portfolio.const_weight_max` as
  `max_weight` to M1–M4. M5 is not registered.
- `validate_participant_count` in `portfolio_alloc.py` checks the existing caller
  count and `N × max_weight >= 1`, but does not replace the additional M5 feasibility
  condition `N × min_weight <= 1`.

### 2.2 Found problem

A standalone M5 computation has no portfolio and must use the approved fixed bounds.
A future PortfolioService integration has an additional, potentially tighter upper
bound. Passing `portfolio.const_weight_max` into the M5 optimizer would solve a
different constrained optimization problem; clipping or renormalizing the standalone
result would violate the accepted arithmetic contract. Conversely, ignoring the
portfolio bound could persist weights that the portfolio forbids.

The portfolio DB range also permits values below the M5 minimum `0.05`; those values
make the combined constraints empty and must not be silently repaired.

### 2.3 Recommended solution

Separate the two contracts explicitly.

#### Standalone M5 computation

- The public standalone computation uses fixed mathematical bounds
  `L=0.05` and `U=0.40`; it does not require or implicitly read a `Portfolio`.
- It enforces `N>0`, `L<=U`, `N×L<=1`, and `1<=N×U` before optimization.
- It returns the approved raw and rounded M5 vectors and metrics without any
  portfolio-specific adjustment.
- A portfolio-specific optimization bound is not a standalone M5 parameter.

#### Possible future PortfolioService integration — compatibility gate only

Let `Up = portfolio.const_weight_max`, using exact `Decimal` comparisons.

1. **Precheck feasibility, without optimizing:** require the existing portfolio/model
   validity, `L <= Up`, `N × Up >= 1`, and all standalone M5 feasibility conditions.
   If any condition fails, raise `ConstraintViolationError` before optimization.
   In particular, `Up < 0.05` or `N × Up < 1` means that no vector can satisfy both
   the M5 lower bound and the portfolio upper bound.
2. **Compute standalone M5:** optimize with the approved fixed `[L,U]=[0.05,0.40]`
   algorithm, not with `Up` substituted into the optimizer.
3. **Validate the rounded result against the portfolio:** require exact sum
   `1.0000`, every weight in `[L,U]`, and every weight `<= Up`. If any portfolio
   condition fails, raise `ConstraintViolationError` and write nothing.
4. **No repair:** do not clip, normalize, redistribute weights, return the raw vector,
   or re-run optimization with a changed bound. If the standalone M5 result is
   incompatible with `Up`, fail closed even if another feasible vector might exist.
5. At the future persistence boundary, verify the converted `weight_pct` values against
   `Up * 100` before any write. M5's four-decimal fractional weights map exactly to
   two-decimal percent values; this check must not introduce hidden rounding.

This is a **compatibility validation of the approved standalone result**, not a claim
that the result is optimal under a tighter portfolio-constrained problem. If the
operator wants reoptimization under `min(U, Up)`, that requires a new mathematical
specification and separate approval; it is not authorized by this document.

M1–M4 continue to use their existing service behavior unchanged. M5 remains absent
from `AVAILABLE_METHODS` until a separate integration authorization.

### 2.4 Considered alternatives

| Alternative | Assessment |
|---|---|
| Pass `portfolio.const_weight_max` directly into M5 optimization | Changes the approved optimization constraints and can change the optimum. Requires a new mathematical decision; not recommended. |
| Clip or normalize the standalone result to fit the portfolio | Explicitly prohibited by the accepted no-clipping/no-normalization contract. Rejected. |
| Ignore the portfolio bound in standalone M5 and rely on DB membership validation | Too late and unsafe: it can fail after computation and does not provide a clear service contract. Rejected. |
| Allow integration only when `Up == 0.40` | Simple and strict, but unnecessarily rejects compatible standalone results when `Up < 0.40`. A possible stricter alternative requiring operator choice. |
| **Recommended fixed standalone optimization plus precheck and post-rounding portfolio validation** | Preserves M5 mathematics, never weakens the portfolio bound, and fails closed on incompatible results without hidden repair. |

### 2.5 Impact on the eight accepted decisions

- Decisions 1 and 2 remain unchanged: the objective, exact arithmetic, deterministic
  comparisons, and non-normalizing rounding are the same.
- Decision 3 remains unchanged: singular raw covariance is still rejected.
- Decision 4 remains unchanged: the continuous control point is only a reference.
- Decision 5 remains unchanged: latest-window selection is independent of bounds.
- Decision 6 remains unchanged: the new compatibility rule is documented as an
  integration constraint, not an algorithm change.
- Decision 7 remains unchanged: distinct-pair validation is independent of bounds.
- Decision 8 remains unchanged: no M2–M4 or informational-note scope expansion occurs.

### 2.6 Additional operator authorization

- Confirming the standalone fixed-bounds contract does not authorize implementation.
- Any future PortfolioService integration requires separate explicit operator
  authorization, including regression and persistence-boundary review.
- Reoptimization with `Up` or `min(U, Up)` as an optimization bound requires a new
  mathematical specification and operator decision. It is a blocked alternative, not
  part of this resolution.

### 2.7 Acceptance criteria for O-02

1. Standalone M5 uses exactly `[0.05,0.40]` and reproduces the approved fixture vector
   and metrics without a `Portfolio` object.
2. Standalone infeasibility cases (`N×0.40<1` or `N×0.05>1`) raise
   `ConstraintViolationError` without clipping or projection.
3. A future service precheck rejects `Up<0.05` and `N×Up<1` before optimization.
4. If the standalone rounded M5 result contains a weight greater than `Up`, service
   integration raises `ConstraintViolationError`, writes nothing, and does not clip,
   normalize, or reoptimize.
5. If `Up=0.40`, the portfolio upper bound is identical to the M5 upper bound and the
   normal M5 post-checks apply.
6. A compatible standalone result under a lower `Up` is accepted only as a validated
   standalone result, with no claim of reoptimized portfolio-constrained optimality.
7. Exact sum `1.0000`, all M5 bounds, and all portfolio bounds are checked after
   rounding and again at the future percent persistence boundary.
8. M1–M4 source behavior and their regression tests remain unchanged; M5 service
   registration remains unavailable without separate authorization.

## 3. F-IMP-03 — Public error contract

### 3.1 Current state of the sources

`apps/strategies/portfolio_alloc.py:36-49` defines four distinct classes, each directly
inheriting `ValueError`:

- `ConstraintViolationError`;
- `InsufficientOverlapError`;
- `ZeroVarianceError`;
- `InvalidObservationError`.

`apps/strategies/observation_windows.py:26-47` defines three separate classes with the
same names, also directly inheriting `ValueError`:

- `InsufficientOverlapError`;
- `ZeroVarianceError`;
- `InvalidObservationError`.

These are different Python class objects despite identical names. Catching one module's
`InvalidObservationError` does not catch the other module's class.

`apps/strategies/portfolio_service.py` does not define a new error hierarchy. It imports
`ConstraintViolationError` from `portfolio_alloc.py` and uses model/lifecycle exceptions
`ImmutableVersionError` and `QuantitativeGateError` from `models.py`. The inspected
`apps/execution/portfolio_views.py` and `apps/strategies/portfolio_paper.py` also import
the allocation-module error classes. No existing exception should be renamed or given a
new inheritance relationship as part of M5.

### 3.2 Found problem

If the future M5 loader reuses `observation_windows.py` helpers, it can raise classes
that callers of the allocation API do not catch. If it defines another M5-specific
hierarchy, callers face a third contract. Changing the old classes into aliases or
subclasses would alter existing behavior and inheritance and is expressly outside this
task.

### 3.3 Recommended solution

Use the **`portfolio_alloc.py` exception classes as the canonical public M5 error
contract**. Do not create a new M5 exception hierarchy and do not modify either existing
module's classes or inheritance.

| M5 failure condition | Canonical public exception |
|---|---|
| Invalid participant list, duplicate participant, infeasible bounds, raw-sum/post-rounding assertion, constraint violation, or non-convergence | `apps.strategies.portfolio_alloc.ConstraintViolationError` |
| Fewer than 30 exact UTC common observations | `apps.strategies.portfolio_alloc.InsufficientOverlapError` |
| Zero raw variance | `apps.strategies.portfolio_alloc.ZeroVarianceError` |
| NaN/Inf, non-Decimal input, duplicate timestamps, multiple selected pairs, ambiguous latest-720 cutoff, or singular/non-positive-definite covariance | `apps.strategies.portfolio_alloc.InvalidObservationError` |

Preserve the specification's error precedence:

1. caller/participant/count/feasibility checks;
2. observations, inner join, finite values and covariance;
3. exact raw and regularized positive-definiteness checks;
4. optimization and convergence.

Defensive internal assertions fail closed with `ConstraintViolationError`; they are not
silent input errors.

The recommended M5 data path should raise these canonical classes directly and should
not call the incompatible `observation_windows.py` helpers. If an adapter must reuse one
of those helpers temporarily, it may catch that module's exceptions and translate them
to the canonical allocation classes at the M5 boundary, preserving the original exception
as the cause. This translation is only a compatibility fallback; it does not make the
underlying helper mathematically suitable for M5.

In a future PortfolioService integration, existing service/lifecycle errors
`ImmutableVersionError` and `QuantitativeGateError` retain their current meanings and
propagation behavior. They are not replaced by M5 mathematical errors. Standalone M5
does not raise them.

### 3.4 Considered alternatives

| Alternative | Assessment |
|---|---|
| Create a new M5-specific exception hierarchy | Adds a third public contract and makes caller catching fragile. Rejected. |
| Alias or re-inherit the observation_windows classes to match portfolio_alloc | Changes existing exception identity/inheritance and potentially M1–M4/observation behavior. Requires separate justification and authorization; rejected here. |
| Let both class families propagate | A caller catching the canonical allocation error can miss observation_windows errors. Rejected. |
| **Canonical portfolio_alloc errors plus optional boundary translation** | Preserves all existing contracts, gives M5 one predictable public API, and avoids changing old modules. |

### 3.5 Impact on the eight accepted decisions

No accepted mathematical decision is changed. The error mapping operationalizes the
fail-closed requirements in decisions 2, 3, 5 and 7 and leaves decisions 1, 4, 6 and 8
untouched. It does not alter M1–M4 behavior, their exception names, or their
inheritance.

### 3.6 Additional operator authorization

Operator confirmation of the new M5 public error contract is required before M5
implementation. No authorization is granted to rename exceptions, change inheritance,
or modify existing M1–M4/observation_windows behavior. Any global unification of the old
modules would be a separate blocker requiring explicit approval.

### 3.7 Acceptance criteria for F-IMP-03

1. M5 callers can catch all M5 data/constraint failures using the four canonical
   `portfolio_alloc.py` classes.
2. Ambiguous cutoff, multiple selected pairs, duplicate timestamps, NaN/Inf and singular
   raw covariance raise canonical `InvalidObservationError`.
3. Insufficient overlap and zero variance raise the corresponding canonical classes.
4. Infeasible constraints, raw-sum/post-rounding violations and non-convergence raise
   canonical `ConstraintViolationError` with the specified convergence diagnostic where
   applicable.
5. Existing exception names, class identities and inheritance in `portfolio_alloc.py`
   and `observation_windows.py` remain unchanged.
6. Existing M1–M4 and PortfolioService regression tests continue to pass without error
   contract changes.
7. If boundary translation is used, the original exception is preserved as its cause and
   no existing caller behavior is changed.
8. Every M5 error path fails closed without DB writes, orders, LIVE, scheduler or
   production operations.

## 4. Consolidated impact on the accepted mathematical decisions

| Decision | Effect of the three recommendations |
|---|---|
| 1 — Standard DR | Unchanged; no DR_inv substitution or new objective. |
| 2 — Arithmetic policy | Unchanged; cutoff determinism and error mapping do not alter exact rational/Decimal(50) arithmetic or rounding. |
| 3 — Singular raw covariance | Unchanged; strict fail-closed rejection remains. |
| 4 — Continuous control point | Unchanged; reference only, not a discrete optimizer requirement. |
| 5 — Latest-window semantics | Preserved; O-01 adds cutoff ambiguity detection without `as-of`. |
| 6 — F-01/F-02 documentation notes | Unchanged; new documentation clarifies integration contracts only. |
| 7 — Distinct-pair validation | Preserved and made enforceable after the selected window. |
| 8 — F-05…F-08 informational notes | Unchanged; no scope expansion or M2–M4 change. |

## 5. Summary and required operator decisions

All three questions are **documentally analyzed and have recommended resolutions**.
None is an implementation approval. O-01 and F-IMP-03 require operator confirmation of
the proposed contract clarification before M5 implementation. O-02 additionally requires
separate authorization for any PortfolioService integration; reoptimization under a
portfolio-specific bound remains a separate mathematical blocker.

| Вопрос | Рекомендация | Новая авторизация | Статус |
|---|---|---|---|
| O-01 | Fail closed on an ambiguous 720/721 timestamp cutoff; then enforce distinct-pair validation on the selected latest-720 window. No pair tie-break, no `as-of`, no migrations. | Yes — confirm the data-contract clarification before implementation; stricter multi-pair rejection requires another decision. | DOCUMENTALLY RESOLVED — PENDING OPERATOR CONFIRMATION |
| O-02 | Standalone M5 keeps fixed `[0.05,0.40]`; future service integration prechecks feasibility and validates the rounded standalone result against `const_weight_max`, without clipping, normalization or reoptimization. | Yes for service integration; yes and separate mathematical specification for reoptimization under tighter bounds. | DOCUMENTALLY RESOLVED — SERVICE INTEGRATION NOT AUTHORIZED |
| F-IMP-03 | Use `portfolio_alloc.py` exceptions as the canonical M5 public contract; preserve all existing classes/inheritance; optional boundary translation only. | Yes — confirm the new M5 public error contract; no authorization to change old exception contracts. | DOCUMENTALLY RESOLVED — PENDING OPERATOR CONFIRMATION |

**M5-2B BLOCKER ANALYSIS COMPLETE — IMPLEMENTATION NOT AUTHORIZED**
