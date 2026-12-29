"""B2-3/B2-4/B2-5 (M1, M2, M3, M4): equal weight, inverse volatility,
ERC and minimum variance + portfolio constraint validators C-01…C-07.

Scope: pure computation/validation layer only. No database writes, no
PortfolioService (B2-6), no M5 (blocked: specification contradiction,
see B2-5 report), no schema migrations.

Weight representation (B2-2 Decision 1): mathematical weights ``w`` are
dimensionless fractions with exact sum 1; persistence uses ``weight_pct``
on the 0–100 percent scale. Conversion is explicit at the boundary:

    pct = (w * 100).quantize(Decimal('0.01'))   # 4dp fraction == 2dp percent

Correlation (C-06/C-07) uses StrategyReturnObservation only;
RiskManager._return_correlation() is forbidden. Fail-closed throughout:
insufficient overlap, zero variance, NaN/inf and threshold violations all
raise instead of being skipped or clipped.
"""

import math
from datetime import timedelta
from decimal import Decimal, ROUND_FLOOR

from django.utils import timezone

from apps.strategies.b2_observations import (
    B2QueryError,
    load_b2_window,
    resolve_b2_scope,
)

# D-G2-2 (decision record §8.2): module constants. Portfolio fields are
# NOT added; accepted stage-A drift reconciliation stays untouched.
CONST_WEIGHT_MIN = Decimal('0.05')
CORRELATION_THRESHOLD = Decimal('0.70')
LOOKBACK_BARS = 720
MIN_COMMON_OBSERVATIONS = 30

WEIGHT_QUANTUM = Decimal('0.0001')  # 4dp fractional weight
PCT_QUANTUM = Decimal('0.01')       # 2dp percent weight


class ConstraintViolationError(ValueError):
    """A portfolio constraint C-01…C-07 is violated (no clipping)."""


class InsufficientOverlapError(ValueError):
    """Fewer than MIN_COMMON_OBSERVATIONS common observations (C-07)."""


class ZeroVarianceError(ValueError):
    """A return series has zero variance; correlation is undefined."""


class InvalidObservationError(ValueError):
    """NaN/inf or otherwise invalid/ambiguous observation data."""


def largest_remainder_round(raw_weights, quantum=WEIGHT_QUANTUM):
    """Scale raw non-negative weights to sum 1, then Hamilton
    largest-remainder rounding to ``quantum``. The rounded sum is exactly
    1. Ties are broken by input order (deterministic, no randomness)."""
    raw_weights = [Decimal(w) for w in raw_weights]
    if not raw_weights:
        raise ConstraintViolationError('empty weight vector')
    if any(w < 0 for w in raw_weights):
        raise ConstraintViolationError('negative raw weight')
    total = sum(raw_weights, Decimal(0))
    if total <= 0:
        raise ConstraintViolationError('raw weights sum to zero')
    scaled = [w / total for w in raw_weights]
    floors = [w.quantize(quantum, rounding=ROUND_FLOOR) for w in scaled]
    # floors are exact multiples of quantum, so the deficit is an exact
    # integer number of units.
    units = int((Decimal(1) - sum(floors, Decimal(0))) / quantum)
    by_remainder = sorted(
        range(len(scaled)),
        key=lambda i: (-(scaled[i] - floors[i]), i),
    )
    rounded = list(floors)
    for i in by_remainder[:units]:
        rounded[i] += quantum
    if sum(rounded, Decimal(0)) != Decimal(1):
        raise ConstraintViolationError(
            'largest-remainder rounding did not preserve the unit sum'
        )
    return rounded


def validate_weight_bounds(weights, min_weight=CONST_WEIGHT_MIN,
                           max_weight=Decimal('0.40')):
    """C-02 (min) / C-01 (max). No clipping: violations raise."""
    for w in weights:
        w = Decimal(w)
        if w < Decimal(min_weight):
            raise ConstraintViolationError(
                f'weight {w} below const_weight_min {min_weight} (C-02)'
            )
        if w > Decimal(max_weight):
            raise ConstraintViolationError(
                f'weight {w} above const_weight_max {max_weight} (C-01)'
            )


def validate_weight_sum(weights):
    """C-03: exact sum 1.0000 after largest-remainder rounding."""
    total = sum((Decimal(w) for w in weights), Decimal(0))
    if total != Decimal(1):
        raise ConstraintViolationError(
            f'weight sum {total} != 1.0000 (C-03)'
        )
    return total


def validate_participant_count(n, min_strategies, max_strategies, max_weight):
    """C-04 (count min + feasibility N × max ≥ 1, B2-OD-5) / C-05 (count max)."""
    if n < min_strategies:
        raise ConstraintViolationError(
            f'N={n} below min_strategies={min_strategies}'
        )
    if max_strategies is not None and n > max_strategies:
        raise ConstraintViolationError(
            f'N={n} above max_strategies={max_strategies} (C-05)'
        )
    if Decimal(n) * Decimal(max_weight) < Decimal(1):
        raise ConstraintViolationError(
            f'N={n} × max_weight={max_weight} < 1: infeasible '
            '(C-04, B2-OD-5)'
        )


def equal_weight_weights(keys, *, min_strategies, max_strategies,
                         min_weight=CONST_WEIGHT_MIN, max_weight):
    """M1 equal weight: w_i = 1/N with largest-remainder rounding.

    ``keys`` is the deterministic participant order (strategy.key,
    version_number); the returned fractional weights align with it.
    Raises ConstraintViolationError on any violated constraint.
    """
    keys = list(keys)
    validate_participant_count(
        len(keys), min_strategies, max_strategies, max_weight
    )
    weights = largest_remainder_round([Decimal(1)] * len(keys))
    validate_weight_bounds(weights, min_weight, max_weight)
    validate_weight_sum(weights)
    return weights


def weights_to_pct(weights):
    """Explicit fraction → percent conversion at the persistence boundary."""
    return [(Decimal(w) * 100).quantize(PCT_QUANTUM) for w in weights]


def weight_from_pct(pct):
    """Explicit percent → fraction conversion."""
    return (Decimal(pct) / 100).quantize(WEIGHT_QUANTUM)


_INSUFFICIENT_B2_CODES = {
    'NO_VALIDATED_OBSERVATIONS', 'INCOMPLETE_WINDOW', 'INSUFFICIENT_WINDOW',
    'INCOMPLETE_720_WINDOW',
}
_INVALID_B2_CODES = {
    'PAIR_ID_AMBIGUOUS', 'MIXED_SOURCES', 'MIXED_PROVENANCE',
    'PAIR_SCOPE_MISMATCH', 'PROVENANCE_HASH_MISMATCH',
    'SOURCE_EVIDENCE_MISMATCH', 'INVALID_OBSERVATION',
    'DUPLICATE_TIMESTAMP', 'OBSERVATION_NOT_HOUR_ALIGNED',
    'END_TS_NOT_HOUR_ALIGNED', 'TIER_NOT_B2_ELIGIBLE',
}


def _map_b2_error(exc):
    code = getattr(exc, 'code', '')
    if code in _INSUFFICIENT_B2_CODES:
        raise InsufficientOverlapError(str(exc)) from exc
    if code in _INVALID_B2_CODES:
        raise InvalidObservationError(str(exc)) from exc
    raise exc


def _window_args(lookback_bars):
    if lookback_bars is None or lookback_bars >= LOOKBACK_BARS:
        return {}
    return {
        'window_hours': int(lookback_bars),
        'allow_research_window': True,
    }


def _resolved_pair_id(version_id, pair_id):
    if pair_id is not None:
        return pair_id, None
    try:
        scope = resolve_b2_scope(version_id, pair_id=None)
    except B2QueryError as exc:
        _map_b2_error(exc)
    return scope.pair_id, scope.source_result_id


def aligned_return_series(version_id, lookback_bars=LOOKBACK_BARS,
                          pair_id=None, *, now_utc=None, settings=None,
                          approved_protocols=None):
    """Validated contiguous 1h observation series of a StrategyVersion,
    ascending by timestamp, via the strict B2 loader.

    ``pair_id=None`` is resolved only when the version has exactly one pair;
    multiple pairs fail closed. Default ``lookback_bars=720`` is the
    math/PAPER snapshot mode: contiguous short history (30..720) is allowed
    with actual window_hours and full_720=False inside the loader.
    """
    resolved_pair, source_result_id = _resolved_pair_id(version_id, pair_id)
    kwargs = _window_args(lookback_bars)
    try:
        window = load_b2_window(
            strategy_version_id=version_id,
            pair_id=resolved_pair,
            period='1h',
            source_result_id=source_result_id,
            now_utc=now_utc or timezone.now(),
            settings=settings,
            approved_protocols=approved_protocols,
            **kwargs,
        )
    except B2QueryError as exc:
        _map_b2_error(exc)
    return list(zip(window.timestamps, window.values))


def _series_map(series, label):
    mapping = {}
    for ts, value in series:
        if ts in mapping:
            raise InvalidObservationError(
                f'ambiguous observations for {label} at {ts}: multiple '
                'rows per timestamp (multi-pair version without pair_id?)'
            )
        mapping[ts] = value
    return mapping


def align_series(series_a, series_b):
    """Inner join on exact UTC timestamp; fail-closed on duplicate
    timestamps within one series."""
    map_a = _series_map(series_a, 'series A')
    map_b = _series_map(series_b, 'series B')
    common = sorted(set(map_a) & set(map_b))
    return [(map_a[ts], map_b[ts]) for ts in common]


def pearson_r(pairs):
    """Pearson correlation of aligned (x, y) Decimal pairs, computed in
    float64. Fail-closed: < MIN_COMMON_OBSERVATIONS pairs →
    InsufficientOverlapError; NaN/inf → InvalidObservationError; zero
    variance of either series → ZeroVarianceError (correlation undefined,
    never treated as independence)."""
    if len(pairs) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(pairs)} common observations < '
            f'{MIN_COMMON_OBSERVATIONS} (C-07)'
        )
    xs, ys = [], []
    for x, y in pairs:
        x, y = float(x), float(y)
        if not (math.isfinite(x) and math.isfinite(y)):
            raise InvalidObservationError('NaN/inf in return observations')
        xs.append(x)
        ys.append(y)
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    syy = sum((y - mean_y) ** 2 for y in ys)
    if sxx == 0.0 or syy == 0.0:
        raise ZeroVarianceError('zero variance: correlation is undefined')
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def ensure_correlation_allowed(r, threshold=CORRELATION_THRESHOLD,
                               label=''):
    """C-06: violation iff r > threshold (strictly, on the unrounded
    value). r == threshold passes; the constraint applies to r, not |r|."""
    if r > float(threshold):
        raise ConstraintViolationError(
            f'correlation {r:.6f} above threshold {threshold} '
            f'{label} (C-06)'.strip()
        )


def validate_versions_correlation(versions, lookback_bars=LOOKBACK_BARS,
                                  pair_id=None, *, now_utc=None, settings=None,
                                  approved_protocols=None):
    """C-06/C-07 over all unordered participant pairs.

    ``versions`` may be unordered; the deterministic order is
    (strategy.key, version_number). Returns {(key_a, key_b): r} for
    evidence. Raises on insufficient overlap, zero variance, invalid
    observations or threshold violation."""
    ordered = sorted(
        versions, key=lambda v: (v.strategy.key, v.version_number)
    )
    if pair_id is None and ordered:
        resolved_pairs = {
            _resolved_pair_id(v.pk, None)[0] for v in ordered
        }
        if len(resolved_pairs) > 1:
            raise InvalidObservationError(
                'mixed pairs across versions: pair_id must be explicit'
            )
        pair_id = next(iter(resolved_pairs))
    series = {
        v.pk: aligned_return_series(
            v.pk, lookback_bars=lookback_bars, pair_id=pair_id,
            now_utc=now_utc, settings=settings,
            approved_protocols=approved_protocols,
        )
        for v in ordered
    }
    results = {}
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            a, b = ordered[i], ordered[j]
            label = (
                f'({a.strategy.key} v{a.version_number} × '
                f'{b.strategy.key} v{b.version_number})'
            )
            pairs = align_series(series[a.pk], series[b.pk])
            r = pearson_r(pairs)
            ensure_correlation_allowed(r, label=label)
            results[(a.strategy.key, b.strategy.key)] = r
    return results


# ---------------------------------------------------------------------------
# B2-4: M2 inverse volatility
# ---------------------------------------------------------------------------

def sample_volatility(returns):
    """Sample volatility σ of a 1h net-return series (ddof=1), float64.

    Fail-closed: < MIN_COMMON_OBSERVATIONS values → InsufficientOverlapError;
    NaN/inf → InvalidObservationError; zero variance (σ = 0) →
    ZeroVarianceError — inverse-vol weighting is undefined then (M2-ZERO).
    """
    values = list(returns)
    if len(values) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(values)} observations < {MIN_COMMON_OBSERVATIONS}'
        )
    xs = [float(v) for v in values]
    if not all(math.isfinite(x) for x in xs):
        raise InvalidObservationError('NaN/inf in return observations')
    n = len(xs)
    mean = sum(xs) / n
    variance = sum((x - mean) ** 2 for x in xs) / (n - 1)
    if variance <= 0.0:
        raise ZeroVarianceError('zero variance: sigma = 0 (M2-ZERO)')
    return math.sqrt(variance)


def _sigma_decimal(s):
    d = s if isinstance(s, Decimal) else Decimal(str(s))
    if d.is_nan() or d.is_infinite() or d < 0:
        raise InvalidObservationError(f'invalid sigma: {s}')
    if d == 0:
        raise ZeroVarianceError(f'sigma = 0: inverse-vol undefined (M2-ZERO)')
    return d


def inverse_volatility_weights(sigmas, *, min_strategies, max_strategies,
                               min_weight=CONST_WEIGHT_MIN, max_weight):
    """M2 inverse volatility: a_i = 1/σ_i, w_i = a_i / Σa.

    Raw weights are scaled to sum 1 and largest-remainder rounded to 4dp;
    bounds and the exact unit sum are re-checked after rounding (no
    clipping). Participant count constraints (C-04/C-05) apply as in M1.
    """
    sigmas = [_sigma_decimal(s) for s in sigmas]
    if not sigmas:
        raise ConstraintViolationError('empty sigma vector')
    validate_participant_count(
        len(sigmas), min_strategies, max_strategies, max_weight
    )
    a = [Decimal(1) / s for s in sigmas]
    weights = largest_remainder_round(a)
    validate_weight_bounds(weights, min_weight, max_weight)
    validate_weight_sum(weights)
    return weights


def m2_weights_from_versions(versions, *, min_strategies, max_strategies,
                             min_weight=CONST_WEIGHT_MIN, max_weight,
                             lookback_bars=LOOKBACK_BARS, pair_id=None,
                             now_utc=None, settings=None,
                             approved_protocols=None):
    """M2 over StrategyVersions using strict B2-validated observations only.

    Each version's σ is computed on its own last `lookback_bars` 1h
    observations — M2 needs no cross-version alignment (no covariance).
    Returns (ordered_versions, weights, sigmas) in deterministic
    (strategy.key, version_number) order. No database writes.
    """
    ordered = sorted(
        versions, key=lambda v: (v.strategy.key, v.version_number)
    )
    sigmas = []
    for v in ordered:
        series = aligned_return_series(
            v.pk, lookback_bars=lookback_bars, pair_id=pair_id,
            now_utc=now_utc, settings=settings,
            approved_protocols=approved_protocols,
        )
        sigmas.append(sample_volatility([value for _, value in series]))
    weights = inverse_volatility_weights(
        sigmas, min_strategies=min_strategies, max_strategies=max_strategies,
        min_weight=min_weight, max_weight=max_weight,
    )
    return ordered, weights, sigmas


# ---------------------------------------------------------------------------
# B2-5: M3 ERC and M4 minimum variance
# (M5 maximum diversification is NOT implemented: the declared algorithm in
# proposal §6.4 does not reproduce its own declared test vector — see the
# B2-5 report; no solution was invented for it.)
# ---------------------------------------------------------------------------

COV_REG_LAMBDA = 1e-8


def _mat_vec(matrix, vector):
    return [
        sum(row[j] * vector[j] for j in range(len(vector))) for row in matrix
    ]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def regularize_cov(cov, lam=COV_REG_LAMBDA):
    """Σ_reg = Σ + λ·I, λ = 1e-8."""
    n = len(cov)
    return [
        [cov[i][j] + (lam if i == j else 0.0) for j in range(n)]
        for i in range(n)
    ]


def aligned_b2_windows(versions, lookback_bars=LOOKBACK_BARS,
                       pair_id=None, *, now_utc=None, settings=None,
                       approved_protocols=None, end_ts=None):
    """Load strict B2 windows for all participants sharing one pair/end_ts.

    Returns (ordered_versions, windows, timestamps, rows). All windows end at
    the same ``end_ts`` (explicit or min latest valid timestamp); the common
    timestamps are the exact contiguous tail intersection (full calendar grid
    without gaps); fewer than MIN_COMMON_OBSERVATIONS fails closed.
    """
    ordered = sorted(
        versions, key=lambda v: (v.strategy.key, v.version_number)
    )
    if not ordered:
        return ordered, [], [], []
    now = now_utc or timezone.now()
    resolved = []
    for v in ordered:
        resolved_pair, source_result_id = _resolved_pair_id(v.pk, pair_id)
        resolved.append((resolved_pair, source_result_id))
    pairs = {pair for pair, _ in resolved}
    if len(pairs) > 1:
        raise InvalidObservationError(
            'mixed pairs across versions: pair_id must be explicit'
        )
    common_pair = next(iter(pairs))
    kwargs = _window_args(lookback_bars)

    def _load(win_end=None):
        windows = []
        for v, (_, source_result_id) in zip(ordered, resolved):
            try:
                window = load_b2_window(
                    strategy_version_id=v.pk,
                    pair_id=common_pair,
                    period='1h',
                    end_ts=win_end,
                    source_result_id=source_result_id,
                    now_utc=now,
                    settings=settings,
                    approved_protocols=approved_protocols,
                    **kwargs,
                )
            except B2QueryError as exc:
                _map_b2_error(exc)
            windows.append(window)
        return windows

    windows = _load(end_ts)
    if end_ts is None and windows:
        common_end = min(w.end_ts for w in windows)
        if any(w.end_ts != common_end for w in windows):
            windows = _load(common_end)
    timestamps = [ts for ts in windows[0].timestamps]
    if windows:
        maps = [
            dict(zip(w.timestamps, w.values)) for w in windows
        ]
        for w in windows:
            if w.end_ts != windows[0].end_ts:
                raise InvalidObservationError('mixed end_ts across versions')
        timestamps = sorted(
            set(windows[0].timestamps).intersection(
                *[set(w.timestamps) for w in windows[1:]]
            )
        )
        if timestamps:
            for a, b in zip(timestamps, timestamps[1:]):
                if b - a != timedelta(hours=1):
                    raise InvalidObservationError(
                        'non-contiguous common observation grid'
                    )
        if len(timestamps) < MIN_COMMON_OBSERVATIONS:
            raise InsufficientOverlapError(
                f'only {len(timestamps)} common observations < '
                f'{MIN_COMMON_OBSERVATIONS}'
            )
        rows = [tuple(m[ts] for m in maps) for ts in timestamps]
    else:
        rows = []
    return ordered, windows, timestamps, rows


def aligned_observation_matrix(versions, lookback_bars=LOOKBACK_BARS,
                               pair_id=None, with_timestamps=False, *,
                               now_utc=None, settings=None,
                               approved_protocols=None, end_ts=None):
    """Strict B2 inner join of 1h observations across all versions on exact
    UTC timestamps. Returns (ordered_versions, rows) where each row is a tuple
    of Decimal net_return values in deterministic version order
    (strategy.key, version_number). With ``with_timestamps=True`` also returns
    the aligned timestamp list as a third element."""
    ordered, _windows, timestamps, rows = aligned_b2_windows(
        versions, lookback_bars=lookback_bars, pair_id=pair_id,
        now_utc=now_utc, settings=settings,
        approved_protocols=approved_protocols, end_ts=end_ts,
    )
    if with_timestamps:
        return ordered, rows, timestamps
    return ordered, rows


def covariance_from_aligned(rows):
    """Σ_ij = cov(r_i, r_j) with ddof=0 over aligned rows; returns
    (sigmas, cov) in float64. Fail-closed: < MIN_COMMON_OBSERVATIONS rows →
    InsufficientOverlapError; NaN/inf → InvalidObservationError; zero
    variance of any column → ZeroVarianceError."""
    if len(rows) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(rows)} common observations < {MIN_COMMON_OBSERVATIONS}'
        )
    n = len(rows[0])
    cols = [[float(row[i]) for row in rows] for i in range(n)]
    for col in cols:
        if not all(math.isfinite(x) for x in col):
            raise InvalidObservationError('NaN/inf in return observations')
    t = len(rows)
    means = [sum(col) / t for col in cols]
    variances = [
        sum((x - means[i]) ** 2 for x in cols[i]) / t for i in range(n)
    ]
    if any(v <= 0.0 for v in variances):
        raise ZeroVarianceError('zero variance in an aligned return series')
    cov = [
        [
            sum(
                (cols[i][k] - means[i]) * (cols[j][k] - means[j])
                for k in range(t)
            ) / t
            for j in range(n)
        ]
        for i in range(n)
    ]
    sigmas = [math.sqrt(variances[i]) for i in range(n)]
    return sigmas, cov


def _erc_coordinate_descent(cov_reg, damping=0.5, max_iter=20000,
                            tol=1e-12):
    """Deterministic cyclic coordinate descent on
    f(w) = ½ wᵀΣw − Σ b_i ln w_i with b_i = 1/N: exact coordinate
    minimization (positive root of a·x² + c·x − b_i = 0) with damping.
    Returns the unnormalized positive solution."""
    n = len(cov_reg)
    b = [1.0 / n] * n
    w = [1.0 / n] * n
    for _ in range(max_iter):
        max_delta = 0.0
        for i in range(n):
            a = cov_reg[i][i]
            c = sum(cov_reg[i][j] * w[j] for j in range(n) if j != i)
            x = (-c + math.sqrt(c * c + 4.0 * a * b[i])) / (2.0 * a)
            new = w[i] + damping * (x - w[i])
            max_delta = max(max_delta, abs(new - w[i]))
            w[i] = new
        if max_delta < tol:
            return w
    raise ConstraintViolationError('M3 ERC coordinate descent did not converge')


def erc_weights(cov_reg, *, min_strategies, max_strategies,
                min_weight=CONST_WEIGHT_MIN, max_weight):
    """M3 equal risk contribution: w_i·(Σw)_i = 1/N for all i.

    Note: w_i ∝ 1/σ_i is NOT ERC under non-zero covariance. Raw solution
    is normalized and largest-remainder rounded to 4dp; bounds and the
    exact unit sum are re-checked after rounding (no clipping)."""
    n = len(cov_reg)
    if n == 0:
        raise ConstraintViolationError('empty covariance matrix')
    validate_participant_count(n, min_strategies, max_strategies, max_weight)
    raw = _erc_coordinate_descent(cov_reg)
    weights = largest_remainder_round(raw)
    validate_weight_bounds(weights, min_weight, max_weight)
    validate_weight_sum(weights)
    return weights


def _max_eigenvalue(cov_reg, power_iters=100):
    """Largest eigenvalue by power iteration, fixed 100 iterations,
    deterministic start vector."""
    n = len(cov_reg)
    v = [1.0 / math.sqrt(n)] * n
    for _ in range(power_iters):
        tv = _mat_vec(cov_reg, v)
        norm = math.sqrt(_dot(tv, tv))
        if norm == 0.0:
            raise ConstraintViolationError('M4 power iteration failed')
        v = [x / norm for x in tv]
    return _dot(v, _mat_vec(cov_reg, v))


def _min_variance_projected_gradient(cov_reg, lam=COV_REG_LAMBDA,
                                     max_iter=50000, tol=1e-12):
    """Deterministic projected gradient on ½ wᵀΣ_reg w with constant step
    η = 1/(L + λ), L = max eigenvalue (power iteration, 100 iterations),
    projection onto {Σw = 1} after each step. Start w_i = 1/N."""
    n = len(cov_reg)
    L = _max_eigenvalue(cov_reg)
    eta = 1.0 / (L + lam)
    w = [1.0 / n] * n
    for _ in range(max_iter):
        grad = _mat_vec(cov_reg, w)
        new = [w[i] - eta * grad[i] for i in range(n)]
        s = sum(new)
        new = [x - (s - 1.0) / n for x in new]
        delta = max(abs(new[i] - w[i]) for i in range(n))
        w = new
        if delta < tol:
            return w
    raise ConstraintViolationError('M4 projected gradient did not converge')


def min_variance_weights(cov_reg, *, min_strategies, max_strategies,
                         min_weight=CONST_WEIGHT_MIN, max_weight):
    """M4 minimum variance: argmin wᵀΣ_reg w subject to Σw = 1.

    Projection/clipping onto the box [min, max] is NOT applied
    automatically: a solution violating the bounds raises
    ConstraintViolationError (active-boundary vectors)."""
    n = len(cov_reg)
    if n == 0:
        raise ConstraintViolationError('empty covariance matrix')
    validate_participant_count(n, min_strategies, max_strategies, max_weight)
    raw = _min_variance_projected_gradient(cov_reg)
    weights = largest_remainder_round(raw)
    validate_weight_bounds(weights, min_weight, max_weight)
    validate_weight_sum(weights)
    return weights


def _cov_from_versions(versions, lookback_bars, pair_id, *, now_utc=None,
                       settings=None, approved_protocols=None):
    ordered, rows = aligned_observation_matrix(
        versions, lookback_bars, pair_id,
        now_utc=now_utc, settings=settings,
        approved_protocols=approved_protocols,
    )
    sigmas, cov = covariance_from_aligned(rows)
    return ordered, sigmas, regularize_cov(cov)


def m3_erc_from_versions(versions, *, min_strategies, max_strategies,
                         min_weight=CONST_WEIGHT_MIN, max_weight,
                         lookback_bars=LOOKBACK_BARS, pair_id=None,
                         now_utc=None, settings=None, approved_protocols=None):
    """M3 ERC over StrategyVersions from strict B2 observations (aligned 1h
    inner join, ddof=0 covariance, Σ_reg = Σ + 1e-8·I). No DB writes."""
    ordered, _, cov_reg = _cov_from_versions(
        versions, lookback_bars, pair_id,
        now_utc=now_utc, settings=settings,
        approved_protocols=approved_protocols,
    )
    weights = erc_weights(
        cov_reg, min_strategies=min_strategies, max_strategies=max_strategies,
        min_weight=min_weight, max_weight=max_weight,
    )
    return ordered, weights


def m4_min_variance_from_versions(versions, *, min_strategies, max_strategies,
                                  min_weight=CONST_WEIGHT_MIN, max_weight,
                                  lookback_bars=LOOKBACK_BARS, pair_id=None,
                                  now_utc=None, settings=None,
                                  approved_protocols=None):
    """M4 minimum variance over StrategyVersions (same Σ as M3).
    Box projection/clipping is NOT applied: bound violations raise
    ConstraintViolationError. No DB writes."""
    ordered, _, cov_reg = _cov_from_versions(
        versions, lookback_bars, pair_id,
        now_utc=now_utc, settings=settings,
        approved_protocols=approved_protocols,
    )
    weights = min_variance_weights(
        cov_reg, min_strategies=min_strategies, max_strategies=max_strategies,
        min_weight=min_weight, max_weight=max_weight,
    )
    return ordered, weights
