"""Observation window rules for strategy-level return series (M2–M5).

All window reads delegate to the strict B2 loader (validated sealed source,
mandatory pair/period='1h', exact contiguous calendar grid, future/stale
fail-closed). Provides:
- LOOKBACK_BARS = 720 (30 calendar days of 1h closed bars)
- MIN_COMMON_OBSERVATIONS = 30 (minimum overlapping observations)
- Inner join by exact UTC timestamp
- Fail-closed error types: InsufficientOverlapError, ZeroVarianceError, InvalidObservationError
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import List, Optional, Tuple

from apps.strategies.b2_observations import B2QueryError, load_b2_window
from apps.strategies.models import StrategyReturnObservation
from apps.strategies.oos_contract import OBS_SCHEMA_VERSION

# Window constants
LOOKBACK_BARS: int = 720  # 30 calendar days × 24 hours = 720 bars of 1h period
MIN_COMMON_OBSERVATIONS: int = 30  # minimum overlapping observations required


class InsufficientOverlapError(ValueError):
    """Raised when fewer than MIN_COMMON_OBSERVATIONS observations overlap.

    Fail-closed: methods M2–M5 must not proceed when fewer than 30 common
    observations are available for the lookback window.
    """


class ZeroVarianceError(ValueError):
    """Raised when all observation net_returns are identical (variance = 0).

    Fail-closed: DSR computation requires genuine variance; zero-variance
    series are treated as flat (no edge) and rejected at the gate.
    """


class InvalidObservationError(ValueError):
    """Raised when an observation contains NaN, inf, or otherwise invalid data.

    Fail-closed: any NaN/inf in the return series invalidates the entire
    computation; callers must filter or reject such observations.
    """


_INSUFFICIENT_B2_CODES = {
    'NO_VALIDATED_OBSERVATIONS', 'INCOMPLETE_WINDOW', 'INSUFFICIENT_WINDOW',
    'INCOMPLETE_720_WINDOW',
}
_INVALID_B2_CODES = {
    'PAIR_ID_AMBIGUOUS', 'MIXED_SOURCES', 'MIXED_PROVENANCE',
    'PAIR_SCOPE_MISMATCH', 'PROVENANCE_HASH_MISMATCH',
    'SOURCE_EVIDENCE_MISMATCH', 'INVALID_OBSERVATION',
    'DUPLICATE_TIMESTAMP', 'OBSERVATION_NOT_HOUR_ALIGNED',
    'END_TS_NOT_HOUR_ALIGNED',
}


def _fetch_observations(
    strategy_version_id: int,
    pair_id: int,
    lookback_start: datetime,
    lookback_end: datetime,
) -> List[StrategyReturnObservation]:
    """Legacy range lookup kept for diagnostics; B2/PAPER must use loader."""
    return list(
        StrategyReturnObservation.objects.filter(
            strategy_version_id=strategy_version_id,
            pair_id=pair_id,
            period="1h",
            observation_schema_version=OBS_SCHEMA_VERSION,
            timestamp__gte=lookback_start,
            timestamp__lt=lookback_end,
        )
        .order_by("timestamp")
        .all()
    )


def _check_variance(observations: List[StrategyReturnObservation]) -> None:
    """Fail-closed: raise ZeroVarianceError if all net_returns are identical.

    Zero variance means no statistical edge; DSR cannot be computed meaningfully.
    """
    if not observations:
        return  # handled by overlap check separately
    returns = [float(o.net_return) for o in observations]
    if len(set(returns)) <= 1:
        raise ZeroVarianceError(
            f"Zero variance in {len(observations)} observations: "
            f"all net_return values are identical ({returns[0] if returns else 'N/A'})"
        )


def _check_for_invalid(observations: List[StrategyReturnObservation]) -> None:
    """Fail-closed: raise InvalidObservationError if any observation has NaN/inf data."""
    for o in observations:
        try:
            if not isfinite(float(o.net_return)):
                raise InvalidObservationError(
                    f"Invalid net_return (NaN/inf) in observation id={o.id}, "
                    f"strategy_version_id={o.strategy_version_id}"
                )
        except (ValueError, TypeError):
            raise InvalidObservationError(
                f"Invalid net_return (NaN/inf) in observation id={o.id}"
            )
        if o.equity_before is not None and o.equity_before <= 0:
            raise InvalidObservationError(
                f"Invalid equity_before (<=0) in observation id={o.id}"
            )
        if o.equity_after is not None and o.equity_after <= 0:
            raise InvalidObservationError(
                f"Invalid equity_after (<=0) in observation id={o.id}"
            )


def compute_series_for_strategy_pair(
    strategy_version_id: int,
    pair_id: int,
    lookback_days: int = 30,
    *,
    now_utc: datetime | None = None,
    settings=None,
    approved_protocols=None,
) -> Tuple[List, int]:
    """Compute the strategy+pair return series within the lookback window.

    Returns:
        (returns_list, common_count) where:
        - returns_list: list of Decimal net_return values, ordered by timestamp
        - common_count: number of overlapping observations in the window

    Raises:
        InsufficientOverlapError: if common_count < MIN_COMMON_OBSERVATIONS
        ZeroVarianceError: if all returns are identical
        InvalidObservationError: if any observation has invalid data
    """
    now = now_utc or datetime.now(timezone.utc)
    hours = int(lookback_days) * 24
    kwargs = {}
    if hours < LOOKBACK_BARS:
        kwargs = {
            'window_hours': hours,
            'allow_research_window': True,
        }
    try:
        window = load_b2_window(
            strategy_version_id=strategy_version_id,
            pair_id=pair_id,
            period='1h',
            now_utc=now,
            settings=settings,
            approved_protocols=approved_protocols,
            **kwargs,
        )
    except B2QueryError as exc:
        code = getattr(exc, 'code', '')
        if code in _INSUFFICIENT_B2_CODES:
            raise InsufficientOverlapError(str(exc)) from exc
        if code in _INVALID_B2_CODES:
            raise InvalidObservationError(str(exc)) from exc
        raise

    values = list(window.values)
    common_count = len(values)
    if common_count < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f"Insufficient common observations: {common_count} < "
            f"MIN_COMMON_OBSERVATIONS={MIN_COMMON_OBSERVATIONS}. "
            f"Cannot proceed with M2–M5 methods."
        )
    floats = []
    for value in values:
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise InvalidObservationError(
                "Invalid net_return in validated B2 window")
        if not isfinite(f):
            raise InvalidObservationError(
                "Invalid net_return (NaN/inf) in validated B2 window")
        floats.append(f)
    if len(set(floats)) <= 1:
        raise ZeroVarianceError(
            f"Zero variance in {common_count} observations: "
            f"all net_return values are identical ({floats[0] if floats else 'N/A'})"
        )
    return [value for value in values], common_count


def inner_join_observations(
    strategy_version_id: int,
    pair_id: int,
    timestamp: datetime,
    period: str = "1h",
) -> Optional[StrategyReturnObservation]:
    """Inner join: fetch the unique obs-v2 observation for a given key.

    Returns the single matching observation, or None if no match exists.
    Legacy/quarantine rows (no obs-v2 provenance) are ignored.
    """
    if period != "1h":
        raise InvalidObservationError("Only 1h period is supported")
    obs = (
        StrategyReturnObservation.objects.filter(
            strategy_version_id=strategy_version_id,
            pair_id=pair_id,
            timestamp=timestamp,
            period=period,
            observation_schema_version=OBS_SCHEMA_VERSION,
        )
        .order_by("timestamp")
    )

    count = obs.count()
    if count == 0:
        return None
    if count > 1:
        raise InvalidObservationError(
            f"Multiple observations match unique constraint for "
            f"(strategy_version_id={strategy_version_id}, pair_id={pair_id}, "
            f"timestamp={timestamp}, period={period}). "
            f"Unique constraint breach: {count} observations found."
        )
    return obs.first()
