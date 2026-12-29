"""Standalone M5-2B Standard Maximum Diversification computation.

This module deliberately does not register M5 in PortfolioService and does not
perform allocation writes.  The public database entry point is added separately
from the pure mathematical layer; all core arithmetic follows the approved
M5-2B specification using exact Fraction values and a pinned Decimal(50) DR
pipeline.

The optimizer is a deterministic discrete local optimizer. It does not guarantee
a global optimum or continuous local stationarity; fixed delta and the stopping
tolerance can make results sensitive to delta, pair order and the initial vector.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from typing import Callable

from django.utils import timezone

from apps.strategies.b2_observations import (
    B2QueryError,
    load_b2_window,
    resolve_b2_scope,
)
from apps.strategies.models import StrategyReturnObservation  # noqa: F401 (B2-0 source marker)
from apps.strategies.portfolio_alloc import (
    LOOKBACK_BARS,
    MIN_COMMON_OBSERVATIONS,
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
)


M5_MIN_WEIGHT = Fraction(1, 20)
M5_MAX_WEIGHT = Fraction(2, 5)
M5_DELTA = Fraction(1, 10000)
M5_REGULARIZATION = Fraction(1, 100000000)
M5_QUANTUM = Fraction(1, 10000)
M5_MAX_PASSES = 20000
M5_TOL = Decimal('1e-10')
M5_CONVERGENCE_MESSAGE = 'M5 did not converge within 20000 passes'

_DECIMAL_MIN_WEIGHT = Decimal('0.05')
_DECIMAL_MAX_WEIGHT = Decimal('0.40')
_DECIMAL_QUANTUM = Decimal('0.0001')
_DECIMAL_UNIT_SUM = Decimal('1.0000')


@dataclass(frozen=True)
class _M5Computation:
    raw_weights: tuple[Fraction, ...]
    weights: tuple[Decimal, ...]
    raw_dr_std: Decimal
    dr_std: Decimal
    passes: int


@dataclass(frozen=True)
class _ObservationRow:
    timestamp: datetime
    net_return: Decimal
    pair_id: int


@dataclass(frozen=True)
class M5Result:
    ordered_versions: tuple
    raw_weights: tuple[Fraction, ...]
    weights: tuple[Decimal, ...]
    raw_dr_std: Decimal
    dr_std: Decimal
    passes: int
    common_observations: int
    timestamps: tuple[datetime, ...]


def _to_fraction(value):
    if isinstance(value, Fraction):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise InvalidObservationError('NaN/inf in exact-rational input')
        return Fraction(value)
    if isinstance(value, int):
        return Fraction(value)
    raise InvalidObservationError('exact-rational input must be Decimal or Fraction')


def _fraction_matrix(matrix):
    try:
        rows = [[_to_fraction(value) for value in row] for row in matrix]
    except (TypeError, ValueError) as exc:
        raise InvalidObservationError('invalid covariance matrix') from exc
    if not rows or any(len(row) != len(rows) for row in rows):
        raise InvalidObservationError('covariance matrix must be non-empty and square')
    n = len(rows)
    for i in range(n):
        for j in range(i + 1, n):
            if rows[i][j] != rows[j][i]:
                raise InvalidObservationError('covariance matrix must be symmetric')
    return rows


def _decimal50(value):
    value = _to_fraction(value)
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        return Decimal(value.numerator) / Decimal(value.denominator)


def _validate_raw_diagonal(matrix):
    for i in range(len(matrix)):
        variance = matrix[i][i]
        if variance < 0:
            raise InvalidObservationError('negative raw variance in M5 covariance')
        if variance == 0:
            raise ZeroVarianceError('zero raw variance in M5 covariance')


def _sigmas_from_covariance(covariance):
    matrix = _fraction_matrix(covariance)
    _validate_raw_diagonal(matrix)
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        return [_decimal50(matrix[i][i]).sqrt() for i in range(len(matrix))]


def _exact_covariance(rows):
    rows = list(rows)
    if len(rows) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(rows)} common observations < {MIN_COMMON_OBSERVATIONS}'
        )
    if not rows or not rows[0]:
        raise InvalidObservationError('empty aligned return matrix')
    n = len(rows[0])
    if any(len(row) != n for row in rows):
        raise InvalidObservationError('inconsistent aligned return row lengths')
    exact_rows = []
    for row in rows:
        exact_row = []
        for value in row:
            if not isinstance(value, Decimal) or not value.is_finite():
                raise InvalidObservationError('NaN/inf or non-Decimal return value')
            exact_row.append(Fraction(value))
        exact_rows.append(exact_row)
    t = len(exact_rows)
    means = [
        sum((row[i] for row in exact_rows), Fraction(0)) / t
        for i in range(n)
    ]
    covariance = [
        [
            sum(
                (
                    (row[i] - means[i]) * (row[j] - means[j])
                    for row in exact_rows
                ),
                Fraction(0),
            ) / t
            for j in range(n)
        ]
        for i in range(n)
    ]
    _validate_raw_diagonal(covariance)
    return covariance


def _regularize_exact(covariance):
    matrix = _fraction_matrix(covariance)
    return [
        [
            matrix[i][j] + (M5_REGULARIZATION if i == j else Fraction(0))
            for j in range(len(matrix))
        ]
        for i in range(len(matrix))
    ]


def _ldlt_positive_definite(matrix):
    try:
        a = _fraction_matrix(matrix)
    except InvalidObservationError:
        return False
    n = len(a)
    l = [[Fraction(0) for _ in range(n)] for _ in range(n)]
    d = [Fraction(0) for _ in range(n)]
    for k in range(n):
        d[k] = a[k][k] - sum(
            (l[k][p] * l[k][p] * d[p] for p in range(k)), Fraction(0)
        )
        if d[k] <= 0:
            return False
        l[k][k] = Fraction(1)
        for i in range(k + 1, n):
            l[i][k] = (
                a[i][k]
                - sum(
                    (l[i][p] * l[k][p] * d[p] for p in range(k)),
                    Fraction(0),
                )
            ) / d[k]
    return True


def _check_feasibility(n, min_weight=M5_MIN_WEIGHT, max_weight=M5_MAX_WEIGHT):
    if not isinstance(n, int) or n <= 0:
        raise ConstraintViolationError('M5 requires a non-empty participant list')
    minimum = _to_fraction(min_weight)
    maximum = _to_fraction(max_weight)
    if minimum > maximum or n * minimum > 1 or n * maximum < 1:
        raise ConstraintViolationError(
            f'infeasible M5 bounds for N={n}: '
            f'N*min={n * minimum}, N*max={n * maximum}'
        )


def _dr_std(weights, sigmas, covariance_reg):
    weights = list(weights)
    sigmas = list(sigmas)
    covariance_reg = _fraction_matrix(covariance_reg)
    n = len(weights)
    if n == 0 or len(sigmas) != n or len(covariance_reg) != n:
        raise ConstraintViolationError('inconsistent M5 DR dimensions')
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        decimal_weights = [_decimal50(weight) for weight in weights]
        decimal_cov = [
            [_decimal50(covariance_reg[i][j]) for j in range(n)]
            for i in range(n)
        ]
        decimal_sigmas = [
            sigma if isinstance(sigma, Decimal) else _decimal50(sigma)
            for sigma in sigmas
        ]
        numerator = Decimal(0)
        for i in range(n):
            numerator += decimal_weights[i] * decimal_sigmas[i]
        quadratic = Decimal(0)
        for i in range(n):
            for j in range(n):
                term = (
                    decimal_weights[i] * decimal_cov[i][j]
                ) * decimal_weights[j]
                quadratic += term
        if quadratic <= 0 or numerator <= 0:
            raise ConstraintViolationError('M5 DR requires positive numerator and variance')
        return numerator / quadratic.sqrt()


def _valid_pair_candidates(
    weights, i, j, delta=M5_DELTA,
    min_weight=M5_MIN_WEIGHT, max_weight=M5_MAX_WEIGHT,
):
    weights = [_to_fraction(weight) for weight in weights]
    delta = _to_fraction(delta)
    minimum = _to_fraction(min_weight)
    maximum = _to_fraction(max_weight)
    if i == j or i < 0 or j < 0 or i >= len(weights) or j >= len(weights):
        raise ConstraintViolationError('invalid M5 pair indices')
    candidates = []
    for first_direction in (True, False):
        candidate = list(weights)
        if first_direction:
            candidate[i] += delta
            candidate[j] -= delta
        else:
            candidate[i] -= delta
            candidate[j] += delta
        if all(minimum <= weight <= maximum for weight in candidate):
            candidates.append(candidate)
    return candidates


def _select_pair_candidate(current, candidates, dr_evaluator: Callable):
    current = tuple(current)
    current_dr = dr_evaluator(current)
    scored = [(tuple(candidate), dr_evaluator(tuple(candidate))) for candidate in candidates]
    max_dr = max([current_dr] + [dr for _, dr in scored])
    if max_dr <= current_dr:
        return current, current_dr
    improving = [
        candidate
        for candidate, dr in scored
        if dr == max_dr and dr > current_dr
    ]
    if not improving:
        return current, current_dr
    return min(improving), max_dr


def _convergence_message(max_passes):
    if max_passes == M5_MAX_PASSES:
        return M5_CONVERGENCE_MESSAGE
    return f'M5 did not converge within {max_passes} passes'


def _coordinate_ascent(
    covariance_reg, sigmas, *, min_weight=M5_MIN_WEIGHT,
    max_weight=M5_MAX_WEIGHT, delta=M5_DELTA,
    max_passes=M5_MAX_PASSES, tol=M5_TOL,
):
    covariance_reg = _fraction_matrix(covariance_reg)
    n = len(covariance_reg)
    _check_feasibility(n, min_weight, max_weight)
    if not isinstance(max_passes, int) or max_passes <= 0:
        raise ConstraintViolationError('M5 max_passes must be positive')
    minimum = _to_fraction(min_weight)
    maximum = _to_fraction(max_weight)
    delta = _to_fraction(delta)
    weights = [Fraction(1, n) for _ in range(n)]
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        current_dr = _dr_std(weights, sigmas, covariance_reg)
        for pass_number in range(1, max_passes + 1):
            start_dr = current_dr
            for i in range(n - 1):
                for j in range(i + 1, n):
                    candidates = _valid_pair_candidates(
                        weights, i, j, delta, minimum, maximum
                    )
                    if not candidates:
                        continue
                    chosen, chosen_dr = _select_pair_candidate(
                        tuple(weights),
                        [tuple(candidate) for candidate in candidates],
                        lambda vector: _dr_std(vector, sigmas, covariance_reg),
                    )
                    if chosen != tuple(weights):
                        weights = list(chosen)
                        current_dr = chosen_dr
            improvement = current_dr - start_dr
            if improvement < 0:
                raise ConstraintViolationError('negative M5 pass improvement')
            if improvement < tol:
                return weights, current_dr, pass_number
            if pass_number >= max_passes:
                raise ConstraintViolationError(_convergence_message(max_passes))


def _validate_rounded(weights):
    weights = list(weights)
    if not weights:
        raise ConstraintViolationError('empty rounded M5 weight vector')
    if any(
        not isinstance(weight, Decimal) or not weight.is_finite() or weight < 0
        for weight in weights
    ):
        raise ConstraintViolationError('invalid rounded M5 weight')
    if sum(weights, Decimal(0)) != _DECIMAL_UNIT_SUM:
        raise ConstraintViolationError('rounded M5 weights must sum exactly to 1.0000')
    if any(
        weight < _DECIMAL_MIN_WEIGHT or weight > _DECIMAL_MAX_WEIGHT
        for weight in weights
    ):
        raise ConstraintViolationError('rounded M5 weight violates [0.05, 0.40]')


def _round_largest_remainder_exact(raw_weights):
    raw_weights = [_to_fraction(weight) for weight in raw_weights]
    if not raw_weights:
        raise ConstraintViolationError('empty raw M5 weight vector')
    if any(weight < 0 for weight in raw_weights) or sum(raw_weights, Fraction(0)) != 1:
        raise ConstraintViolationError('raw M5 weights must be non-negative and sum to 1')
    scaled = [weight / M5_QUANTUM for weight in raw_weights]
    floors = [value.numerator // value.denominator for value in scaled]
    remainders = [scaled[i] - floors[i] for i in range(len(scaled))]
    units = 10000 - sum(floors)
    if units < 0 or units > len(raw_weights):
        raise ConstraintViolationError('invalid M5 largest-remainder unit count')
    order = sorted(range(len(raw_weights)), key=lambda i: (-remainders[i], i))
    awards = [0] * len(raw_weights)
    for i in order[:units]:
        awards[i] = 1
    rounded_fractions = [
        Fraction(floors[i] + awards[i], 10000) for i in range(len(raw_weights))
    ]
    with localcontext() as context:
        context.prec = 50
        context.rounding = ROUND_HALF_EVEN
        rounded = [
            (Decimal(value.numerator) / Decimal(value.denominator)).quantize(
                _DECIMAL_QUANTUM, rounding=ROUND_HALF_EVEN
            )
            for value in rounded_fractions
        ]
    _validate_rounded(rounded)
    return rounded


def _compute_from_covariance(covariance, *, max_passes=M5_MAX_PASSES):
    covariance = _fraction_matrix(covariance)
    _check_feasibility(len(covariance))
    _validate_raw_diagonal(covariance)
    if not _ldlt_positive_definite(covariance):
        raise InvalidObservationError('singular or non-positive-definite raw covariance')
    regularized = _regularize_exact(covariance)
    if not _ldlt_positive_definite(regularized):
        raise InvalidObservationError('non-positive-definite regularized covariance')
    sigmas = _sigmas_from_covariance(covariance)
    raw, raw_dr, passes = _coordinate_ascent(
        regularized, sigmas, max_passes=max_passes
    )
    rounded = _round_largest_remainder_exact(raw)
    rounded_fractions = [_to_fraction(weight) for weight in rounded]
    rounded_dr = _dr_std(rounded_fractions, sigmas, regularized)
    return _M5Computation(
        raw_weights=tuple(raw),
        weights=tuple(rounded),
        raw_dr_std=raw_dr,
        dr_std=rounded_dr,
        passes=passes,
    )


def _version_label(version):
    return f'{version.strategy.key} v{version.version_number}'


def _validate_utc_timestamp(timestamp):
    if (
        not isinstance(timestamp, datetime)
        or timestamp.tzinfo is None
        or timestamp.utcoffset() != timedelta(0)
    ):
        raise InvalidObservationError('M5 observations must have exact UTC timestamps')


def _order_participants(versions):
    versions = list(versions)
    if not versions:
        raise ConstraintViolationError('M5 requires a non-empty participant list')
    identities = []
    for version in versions:
        try:
            identities.append((version.strategy.key, version.version_number))
        except (AttributeError, TypeError) as exc:
            raise InvalidObservationError('invalid M5 participant') from exc
    if len(set(identities)) != len(identities):
        raise InvalidObservationError('duplicate M5 participant version')
    return sorted(
        versions, key=lambda version: (version.strategy.key, version.version_number)
    )


def _validate_selected_rows(rows, version):
    rows = list(rows)
    if not rows:
        return
    pair_ids = {row.pair_id for row in rows}
    if len(pair_ids) > 1:
        raise InvalidObservationError(
            f'M5 multiple distinct pairs in selected window for {_version_label(version)}'
        )
    timestamps = [row.timestamp for row in rows]
    if len(set(timestamps)) != len(timestamps):
        raise InvalidObservationError(
            f'M5 duplicate timestamps in selected window for {_version_label(version)}'
        )
    for timestamp in timestamps:
        _validate_utc_timestamp(timestamp)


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


def _load_version_window(version, pair_id=None, *, end_ts=None,
                         lookback_bars=LOOKBACK_BARS, now_utc=None,
                         settings=None, approved_protocols=None):
    if pair_id is None:
        try:
            scope = resolve_b2_scope(version.pk, pair_id=None)
        except B2QueryError as exc:
            _map_b2_error(exc)
        pair_id = scope.pair_id
        source_result_id = scope.source_result_id
    else:
        source_result_id = None
    window_kwargs = {}
    if lookback_bars is not None and lookback_bars < LOOKBACK_BARS:
        window_kwargs = {
            'window_hours': int(lookback_bars),
            'allow_research_window': True,
        }
    try:
        window = load_b2_window(
            strategy_version_id=version.pk,
            pair_id=pair_id,
            period='1h',
            end_ts=end_ts,
            source_result_id=source_result_id,
            now_utc=now_utc or timezone.now(),
            settings=settings,
            approved_protocols=approved_protocols,
            **window_kwargs,
        )
    except B2QueryError as exc:
        _map_b2_error(exc)
    rows = tuple(
        _ObservationRow(
            timestamp=ts,
            net_return=value,
            pair_id=window.pair_id,
        )
        for ts, value in zip(window.timestamps, window.values)
    )
    _validate_selected_rows(rows, version)
    return rows


def _inner_join_windows(windows):
    windows = [list(window) for window in windows]
    if not windows:
        raise ConstraintViolationError('M5 requires at least one observation series')
    maps = []
    ends = []
    for rows in windows:
        if len({row.pair_id for row in rows}) > 1:
            raise InvalidObservationError('M5 cannot join multiple pairs in one series')
        mapping = {}
        for row in rows:
            _validate_utc_timestamp(row.timestamp)
            if row.timestamp in mapping:
                raise InvalidObservationError('duplicate M5 observation timestamp')
            mapping[row.timestamp] = row.net_return
        if mapping:
            stamps = sorted(mapping)
            for a, b in zip(stamps, stamps[1:]):
                if b - a != timedelta(hours=1):
                    raise InvalidObservationError(
                        'M5 observations must form a contiguous hourly grid')
            ends.append(stamps[-1])
        maps.append(mapping)
    if ends and len(set(ends)) > 1:
        raise InvalidObservationError(
            'M5 mixed end_ts across participant windows')
    common = set(maps[0])
    for mapping in maps[1:]:
        common.intersection_update(mapping)
    timestamps = sorted(common)
    if len(timestamps) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(timestamps)} common observations < '
            f'{MIN_COMMON_OBSERVATIONS}'
        )
    for a, b in zip(timestamps, timestamps[1:]):
        if b - a != timedelta(hours=1):
            raise InvalidObservationError(
                'M5 common observations must form a contiguous hourly grid')
    aligned_rows = [
        tuple(mapping[timestamp] for mapping in maps)
        for timestamp in timestamps
    ]
    return timestamps, aligned_rows


def m5_weights_from_versions(versions, *, pair_id=None, lookback_bars=LOOKBACK_BARS,
                             now_utc=None, settings=None,
                             approved_protocols=None):
    """Compute standalone M5 weights from strict B2-validated observations.

    This function is read-only and deliberately does not integrate with
    PortfolioService, allocation persistence, orders, LIVE or scheduler code.
    """
    ordered = _order_participants(versions)
    _check_feasibility(len(ordered))
    now = now_utc or timezone.now()
    windows = [
        _load_version_window(
            version, pair_id=pair_id, lookback_bars=lookback_bars,
            now_utc=now, settings=settings,
            approved_protocols=approved_protocols,
        )
        for version in ordered
    ]
    pair_ids = {
        row.pair_id for rows in windows for row in rows
    }
    if len(pair_ids) > 1:
        raise InvalidObservationError(
            'M5 mixed pairs across participant windows')
    common_pair = next(iter(pair_ids)) if pair_ids else pair_id
    if windows and all(windows):
        ends = [rows[-1].timestamp for rows in windows]
        common_end = min(ends)
        if any(end != common_end for end in ends):
            windows = [
                _load_version_window(
                    version,
                    pair_id=pair_id if pair_id is not None else common_pair,
                    end_ts=common_end,
                    lookback_bars=lookback_bars,
                    now_utc=now, settings=settings,
                    approved_protocols=approved_protocols,
                )
                for version in ordered
            ]
    timestamps, aligned_rows = _inner_join_windows(windows)
    covariance = _exact_covariance(aligned_rows)
    computation = _compute_from_covariance(covariance)
    return M5Result(
        ordered_versions=tuple(ordered),
        raw_weights=computation.raw_weights,
        weights=computation.weights,
        raw_dr_std=computation.raw_dr_std,
        dr_std=computation.dr_std,
        passes=computation.passes,
        common_observations=len(timestamps),
        timestamps=tuple(timestamps),
    )


__all__ = ['M5Result', 'm5_weights_from_versions']
