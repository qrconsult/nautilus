# M5-2B — Pre-implementation review and implementation plan

## 0. Status and authorization

**Status: ANALYSIS AND DOCUMENTATION ONLY — IMPLEMENTATION NOT AUTHORIZED.**

This document is the pre-implementation review and proposed implementation plan
for M5-2B. It is not an implementation authorization. No Python module, test,
model, migration, database object, `.env`, scheduler, infrastructure component,
B1/P13/DSR contract, B2-0 stage, M1–M4 method, PortfolioService, PAPER-1 component,
B2-7 stage, or G2 status is changed by this document.

The eight mathematical decisions in
`docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md`, section
`M5-2B Operator Decisions — ACCEPTED`, are treated as operator-approved mathematical
decisions only. Their acceptance does **not** authorize implementation, registration
of M5 in `PortfolioService`, real orders, LIVE, automatic trading, production DB
operations, or production migrations.

## 1. Source verification and read-only review

### 1.1 Mandatory documents

The following hashes were checked before preparing this plan and matched the expected
values:

| Document | SHA-256 |
|---|---|
| `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-mathematical-specification.md` | `ef8bcd354f436dee8b37c5c7358bd85cc9e2acc4eee294071be26100964c7d42` |
| `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-operator-approval-proposal.md` | `41291125844854788f9398935e6d63073480bbe91a12d5c69020f0eb2ebc5e92` |
| `docs/superpowers/specs/nautilus-phase-b-b2-m5-2b-operator-confirmation-sheet.md` | `2abcd74e8d16e0fd7abd0ec019c1654eae47478ba516cb646e27291de980f24e` |
| `docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md` | `4cfe3bf8809585695edcf577167c1e1a220103410d614386df03ec8cc604c9bb` |

The decision record contains one `M5-2B Operator Decisions — ACCEPTED` section and
all eight decision headings. The proposal and confirmation sheet retain their
historical `PROPOSED`/`PENDING` snapshots; the decision record explicitly records
the later operator `ACCEPT` decisions. This is not treated as a mathematical
contradiction.

### 1.2 Existing implementation inspected

SpannerCG was used for code discovery. Exact current-source verification also used
targeted `read`/search fallback for working-tree and potentially stale-index files;
this fallback is disclosed here rather than claiming that SpannerCG alone covered
every file.

| Source | Read-only finding |
|---|---|
| `apps/strategies/portfolio_alloc.py` | Contains M1–M4 and C-01…C-07 helpers. It explicitly does not implement M5. Several helpers have semantics incompatible with the accepted M5 arithmetic contract; see §1.3. |
| `apps/strategies/portfolio_service.py` | `AVAILABLE_METHODS = ('M1', 'M2', 'M3', 'M4')`; M5 and unknown methods are rejected. Allocation uses `transaction.atomic()`, `select_for_update()`, one-time F-2 semantics, F-3 status gate, B1/P13 evidence checks, C-10 uniqueness, correlation checks and controlled writes. No service change is included in the initial M5 plan. |
| `apps/strategies/observation_windows.py` | Defines `LOOKBACK_BARS=720`, `MIN_COMMON_OBSERVATIONS=30` and its own error classes. `compute_series_for_strategy_pair` uses `datetime.now(timezone.utc)` and a calendar-day window, and its join is pair/version specific. It is not suitable unchanged for M5 latest-720/no-as-of semantics. |
| `apps/strategies/models.py` | `StrategyReturnObservation` is the B2-0 append-only source. `net_return` is `DecimalField(decimal_places=8, max_digits=14)`, `period` is `1h`, timestamps are UTC closed-bar ends, and uniqueness is `(strategy_version, pair, timestamp, period)`. `pair_id` is the raw FK id. No new fields or migrations are proposed. |
| `apps/strategies/tests_b2_3.py`, `tests_b2_4.py`, `tests_b2_5.py` | Existing M1–M4, constraint, correlation and DB regression coverage. They are regression references, not M5 evidence. |
| `apps/strategies/tests_b2_6.py` | Existing PortfolioService, F-2/F-3, P13, C-10 and concurrency coverage, including `test_m5_unavailable`. It must remain unchanged in the initial M5 increment. |
| `apps/strategies/tests_paper_1.py` and `apps/execution/tests_portfolios.py` | PAPER/UI/allocation regression references. They do not establish external PAPER API compatibility. |
| `apps/strategies/tests_b1_lifecycle.py`, `tests_dsr.py`, `tests_math_audit.py`, `tests_b2_portfolio.py` | B1, DSR/P13 and B2-0/model regression references. |

Protected source hashes observed during this review:

| File | SHA-256 |
|---|---|
| `apps/strategies/portfolio_service.py` | `7eacb153214238cd0a0406bd15b9a1b2ad65447c68ecb6d2251690d7a95c616e` |
| `apps/strategies/portfolio_alloc.py` | `7e7c39a81ebb12d17b6940bcee3814e57c30dc1a78c60eb3a58440dcc368e2b4` |
| `apps/strategies/models.py` | `a80b4fbfad8cf88fc060f5bb57fd4ebca9f7cc4503fe85582c1bfb68520fe846` |
| `apps/strategies/observation_windows.py` | `f853b57a31b61070475d07eb250a9367f2166ecda7893dbca17fb9bbe9a45d9c` |
| `apps/strategies/dsr.py` | `765ad437eb79684eb1b3a5d8b6c76da2a12d6c04266a37df8fe4570fc7640474` |
| `apps/strategies/gate.py` | `7f3936e55e76cad078af0d47e1e006d2d1291a901204de743a760ce3763d2816` |

No test suite was run for this documentation task. Previously accepted SQLite and
PostgreSQL results remain historical evidence, not a new verification claim.

### 1.3 Reuse assessment

| Existing helper | Decision for M5 | Reason |
|---|---|---|
| Constants `LOOKBACK_BARS`, `MIN_COMMON_OBSERVATIONS`, `CONST_WEIGHT_MIN`, `WEIGHT_QUANTUM` | Values may be reused by reference; M5 must not silently change them. | They match the accepted window, minimum-overlap, minimum-weight and rounding quantum. |
| Error classes in `portfolio_alloc.py` | Proposed canonical allocation-facing error types for the new M5 API. | M1–M4 and PortfolioService already expose these types; no new duplicate hierarchy should be introduced silently. |
| Error classes in `observation_windows.py` | Do not mix with `portfolio_alloc.py` errors without an explicit adapter decision. | The two modules define distinct classes with identical names; catching one does not catch the other. |
| `validate_participant_count` | May be an additional caller check only; never the sole M5 feasibility check. | It checks `N × max_weight >= 1` but not the additional `N × min_weight <= 1` condition. |
| `validate_weight_bounds`, `validate_weight_sum` | Optional post-rounding checks only after exact-type verification; not a substitute for M5 internal assertions. | They coerce with `Decimal(...)` and do not establish the M5 exact-rational pipeline. |
| `aligned_return_series` | Not sufficient unchanged as the M5 loader. | It selects per-version latest rows but returns no `pair_id`, so mandatory distinct-pair validation cannot be performed from its result. |
| `aligned_observation_matrix` | Not sufficient unchanged. | It provides exact-timestamp joining and ordering, but lacks the required distinct-pair check and uses float64 covariance downstream. |
| `largest_remainder_round` | **Forbidden unchanged.** | It normalizes raw weights to sum 1, which is hidden normalization prohibited by M5-2B. |
| `sample_volatility` | **Forbidden unchanged.** | It uses float64 and `ddof=1`; M5 requires exact rational `ddof=0`. |
| `covariance_from_aligned` | **Forbidden unchanged.** | It computes float64 covariance rather than the required exact rational matrix. |
| `regularize_cov` | **Forbidden unchanged.** | It is float-oriented and does not implement the exact rational regularization/LDLᵀ contract. |
| `compute_series_for_strategy_pair` | **Forbidden unchanged.** | It uses system time and a 30-calendar-day window, not latest 720 available observations without `as-of`. |
| `inner_join_observations` | **Not suitable for the multi-version M5 join.** | It handles one version/pair/timestamp, not an N-version inner join. |
| `weights_to_pct` | Only a possible later persistence-boundary adapter. | It is outside the initial pure-M5 scope and must not trigger service integration. |

### 1.4 Review findings and open questions

These are findings for a future implementation decision, not defects to fix in this
task:

- **F-IMP-01:** M5 is deliberately absent from `PortfolioService.AVAILABLE_METHODS`.
  Initial implementation must remain an isolated computation module; service
  registration requires a separate operator decision.
- **F-IMP-02:** Existing normalization, float64 covariance, `ddof=1`, current-time
  window and missing distinct-pair helpers cannot be reused unchanged.
- **F-IMP-03:** Duplicate error class definitions in `portfolio_alloc.py` and
  `observation_windows.py` create an API compatibility risk. The proposed initial
  choice is to use the `portfolio_alloc.py` error types for M5 and not to alter either
  existing module; any different public error contract needs explicit approval.
- **O-01 — observation cutoff ordering:** the specification defines per-version last
  720 rows and exact UTC join, but does not explicitly define a secondary DB ordering
  key when several rows have the same timestamp at the 720-row cutoff. With no
  `pair_id`, different tie selection can change whether multiple pairs are detected.
  This must be resolved explicitly before a DB-backed implementation; the plan does
  not silently choose a tie-break or require `pair_id` contrary to the specification.
- **O-02 — bounds integration:** mathematical M5 fixes `[0.05, 0.40]`, while
  `Portfolio.const_weight_max` can be set lower. The isolated M5 function must use the
  approved fixed mathematical bounds. Mapping a portfolio-specific maximum into M5
  is a separate integration decision, not an implicit caller behavior.
- **O-03 — large-N cost:** exact rational covariance/LDLᵀ and up to 20,000 passes with
  `O(N²)` pair enumeration may be expensive. Performance requirements must be measured
  before claiming production suitability; no arithmetic or stopping-rule relaxation is
  permitted to hide the cost.
- **O-04 — temporal guarantee:** latest-window semantics do not provide point-in-time
  guarantees for arbitrary historical walk-forward analysis. No `as-of` parameter is
  added in this scope.
- **O-05 — verification environment:** disposable PostgreSQL verification requires
  separate authorization. The 14 known `apps.execution` failures remain
  `UNCONFIRMED PRE-EXISTING`; external PAPER API consumers remain `NOT VERIFIED`.

## A. Scope

### A.1 Included in a future authorized implementation

- One new isolated module, proposed as `apps/strategies/portfolio_m5.py`.
- One new M5 test module, proposed as `apps/strategies/tests_m5_2b.py`.
- Pure exact-rational covariance, regularization and LDLᵀ validation.
- Decimal(50) DR evaluation, deterministic coordinate ascent, non-normalizing
  largest-remainder rounding and defensive post-checks.
- Read-only B2-0 observation loading and M5-specific distinct-pair validation.
- Tests using in-memory mathematical fixtures and, where needed, Django's test
  database only. Test fixture setup may write to the test DB; the M5 computation
  itself must perform no DB writes.

### A.2 Explicitly excluded

- No changes to `portfolio_alloc.py`, M1–M4, `portfolio_service.py`, models,
  migrations, B1, P13, DSR, B2-0, PAPER-1 or existing tests.
- No addition of M5 to `AVAILABLE_METHODS`, no allocation endpoint, no UI change and
  no automatic service integration.
- No DB writes by the M5 computation, no orders, broker/execution calls, LIVE,
  scheduler activation, production DB or production migrations.
- No B2-7, G2 acceptance, G2 status change or M5 implementation authorization is
  inferred from this plan.
- No new model fields, database constraints or migration files.

## B. Algorithm contract — eight ACCEPTED decisions

The following contract preserves the operator decisions without changing their
meaning. It is the normative input to any future implementation.

| № | Accepted decision | Implementation consequence |
|---|---|---|
| 1 | Standard Maximum Diversification: `DR_std = Σ(w_i σ_i) / sqrt(wᵀΣ_reg w)`, `Σ_reg = Σ + 1e-8 I`. | Maximize `DR_std`, never substitute `DR_inv = σ_p / Σ(w_iσ_i)`. `σ_i` comes from the raw covariance diagonal; regularization applies to the denominator. |
| 2 | Exact rational calculations where specified + Decimal(50) reference pipeline; deterministic comparisons; largest-remainder rounding to four decimal places; no hidden normalization, clipping or nondeterministic tie-break. | Use `Fraction` for observations, means, covariance, weights and exact LDLᵀ; use the pinned Decimal(50) expression tree for DR. Decimal(50) and exact rational arithmetic may diverge for extremely close values, including exact ties; retain that caveat. |
| 3 | Strict rejection of singular raw covariance. | Exact raw `Σ` must be symmetric positive definite even if `Σ_reg` would be positive definite after regularization. No pseudo-inverse and no silent input alteration. |
| 4 | Corrected continuous control point: `w₂ = 608007 / 1760029 ≈ 0.345452830606768411…`; full vector `(0.4, 0.345452830606768411…, 0.254547169393231589…)`. | Use only as an independent mathematical reference. Discrete coordinate ascent is not required to land on it; raw and rounded fixture vectors remain unchanged. |
| 5 | F-03 latest-window semantics. | Use the latest 720 available observations at calculation time, without an `as-of` parameter. Document that arbitrary historical walk-forward point-in-time guarantees are not provided. |
| 6 | F-01/F-02 as LOW documentation notes. | Clarify whether reported DR refers to raw or rounded weights and state that the stopping criterion does not guarantee a pairwise local optimum. Do not change the algorithm. |
| 7 | F-04 mandatory distinct-pair validation. | After optional `pair_id` filtering and selection of the last 720 rows for each version, each participant must have at most one distinct `pair`; otherwise raise `InvalidObservationError`, even when timestamp sets are disjoint. Helpers without this check are insufficient. |
| 8 | F-05…F-08 as informational notes. | Preserve only the supplied INFO classifications; do not reconstruct missing details, expand M5-2B scope, or change M2–M4/existing conventions. |

### B.1 Participants and feasibility

- The participant set is exactly the non-empty, explicitly supplied list of
  `StrategyVersion` objects. M5 does not implicitly select versions from the DB or
  from a portfolio.
- Sort by `(strategy.key, version_number)`: Unicode code-point order for `key`,
  numeric order for `version_number`. Indices `0…N-1` are assigned after sorting.
- Duplicate `(strategy.key, version_number)` entries raise
  `InvalidObservationError`.
- Before optimization require `N>0`, `min_weight <= max_weight`, and
  `N × min_weight <= 1 <= N × max_weight`. With fixed bounds `[0.05,0.40]`, `N=2`
  is infeasible because `2 × 0.40 = 0.80 < 1`.
- Infeasibility raises `ConstraintViolationError`; no projection, clipping,
  alternative start or relaxed bounds are allowed.
- Existing caller C-04/C-05 count constraints remain a separate caller contract;
  they do not replace the M5 feasibility conditions.

### B.2 Data contract

1. The only return source is `StrategyReturnObservation` (B2-0). `BacktestResult`
   is not an alternative return series and no signals or other return source is used.
2. For each explicitly supplied version, filter `period='1h'` and optional `pair_id`,
   select the latest 720 rows, then order those rows by timestamp ascending. This is
   a per-version window before the inner join, not “last 720 common bars”.
3. A version with no 1h observations remains in the participant set; its empty series
   leads to an empty join and `InsufficientOverlapError`.
4. Timestamps are exact UTC. The inner join is over exact timestamps for all
   participants. After joining require `T >= 30` common rows; otherwise raise
   `InsufficientOverlapError`. Missing overlap is not independence.
5. After optional pair filtering and last-720 selection, validate distinct `pair`
   values as required by decision 7. Without a pair filter, duplicate timestamps within
   one version also raise `InvalidObservationError`.
6. All `net_return` values must be finite `Decimal` values. Non-Decimal input, NaN or
   Inf raises `InvalidObservationError` before exact-rational conversion.
7. The DB loader must retain `pair_id` in its internal rows so that the distinct-pair
   check is possible. The cutoff-ordering issue O-01 remains an explicit open question
   and must not be resolved by an undocumented database ordering accident.

### B.3 Covariance and positive definiteness

For `T` aligned rows, with rows accumulated in ascending timestamp order:

\[
\bar r_i=\frac1T\sum_{t=1}^{T}r_{t,i},\qquad
\Sigma_{ij}=\frac1T\sum_{t=1}^{T}(r_{t,i}-\bar r_i)(r_{t,j}-\bar r_j).
\]

- All mean and covariance operations use exact rational arithmetic and `ddof=0`.
- Zero raw variance raises `ZeroVarianceError`.
- `Σ_reg = Σ + 10^{-8}I` is also an exact rational matrix.
- Both raw `Σ` and `Σ_reg` are checked for exact symmetry and positive definiteness
  using the specified exact rational LDLᵀ without epsilon. Any `d_k <= 0` fails.
- Exactly singular raw covariance is rejected even if regularization makes the
  regularized matrix positive definite. Near-singular but positive-definite input is
  a numerical-sensitivity case, not a stability guarantee.

### B.4 Decimal(50) DR pipeline

Every exact rational value is converted individually to `Decimal` in precision 50
with `ROUND_HALF_EVEN` as `numerator / denominator` in that context.

- `σ_i = Decimal(50).sqrt(Decimal(Σ_ii))`, where the raw variance is converted to
  Decimal(50) first; it is not an exact rational square root followed by rounding.
- For a weight vector, convert every `w_i` and `Σ_reg_ij` individually to Decimal(50).
- Compute `A(w)=Σ(w_iσ_i)` starting from Decimal(0), adding terms in ascending `i`.
- Compute `Q(w)=wᵀΣ_reg w` starting from Decimal(0), with outer `i=0…N-1` and inner
  `j=0…N-1`. Each term has the pinned left-to-right expression tree
  `(Decimal(w_i) * Decimal(Σ_reg_ij)) * Decimal(w_j)`; evaluate that product first,
  then add it in the pinned order.
- Compute `σ_p=sqrt(Q)` and `DR_std=A/σ_p` in the same Decimal(50) context.
- Comparisons use strict `>` and exact `==` on the computed Decimal values, with no
  implicit epsilon. `DR_inv`, if diagnostically reported, is `σ_p/A` and is never the
  optimization objective.

### B.5 Deterministic coordinate ascent

- Initial weights are exact rational `w_i=1/N`.
- Unordered pairs are enumerated lexicographically by participant indices:
  `(0,1), (0,2), …, (0,N-1), (1,2), …`.
- Pairs are processed sequentially. After an accepted move, the next pair sees the
  updated vector (Gauss–Seidel style), not a snapshot of the pass start.
- For pair `(i,j)`, generate exactly two candidates in fixed order:
  1. `w_i += delta`, `w_j -= delta`;
  2. `w_i -= delta`, `w_j += delta`.
  Here `delta=0.0001=1/10000` as an exact rational value.
- A candidate is valid only if every weight satisfies exact
  `min_weight <= w_k <= max_weight`. Invalid candidates are discarded; no clipping,
  step reduction, remainder transfer or pair substitution is allowed.
- For each pair form `{current} ∪ valid candidates`. If the maximum DR is not strictly
  greater than current DR, retain current. If improving candidates tie at the maximum
  DR, choose the lexicographically smallest full weight vector in participant order;
  the smaller weight at the first differing position wins.
- For pass `p`, `improvement_p = DR_end - DR_start`, where these are DR values at the
  beginning and end of the complete pass, not a sum of pair improvements.
- If `0 <= improvement_p < 1e-10`, stop successfully after that pass.
- If `improvement_p >= 1e-10` after pass 20,000, raise
  `ConstraintViolationError` with literal code/message
  `M5 did not converge within 20000 passes`. If the stop condition is met exactly on
  pass 20,000, accept the result.
- Negative improvement is a defensive internal assertion, not an input case; a
  compliant implementation must fail closed with `ConstraintViolationError` if it
  occurs.

This is a deterministic discrete local optimizer. Fixed `delta` and absolute DR
 tolerance do not guarantee a global optimum or continuous local stationarity.

### B.6 Non-normalizing largest-remainder rounding

Raw weights must be non-negative and have exact sum 1 before rounding. A raw sum other
than 1 is a defensive internal assertion and raises `ConstraintViolationError`.

Let `q=1/10000` and `s_i=w_i/q=10000w_i`:

1. `f_i=floor(s_i)` as integer units;
2. `r_i=s_i-f_i` as the exact remainder;
3. `U=10000-Σf_i` integer units to distribute;
4. sort indices by `(-r_i, participant_index)`;
5. award `+1` unit to the first `U` indices;
6. return `w'_i=(f_i+awarded_i)/10000` as an exact four-decimal-place Decimal fraction.

There is no normalization after floors and no alternative tie-break. Mandatory
post-rounding checks are:

- exact sum `Decimal('1.0000')`;
- every weight in `[0.05,0.40]`;
- finite, non-negative values;
- DR and reported metrics recomputed for the **rounded** vector; raw DR is retained
  separately only as a diagnostic.

Any violation raises `ConstraintViolationError`; never clip, redistribute a remainder,
change the tie-break or return the raw vector.

## C. Proposed code architecture

### C.1 Module boundary

Proposed new module: `apps/strategies/portfolio_m5.py`. It is not created by this task.
The module should contain only M5-specific computation and read-only data adaptation.
It should not import or call `PortfolioService`, execution, broker, order, scheduler or
PAPER code.

Proposed public entry point (subject to separate implementation authorization):

`m5_weights_from_versions(versions, *, pair_id=None) -> M5Result`

The entry point accepts an explicit iterable of `StrategyVersion` objects and returns
an immutable result. It does not persist anything. A pure in-memory internal path for
mathematical fixtures is preferable so that exact arithmetic can be tested without a
DB.

Proposed `M5Result` fields:

| Field | Type / meaning |
|---|---|
| `ordered_versions` | Tuple of `StrategyVersion` in the deterministic participant order. |
| `raw_weights` | Tuple of exact `Fraction` weights before rounding. |
| `weights` | Tuple of four-decimal-place `Decimal` weights after rounding. |
| `raw_dr_std` | Decimal(50) diagnostic DR for the raw vector. |
| `dr_std` | Decimal(50) DR for the rounded vector; this is the reported metric. |
| `passes` | Number of completed coordinate-ascent passes. |
| `common_observations` | Number `T` of exact UTC inner-joined rows. |
| `timestamps` | Tuple of aligned aware UTC timestamps, if needed for diagnostics. |

No result field should be a mutable DB model or a persistence instruction.

### C.2 Internal responsibilities

| Proposed function | Responsibility |
|---|---|
| `_order_participants` | Validate explicit participants, reject duplicates and sort by `(strategy.key, version_number)`. |
| `_check_feasibility` | Enforce `N>0`, min/max ordering and both `N × min <= 1 <= N × max` conditions. |
| `_load_version_windows` | Read-only B2-0 query: `period='1h'`, optional pair filter, latest 720 rows, retain timestamp/`net_return`/`pair_id`; no system-time cutoff. |
| `_validate_distinct_pairs` | Enforce at most one distinct pair per selected version window, including disjoint timestamp sets. |
| `_inner_join_windows` | Exact UTC timestamp intersection for all participants; reject ambiguous duplicate timestamps and enforce `T>=30`. |
| `_exact_covariance` | Convert finite Decimal returns to `Fraction`, compute means and covariance with `ddof=0` in timestamp order. |
| `_regularize_exact` | Add exact `Fraction(1, 100000000)` to the diagonal only. |
| `_ldlt_positive_definite` | Exact rational LDLᵀ without pivoting or epsilon; reject non-PD raw or regularized matrices. |
| `_to_decimal50` | Single pinned exact-rational-to-Decimal(50) conversion with `ROUND_HALF_EVEN`. |
| `_dr_std` | Pinned Decimal(50) numerator, quadratic-form expression tree, square root and division. |
| `_coordinate_ascent` | Exact Fraction weights, fixed pair order, both directions, strict improvement, lexicographic ties, pass improvement and 20,000-pass limit. |
| `_round_largest_remainder_exact` | Non-normalizing Hamilton rounding with exact remainders and participant-index ties. |
| `_validate_rounded` | Exact sum, bounds, finiteness and rounded-DR recomputation; fail closed on violations. |

### C.3 Types and error contract

- Input returns: `Decimal` only; exact core representation: `fractions.Fraction`.
- Optimization weights: `Fraction`; DR evaluation: `Decimal` with precision 50;
  rounded output: four-place `Decimal`.
- Timestamps: timezone-aware UTC `datetime`; no `datetime.now()` in M5 data selection.
- Matrices: ordered sequences of exact rational values; no float64 in the core path.
- Use the `portfolio_alloc.py` error classes as the proposed canonical public errors:
  `ConstraintViolationError`, `InsufficientOverlapError`, `ZeroVarianceError`, and
  `InvalidObservationError`. Do not introduce a second silently different hierarchy.
- Singular/non-PD covariance maps to `InvalidObservationError` as specified; zero raw
  variance maps to `ZeroVarianceError`; insufficient common rows map to
  `InsufficientOverlapError`; constraint and convergence failures map to
  `ConstraintViolationError`.

### C.4 Integration boundary

The initial module must not modify `PortfolioService`. A later service integration
would require a separate decision covering at least:

- adding M5 to `AVAILABLE_METHODS` and updating the existing M5-rejection tests;
- mapping fixed M5 bounds to `Portfolio.const_weight_max` (O-02);
- preserving F-1 row locking, F-2 one-shot allocation, F-3 status gate, B1/P13
  evidence checks, C-10 uniqueness and correlation policy;
- explicit fraction-to-percent conversion at the persistence boundary;
- separate regression and PostgreSQL verification.

None of those integration changes is authorized by this plan.

## D. Test plan

### D.1 AC-01…AC-18 matrix

All M5-specific tests are proposed for `apps/strategies/tests_m5_2b.py`; DB-backed
cases use only Django test data. “Expected” values are independent acceptance targets,
not values to fit by changing the algorithm.

| ID | Test scenario | Expected result | Invariant checked | Test file |
|---|---|---|---|---|
| AC-01 | Evaluate DR for an asymmetric vector and compare with inverse metric. | Numerator is `Σwσ`; denominator is `sqrt(wᵀΣ_reg w)`; inverse is not maximized. | Objective identity and raw-vs-regularized roles. | `tests_m5_2b.py` |
| AC-02 | Construct a known covariance matrix and regularize it. | `Σ_reg=Σ+1e-8I`; `σ_i` comes from raw diagonal. | Single regularization definition. | `tests_m5_2b.py` |
| AC-03 | Run with B2-0 observations and inspect the data path; attempt alternate return source. | Only `StrategyReturnObservation` values are used; no BacktestResult/signals return series. | Source provenance. | `tests_m5_2b.py` |
| AC-04 | Fixture with missing timestamps, >720 rows, duplicate timestamps and multiple pairs with disjoint timestamp sets. | Per-version latest 720 after optional pair filter; exact UTC inner join; duplicates/multiple selected pairs raise `InvalidObservationError`. | Window, join and pair isolation. O-01 cutoff case must have an explicit approved expectation before DB implementation. | `tests_m5_2b.py` |
| AC-05 | Small known return series with independently calculated covariance. | Covariance divides by `T`, not `T-1`; exact rational reference matches. | `ddof=0`. | `tests_m5_2b.py` |
| AC-06 | Shuffle input versions and supply duplicate `(strategy.key,version_number)`. | Unicode code-point key/numeric version order is stable; duplicate raises `InvalidObservationError`. | Deterministic participant order. | `tests_m5_2b.py` |
| AC-07 | Separate insufficient rows, NaN, Inf, zero variance and exactly singular raw covariance cases. | Correct error type for each; singular raw fails even if `Σ_reg` is PD; no result or DB write. | Fail-closed validation and exact LDLᵀ. | `tests_m5_2b.py` |
| AC-08 | `N=2`, `N×max<1`, `N×min>1`, and a valid `N=3` case. | Infeasible cases raise `ConstraintViolationError`; no clipping/projection. | Feasibility bounds. | `tests_m5_2b.py` |
| AC-09 | Pair-level cases for both transfer directions and candidates crossing bounds. | Exactly `±delta` candidates; invalid candidates discarded; no clipping or step adaptation. | Candidate semantics. | `tests_m5_2b.py` |
| AC-10 | Symmetric equal-DR case and improving-candidate tie. | Equal current DR causes no move; improving ties use lexicographically smallest full vector. | Strict improvement and deterministic tie-break. | `tests_m5_2b.py` |
| AC-11 | No-improvement pass and forced non-convergence test. | Stop when improvement `<1e-10`; if improvement remains `>=1e-10` after pass 20,000, raise the exact convergence error; no silent unconverged result. | Stopping and pass limit. | `tests_m5_2b.py` |
| AC-12 | Exact remainder/tie rounding fixture and raw sum≠1 assertion case. | Exact Hamilton units and participant-index ties; raw sum≠1 fails as internal assertion; no normalization. | Non-normalizing largest remainder. | `tests_m5_2b.py` |
| AC-13 | Valid rounded fixture plus injected post-rounding violations. | Exact sum `1.0000`, all weights in bounds; injected violation raises and is never clipped. | Post-rounding invariants. | `tests_m5_2b.py` |
| AC-14 | Reproduce the normative fixture twice and compare with independent expected values. | Raw `(5999/15000, 5183/15000, 1909/7500)`; rounded `(0.4000,0.3455,0.2545)`; rounded `DR_std(Σ_reg)≈1.222795422629`. | Fixture reproducibility. | `tests_m5_2b.py` |
| AC-15 | Independent direct-matrix/grid/analytic calculation and continuous-point check. | Results agree within documented numerical tolerance; continuous-point discrepancy is documented. | Independent verification; no agent NumPy prototype as reference. | `tests_m5_2b.py` plus independent reference script/test fixture |
| AC-16 | N=2, larger N, equal volatilities, high positive correlation, valid/invalid negative correlation, near-singular, boundary and no-improvement cases. | Each case has an explicit deterministic result or fail-closed error; no universal claim from one fixture. | Boundary and error behavior. | `tests_m5_2b.py` |
| AC-17 | Documentation review plus delta/order/start sensitivity tests. | Documentation states no global or continuous-local guarantee; sensitivity is visible. | Local-optimizer limitation. | `tests_m5_2b.py` and M5 documentation |
| AC-18 | Spy/inspect all DB and execution entry points during M5 computation. | No DB writes, orders, broker/execution calls, LIVE, scheduler or production operations. | Absence of side effects. | `tests_m5_2b.py` |

### D.2 Normative numerical fixture

The mathematical fixture uses volatility `(0.02, 0.03, 0.04)`, equicorrelation
`rho=0.5`, raw covariance, regularization `1e-8 I`, participant order `(0,1,2)`,
bounds `[0.05,0.40]` and `delta=0.0001`.

| Check | Expected reference |
|---|---|
| Equal-weight `DR_std` with `Σ_reg` | approximately `1.213556442738960` |
| Continuous reference | `(0.4, 608007/1760029, 1 - 0.4 - 608007/1760029)`; `w₂≈0.345452830606768411…` |
| Continuous reference DR with `Σ_reg` | approximately `1.222795425707342` |
| Discrete raw result | `(5999/15000, 5183/15000, 1909/7500)` = `(0.399933333333…, 0.345533333333…, 0.254533333333…)` |
| Rounded result | `(0.4000, 0.3455, 0.2545)`; exact sum `1.0000` |
| Rounded `DR_std` with `Σ_reg` | approximately `1.222795422629088` |
| Rounded `DR_std` with raw `Σ` | approximately `1.222799283712331` |

The continuous point is a reference, not a required discrete result. The earlier
approximate value `0.345452840613` is not the accepted control point.

### D.3 Regression suite for a future implementation

After a separately authorized implementation, run at minimum:

| Suite | Purpose |
|---|---|
| `apps/strategies/tests_b1_lifecycle.py` | B1 lifecycle regression. |
| `apps/strategies/tests_dsr.py` | DSR regression. |
| `apps/strategies/tests_math_audit.py` | P13/math audit regression. |
| `apps/strategies/tests_b2_portfolio.py` | B2-0/model and membership regression. |
| `apps/strategies/tests_b2_3.py` | M1, constraints and correlation regression. |
| `apps/strategies/tests_b2_4.py` | M2 regression. |
| `apps/strategies/tests_b2_5.py` | M3/M4 regression. |
| `apps/strategies/tests_b2_6.py` | PortfolioService, F-2/F-3, P13 and M5-unavailable regression. |
| `apps/strategies/tests_paper_1.py` | PAPER-1 regression. |
| `apps/execution/tests_portfolios.py` | Portfolio UI/allocation/PAPER regression; do not hide the known execution failures. |
| `python manage.py check` | Django system checks. |
| `python manage.py makemigrations --check --dry-run` | Confirm no model/migration changes. |

The known 14 `apps.execution` failures remain `UNCONFIRMED PRE-EXISTING`; they are not
a proven clean baseline and are not fixed by M5. If M5 tests cause additional
execution-suite failures, report them separately rather than masking them.

## E. Risk register

| ID | Risk | Mitigation in the proposed design | Residual / required decision |
|---|---|---|---|
| R-01 | Decimal(50) vs exact rational divergence for extremely close values or exact ties. | Pin conversion, context, expression tree and comparison order; test ties and retain the caveat. | Documented numerical limitation; no silent float substitution. |
| R-02 | Exact rational cost and `O(N²)` pairs over up to 20,000 passes. | Measure future benchmarks; keep the normative arithmetic and pass limit. | Large-N suitability remains unproven; any limit change needs operator approval. |
| R-03 | Singular raw covariance incorrectly rescued by regularization. | Exact raw and regularized LDLᵀ; strict fail-closed rejection. | Near-singular PD matrices remain ill-conditioned sensitivity cases. |
| R-04 | Duplicate observations, multiple pairs and cutoff ordering. | Retain pair IDs, validate distinct pairs after window selection, reject ambiguous timestamps. | O-01 requires an explicit cutoff-ordering decision before DB implementation. |
| R-05 | Latest-window semantics mistaken for historical point-in-time correctness. | No `as-of`; document the limitation prominently. | Historical walk-forward requires separate design. |
| R-06 | Existing helpers silently violate M5 semantics. | Use the reuse matrix; isolate M5-specific arithmetic and validation. | Error-class compatibility (F-IMP-03) needs API confirmation if callers differ. |
| R-07 | Accidental changes to M1–M4 or PortfolioService. | No initial edits to those files; file-specific hashes/diffs and regression suites. | Any later integration is a separate authorized increment. |
| R-08 | Fixed-step coordinate ascent treated as a global or continuous-local optimizer. | Explicit documentation and sensitivity tests; no optimality claim beyond the contract. | No global guarantee; counterexamples for all N are not claimed. |
| R-09 | Service integration changes one-shot allocation, B1/P13 or bounds semantics. | Exclude service registration from initial scope. | O-02 and integration tests require separate operator decision. |
| R-10 | M5 computation causes DB or execution side effects. | Read-only ORM path; AC-18 spies/inspection; no execution imports/calls. | Test DB fixture setup is distinguished from computation writes. |
| R-11 | Known execution failures or external consumers are misreported. | Preserve `UNCONFIRMED PRE-EXISTING` and `NOT VERIFIED` labels. | No clean-baseline or external-compatibility claim. |

## F. Implementation increments

These increments are a proposal for a future explicitly authorized implementation.
They are not executed by this task. B2-7 and G2 acceptance are excluded from every
increment.

| Increment | Scope | PASS criterion | FAIL criterion |
|---|---|---|---|
| INC-0 — authorization and baseline | Confirm separate implementation authorization; record file hashes and existing dirty/untracked state. | Operator authorization is explicit; protected files and user changes are unchanged. | No authorization, hash mismatch or overlapping unowned change. |
| INC-1 — exact math primitives | Add only M5 module skeleton and exact rational covariance/regularization/LDLᵀ plus focused tests. | AC-02, AC-05, AC-07 (math portions), AC-08 and AC-12/13 primitive tests pass; no existing file changed. | Any float normalization, `ddof=1`, silent clipping or regression. |
| INC-2 — read-only B2-0 adapter | Add latest-720 loader, exact UTC join, duplicate and distinct-pair validation. | AC-03, AC-04, AC-06 and AC-07 data tests pass on test DB; O-01 has an approved expectation. | Any write, system-time cutoff, ambiguous pair handling or unresolved cutoff behavior. |
| INC-3 — Decimal(50) DR and coordinate ascent | Add pinned DR pipeline, deterministic pairs, candidates, ties, stopping and pass limit. | AC-01, AC-09, AC-10, AC-11, AC-14 and AC-16 pass; fixture reproduces exactly. | Any objective substitution, nondeterministic tie, silent unconverged result or fixture mismatch. |
| INC-4 — rounding and result contract | Add non-normalizing Hamilton rounding, post-checks and immutable result. | AC-12, AC-13 and AC-18 pass; rounded metrics and raw diagnostics are distinct. | Hidden normalization, clipping, wrong sum/bounds or side effects. |
| INC-5 — independent verification and regression | Run independent numerical checks and the regression suites in §D.3. | AC-15 and AC-17 pass; all relevant regression checks pass; no new unexplained execution failure. | Any mismatch, unreported failure or changed protected contract. |
| INC-6 — optional service integration | Not part of the initial plan; requires a new explicit operator decision. | Separate approved integration scope and tests. | Do not perform under M5-2B mathematical approval. |

## G. Rollback

- Initial M5 changes are expected to be limited to newly created
  `apps/strategies/portfolio_m5.py` and `apps/strategies/tests_m5_2b.py` (plus any
  separately authorized M5 documentation). Before any future edit, make file-specific
  backups of files that will be changed.
- Rollback may remove or restore **only those newly created M5 files**, using their
  file-specific backups. It must not delete, overwrite or restore any pre-existing
  dirty/untracked user file.
- Do not use broad `git reset`, `git clean`, `git checkout` or a clean-worktree
  substitution to discard unrelated changes. Verify protected hashes and Git status
  after rollback.
- No production DB rollback is needed because the proposed M5 computation performs no
  writes and no migrations. Django test databases are torn down by the test runner;
  no production data is touched.
- If a future service integration is separately authorized, its rollback must be
  planned separately and must preserve the same file-specific discipline.

## H. Operator decisions still needed before implementation

1. Resolve **O-01**: define deterministic handling of equal timestamps at the last-720
   cutoff when no `pair_id` is supplied, or explicitly require a pair-specific path.
   Do not let database row order decide the result.
2. Resolve **O-02** only if service integration is requested: define how fixed M5
   bounds interact with `Portfolio.const_weight_max`.
3. Confirm the public error-type choice in **F-IMP-03** if callers are expected to
   catch errors from both existing modules.
4. Provide separate explicit authorization for implementation, disposable PostgreSQL
   verification, service integration, B2-7 and any G2 action. Mathematical acceptance
   alone authorizes none of these.

## I. Final status

**M5-2B IMPLEMENTATION PLAN READY — IMPLEMENTATION NOT AUTHORIZED**

This plan preserves all eight accepted mathematical decisions and provides A–G
sections plus AC-01…AC-18 coverage. It does not implement M5, change G2, start B2-7,
or authorize any code, test, database, migration, scheduler, infrastructure or Git
operation.
