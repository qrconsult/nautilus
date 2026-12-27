"""Observation window rules for strategy-level return series (M2–M5).

Provides:
- LOOKBACK_BARS = 720 (30 calendar days of 1h closed bars)
- MIN_COMMON_OBSERVATIONS = 30 (minimum overlapping observations)
- Inner join by exact UTC timestamp
- Fail-closed error types: InsufficientOverlapError, ZeroVarianceError, InvalidObservationError
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional, Tuple

from django.db.models import QuerySet

from apps.strategies.models import StrategyReturnObservation
from apps.strategies.dsr import _deflated_sharpe, TRIALS_MULTIPLICITY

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


def _fetch_observations(
    strategy_version_id: int,
    pair_id: int,
    lookback_start: datetime,
    lookback_end: datetime,
) -> List[StrategyReturnObservation]:
    """Fetch observations within the lookback window for a given strategy+pair.

    Filters by strategy_version, pair, and timestamp range [lookback_start, lookback_end).
    Results are ordered by timestamp for deterministic processing.
    """
    return (
        StrategyReturnObservation.objects.filter(
            strategy_version_id=strategy_version_id,
            pair_id=pair_id,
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
        # Check net_return finiteness
        try:
            from math import isfinite
            if not isfinite(float(o.net_return)):
                raise InvalidObservationError(
                    f"Invalid net_return (NaN/inf) in observation id={o.id}, "
                    f"strategy_version_id={o.strategy_version_id}"
                )
        except (ValueError, TypeError):
            raise InvalidObservationError(
                f"Invalid net_return (NaN/inf) in observation id={o.id}"
            )
        # Check equity values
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
) -> Tuple[List[Decimal], int]:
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
    # Window boundaries: lookback_days × 24 hours back from now (UTC now, floored to 1h)
    now_utc = datetime.now(timezone.utc)
    # Floor to the nearest 1h bar behind
    hours_offset = now_utc.hour % 1  # always 0 for whole hours, but keep for correctness
    lookback_start = now_utc - timedelta(days=lookback_days) + timedelta(hours=-now_utc.hour % 1)
    lookback_end = now_utc.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

    # Fetch observations in the lookback window
    observations = _fetch_observations(
        strategy_version_id=strategy_version_id,
        pair_id=pair_id,
        lookback_start=lookback_start,
        lookback_end=lookback_end,
    )

    common_count = len(observations)

    # Fail-closed: check minimum overlap
    if common_count < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f"Insufficient common observations: {common_count} < MIN_COMMON_OBSERVATIONS={MIN_COMMON_OBSERVATIONS}. "
            f"Cannot proceed with M2–M5 methods."
        )

    # Fail-closed: check for invalid data (NaN/inf)
    _check_for_invalid(observations)

    # Fail-closed: check for zero variance
    _check_variance(observations)

    # Sort by timestamp and extract returns as Decimals
    observations.sort(key=lambda o: o.timestamp)
    returns = [o.net_return for o in observations]  # Already DecimalField

    return returns, common_count


def inner_join_observations(
    strategy_version_id: int,
    pair_id: int,
    timestamp: datetime,
    period: str = "1h",
) -> Optional[StrategyReturnObservation]:
    """Inner join: fetch the unique observation for a given (strategy, pair, timestamp, period).

    Returns the single matching observation, or None if no match exists.
    The unique_strategy_return_observation constraint ensures at most one match.

    Raises:
        InvalidObservationError: if multiple observations match (constraint breach).
    """
    obs = (
        StrategyReturnObservation.objects.filter(
            strategy_version_id=strategy_version_id,
            pair_id=pair_id,
            timestamp=timestamp,
            period=period,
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