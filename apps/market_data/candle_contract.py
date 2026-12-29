"""Pure semantic Candle contract validation (Phase 3 / MDF-CANDLE / P3-04).

This module is intentionally dependency-free: no Django ORM, no database, no
network and no mutation. It implements the semantic contract from notes 11/14/15
using in-memory records only. Physical schema/status enum/version representations
remain U-04 unresolved; semantic status/timeframe strings here are contract
semantics, not a physical schema selection.

Design boundaries:
- Candle-only `12h` exclusion; FundingHistory `interval_hours=12` remains valid
  under its own independent semantics.
- Event time vs collection time are separate roles; both are required for the
  five-element minimum provenance.
- Missing/error values are NULL/absent plus explicit status; OK requires a present
  valid value; zero is valid only with explicit OK.
- Off-grid/future series report expected_bars/missing_bars/coverage_pct as
  NOT_AVAILABLE (U-02 Option A); future is INCOMPLETE, score=None,
  score_state=UNAVAILABLE and never FRESH.
- Any gap/missing bar marks the series INCOMPLETE and untrusted (diagnostic-only);
  aligned observed-range diagnostics are always diagnostic-only, never trusted
  coverage.
- Duplicates are reported separately and never count toward coverage.
- Legacy rows are classified untrusted and are never repaired/mutated.
- Duplicate counts are computed per (pair, timeframe) scope; mixed-scope series
  do not aggregate unique timestamps across scopes and do not report cross-scope
  same timestamps as duplicates.
- Availability precedence: an UNAVAILABLE read dominates value/status MISSING/
  ERROR diagnostics; read errors are never reported as MISSING.

Timezone policy (explicit fail-closed P3-04 default for CP-P3-02 review):
naive and non-UTC-offset timestamps are rejected rather than silently guessed or
normalized. Exact U-04 physical/storage timezone representation and any future
consumer normalization choice remain for operator decision; this validator does
not select U-04 and does not silently normalize aware non-UTC offsets.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Any, Sequence

# Semantic constants (not physical schema/enum names; U-04 remains unresolved).
TRUSTED_CANDLE_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")
EXCLUDED_CANDLE_TIMEFRAMES: tuple[str, ...] = ("12h",)
TIMEFRAME_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

VALUE_FIELDS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
PROVENANCE_FIELDS: tuple[str, ...] = (
    "source_exchange",
    "event_time",
    "collection_time",
    "status",
    "schema_ingestion_version",
)

STATUS_OK = "OK"
STATUS_MISSING = "MISSING"
STATUS_ERROR = "ERROR"
VALID_STATUSES = frozenset({STATUS_OK, STATUS_MISSING, STATUS_ERROR})

AVAILABILITY_AVAILABLE = "AVAILABLE"
AVAILABILITY_UNAVAILABLE = "UNAVAILABLE"

NOT_AVAILABLE = "NOT_AVAILABLE"
DERIVED_TRUSTED = "TRUSTED"
DERIVED_UNTRUSTED = "UNTRUSTED"
DERIVED_LEGACY_UNTRUSTED = "LEGACY_UNTRUSTED"
DERIVED_UNAVAILABLE = "UNAVAILABLE"
DERIVED_INCOMPLETE = "INCOMPLETE"
DERIVED_MISSING = "MISSING"
DERIVED_EXCLUDED = "EXCLUDED_FROM_TRUSTED"
SCORE_STATE_UNAVAILABLE = "UNAVAILABLE"
SCORE_STATE_NOT_APPLICABLE = "NOT_APPLICABLE"

# Fail-closed reason codes (semantic, stable for tests/reporting).
REASON_READ_UNAVAILABLE = "READ_UNAVAILABLE"
REASON_LEGACY_ROW = "LEGACY_ROW"
REASON_CANDLE_12H_EXCLUDED = "CANDLE_12H_EXCLUDED"
REASON_UNSUPPORTED_TIMEFRAME = "UNSUPPORTED_CANDLE_TIMEFRAME"
REASON_MISSING_EVENT_TIME = "MISSING_EVENT_TIME"
REASON_MISSING_COLLECTION_TIME = "MISSING_COLLECTION_TIME"
REASON_NAIVE_EVENT_TIME = "NAIVE_EVENT_TIME"
REASON_NAIVE_COLLECTION_TIME = "NAIVE_COLLECTION_TIME"
REASON_EVENT_TIME_NOT_UTC = "EVENT_TIME_NOT_UTC"
REASON_COLLECTION_TIME_NOT_UTC = "COLLECTION_TIME_NOT_UTC"
REASON_MISSING_SOURCE_EXCHANGE = "MISSING_SOURCE_EXCHANGE"
REASON_MISSING_STATUS = "MISSING_STATUS"
REASON_UNKNOWN_STATUS = "UNKNOWN_STATUS"
REASON_STATUS_MISSING = "STATUS_MISSING"
REASON_STATUS_ERROR = "STATUS_ERROR"
REASON_MISSING_VERSION = "MISSING_SCHEMA_INGESTION_VERSION"
REASON_OK_REQUIRES_VALUES = "OK_REQUIRES_PRESENT_VALUES"
REASON_INVALID_VALUE = "INVALID_VALUE"
REASON_FUTURE_TIMESTAMP = "FUTURE_TIMESTAMPS"
REASON_OFF_GRID = "OFF_GRID_TIMESTAMPS"
REASON_DUPLICATES = "DUPLICATES"
REASON_EMPTY_SERIES = "EMPTY_SERIES"
REASON_MISSED_BARS = "MISSING_BARS"
REASON_MIXED_SCOPE = "MIXED_SERIES_SCOPE"
REASON_ZERO_DENOMINATOR = "ZERO_DENOMINATOR"
REASON_INVALID_COVERAGE_INPUT = "INVALID_COVERAGE_INPUT"


@dataclass(frozen=True)
class CandleRecord:
    """In-memory semantic Candle observation (no physical schema claim)."""

    pair: str | None
    timeframe: str | None
    event_time: datetime | None
    collection_time: datetime | None
    open: Any
    high: Any
    low: Any
    close: Any
    volume: Any
    status: str | None = None
    source_exchange: str | None = None
    schema_ingestion_version: str | None = None
    availability: str = AVAILABILITY_AVAILABLE
    is_legacy: bool = False


@dataclass(frozen=True)
class ValidationResult:
    """Result of validating one Candle record."""

    trusted: bool
    derived_state: str
    reasons: tuple[str, ...]
    provenance_complete: bool
    status_ok: bool
    timeframe_supported: bool
    aligned_grid: bool | None
    future: bool
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE
    is_fresh: bool = False


@dataclass(frozen=True)
class CoverageResult:
    """Aligned observed-range diagnostic result (always diagnostic only)."""

    expected_bars: int | str
    missing_bars: int | str
    coverage_pct: float | str
    diagnostic_only: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class SeriesDiagnostics:
    """Semantic diagnostics for a Candle pair × timeframe series."""

    pair: str | None
    timeframe: str | None
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...]
    raw_rows: int
    unique_timestamps: int | None
    duplicates: int
    off_grid_rows: int | None
    future_rows: int
    legacy_rows: int
    untrusted_rows: int
    expected_bars: int | str
    missing_bars: int | str
    coverage_pct: float | str
    diagnostic_only: bool = True
    coverage_diagnostic_only: bool = True
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE
    is_fresh: bool = False


def is_supported_funding_interval_hours(interval_hours: Any) -> bool:
    """Boundary sanity helper: FundingHistory supports 1..24 hours incl. 12.

    This is only an independence guard for DC-01 tests; it does not implement
    FundingHistory validation or any physical schema. Candle `12h` exclusion
    must never be applied globally to FundingHistory's numeric interval 12.
    """
    return (
        isinstance(interval_hours, int)
        and not isinstance(interval_hours, bool)
        and 1 <= interval_hours <= 24
    )


def _is_utc_aware(value: datetime | None) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def _timestamp_reason(value: datetime | None, *, role: str) -> str | None:
    if not isinstance(value, datetime):
        return (
            REASON_MISSING_EVENT_TIME
            if role == "event"
            else REASON_MISSING_COLLECTION_TIME
        )
    if value.tzinfo is None or value.utcoffset() is None:
        return (
            REASON_NAIVE_EVENT_TIME
            if role == "event"
            else REASON_NAIVE_COLLECTION_TIME
        )
    if value.utcoffset() != timedelta(0):
        return (
            REASON_EVENT_TIME_NOT_UTC
            if role == "event"
            else REASON_COLLECTION_TIME_NOT_UTC
        )
    return None


def _is_aligned_utc(value: datetime, timeframe: str) -> bool:
    if not _is_utc_aware(value) or timeframe not in TIMEFRAME_SECONDS:
        return False
    if value.microsecond:
        return False
    utc_value = value.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = utc_value - epoch
    total_seconds = delta.days * 86400 + delta.seconds
    return total_seconds % TIMEFRAME_SECONDS[timeframe] == 0


def _valid_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _valid_coverage_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_utc_evaluation_time(evaluation_time: datetime) -> None:
    if not _is_utc_aware(evaluation_time):
        raise ValueError("evaluation_time must be a timezone-aware UTC datetime")


def validate_candle_record(
    record: CandleRecord,
    *,
    evaluation_time: datetime,
) -> ValidationResult:
    """Validate one semantic Candle record, fail-closed.

    All diagnostics are evaluated before/independently of trust exclusions:
    provenance_complete, future and aligned_grid (when computable) reflect the
    actual fields even for unavailable/legacy/12h/unsupported records. Non-
    computable aligned_grid is None rather than a synthetic False. No mutation,
    zero substitution, repair or consumer integration is performed.
    """
    _require_utc_evaluation_time(evaluation_time)

    reasons: list[str] = []
    timeframe_supported = record.timeframe in TRUSTED_CANDLE_TIMEFRAMES

    if record.availability != AVAILABILITY_AVAILABLE:
        reasons.append(REASON_READ_UNAVAILABLE)
    if record.is_legacy:
        reasons.append(REASON_LEGACY_ROW)
    if record.timeframe in EXCLUDED_CANDLE_TIMEFRAMES:
        reasons.append(REASON_CANDLE_12H_EXCLUDED)
    elif not timeframe_supported:
        reasons.append(REASON_UNSUPPORTED_TIMEFRAME)

    event_reason = _timestamp_reason(record.event_time, role="event")
    if event_reason:
        reasons.append(event_reason)
    collection_reason = _timestamp_reason(record.collection_time, role="collection")
    if collection_reason:
        reasons.append(collection_reason)

    if not _valid_text(record.source_exchange):
        reasons.append(REASON_MISSING_SOURCE_EXCHANGE)
    if not _valid_text(record.schema_ingestion_version):
        reasons.append(REASON_MISSING_VERSION)

    status_ok = False
    if not _valid_text(record.status):
        reasons.append(REASON_MISSING_STATUS)
    elif record.status not in VALID_STATUSES:
        reasons.append(REASON_UNKNOWN_STATUS)
    elif record.status == STATUS_MISSING:
        reasons.append(REASON_STATUS_MISSING)
    elif record.status == STATUS_ERROR:
        reasons.append(REASON_STATUS_ERROR)
    else:
        status_ok = True

    values = {field: getattr(record, field) for field in VALUE_FIELDS}
    any_missing_value = any(value is None for value in values.values())
    any_invalid_value = any(
        value is not None and not _valid_number(value) for value in values.values()
    )

    if status_ok:
        if any_missing_value:
            reasons.append(REASON_OK_REQUIRES_VALUES)
        if any_invalid_value:
            reasons.append(REASON_INVALID_VALUE)
    elif any_invalid_value:
        reasons.append(REASON_INVALID_VALUE)

    event_valid_utc = _is_utc_aware(record.event_time)
    if timeframe_supported and event_valid_utc:
        aligned_grid: bool | None = _is_aligned_utc(record.event_time, record.timeframe)
        if not aligned_grid:
            reasons.append(REASON_OFF_GRID)
    else:
        # Grid is not computable for excluded/unsupported timeframe or invalid event.
        aligned_grid = None

    future = bool(event_valid_utc and record.event_time > evaluation_time)
    if future:
        reasons.append(REASON_FUTURE_TIMESTAMP)

    is_unavailable = record.availability != AVAILABILITY_AVAILABLE
    if is_unavailable:
        # Explicit precedence: UNAVAILABLE read error is never reported as
        # value/status MISSING/ERROR. Keep non-value diagnostics (future,
        # grid, provenance fields) but suppress status/value state reasons.
        suppressed_when_unavailable = {
            REASON_STATUS_MISSING,
            REASON_STATUS_ERROR,
            REASON_MISSING_STATUS,
            REASON_UNKNOWN_STATUS,
            REASON_OK_REQUIRES_VALUES,
            REASON_INVALID_VALUE,
        }
        reasons = [
            reason for reason in reasons
            if reason not in suppressed_when_unavailable
        ]

    # De-duplicate reasons while keeping deterministic order.
    ordered_reasons = tuple(dict.fromkeys(reasons))
    trusted = not ordered_reasons

    # Computed from the actual five elements independently of trust exclusion
    # and of UNAVAILABLE status/value reason suppression.
    provenance_complete = bool(
        _valid_text(record.source_exchange)
        and _is_utc_aware(record.event_time)
        and _is_utc_aware(record.collection_time)
        and _valid_text(record.status)
        and record.status in VALID_STATUSES
        and _valid_text(record.schema_ingestion_version)
    )

    if REASON_READ_UNAVAILABLE in ordered_reasons:
        derived_state = DERIVED_UNAVAILABLE
    elif REASON_LEGACY_ROW in ordered_reasons:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif (
        REASON_CANDLE_12H_EXCLUDED in ordered_reasons
        or REASON_UNSUPPORTED_TIMEFRAME in ordered_reasons
    ):
        derived_state = DERIVED_EXCLUDED
    elif future or REASON_OFF_GRID in ordered_reasons:
        derived_state = DERIVED_INCOMPLETE
    elif ordered_reasons:
        derived_state = DERIVED_UNTRUSTED
    else:
        derived_state = DERIVED_TRUSTED

    return ValidationResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=ordered_reasons,
        provenance_complete=provenance_complete,
        status_ok=status_ok,
        timeframe_supported=timeframe_supported,
        aligned_grid=aligned_grid,
        future=future,
        score=None,
        score_state=(
            SCORE_STATE_NOT_APPLICABLE if trusted else SCORE_STATE_UNAVAILABLE
        ),
        is_fresh=False,
    )


def compute_coverage(
    unique_bars: int,
    expected_bars: int,
) -> CoverageResult:
    """Compute aligned observed-range diagnostics, always diagnostic-only.

    Fail-closed rules:
    - inputs must be non-bool integers; NaN, infinity, fractional, bool, string,
      None or other types return NOT_AVAILABLE with INVALID_COVERAGE_INPUT;
    - empty/no-range unique_bars == 0 returns NOT_AVAILABLE with EMPTY_SERIES;
    - zero/negative expected_bars returns NOT_AVAILABLE with ZERO_DENOMINATOR;
    - there is no API path to request trusted coverage; diagnostic_only is
      unconditionally True.
    """
    if not _valid_coverage_int(unique_bars) or not _valid_coverage_int(expected_bars):
        return CoverageResult(
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            diagnostic_only=True,
            reasons=(REASON_INVALID_COVERAGE_INPUT,),
        )
    if unique_bars < 0:
        return CoverageResult(
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            diagnostic_only=True,
            reasons=(REASON_INVALID_COVERAGE_INPUT,),
        )
    if unique_bars == 0:
        return CoverageResult(
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            diagnostic_only=True,
            reasons=(REASON_EMPTY_SERIES,),
        )
    if expected_bars <= 0:
        return CoverageResult(
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            diagnostic_only=True,
            reasons=(REASON_ZERO_DENOMINATOR,),
        )
    missing = max(0, expected_bars - unique_bars)
    coverage = min(100.0, round(100.0 * unique_bars / expected_bars, 1))
    return CoverageResult(
        expected_bars=expected_bars,
        missing_bars=missing,
        coverage_pct=coverage,
        diagnostic_only=True,
        reasons=(),
    )


def evaluate_candle_series(
    records: Sequence[CandleRecord],
    *,
    evaluation_time: datetime,
) -> SeriesDiagnostics:
    """Evaluate a Candle pair × timeframe series using semantic records only.

    Counts/flags are computed from actual rows even when the series is excluded,
    mixed-scope, legacy or unavailable. Non-computable grid diagnostics use None
    (off_grid_rows) rather than synthetic zero. Gaps force INCOMPLETE/untrusted
    while still returning diagnostic-only observed-range values.
    """
    _require_utc_evaluation_time(evaluation_time)
    rows = list(records)
    raw_rows = len(rows)

    if raw_rows == 0:
        return SeriesDiagnostics(
            pair=None,
            timeframe=None,
            trusted=False,
            derived_state=DERIVED_MISSING,
            reasons=(REASON_EMPTY_SERIES,),
            raw_rows=0,
            unique_timestamps=0,
            duplicates=0,
            off_grid_rows=0,
            future_rows=0,
            legacy_rows=0,
            untrusted_rows=0,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    pairs = {row.pair for row in rows}
    timeframes = {row.timeframe for row in rows}
    pair = next(iter(pairs)) if len(pairs) == 1 else None
    timeframe = next(iter(timeframes)) if len(timeframes) == 1 else None

    results = [
        validate_candle_record(row, evaluation_time=evaluation_time)
        for row in rows
    ]
    reasons: set[str] = set()
    for result in results:
        reasons.update(result.reasons)

    valid_event_times = [
        row.event_time
        for row in rows
        if _is_utc_aware(row.event_time)
    ]
    is_mixed_scope = len(pairs) != 1 or len(timeframes) != 1
    if is_mixed_scope:
        # Duplicates are computed within each (pair, timeframe) scope only.
        # A same timestamp on different pairs/timeframes is not a duplicate.
        # Aggregated unique timestamp count is not computable across scopes.
        scope_times: dict[tuple[Any, Any], list[datetime]] = {}
        for row in rows:
            if _is_utc_aware(row.event_time):
                key = (row.pair, row.timeframe)
                scope_times.setdefault(key, []).append(row.event_time)
        duplicates = sum(
            max(0, len(times) - len(set(times)))
            for times in scope_times.values()
        )
        unique_timestamps: int | None = None
        unique_times: set[datetime] = set()
    else:
        unique_times = set(valid_event_times)
        unique_timestamps = len(unique_times)
        duplicates = max(0, len(valid_event_times) - unique_timestamps)
    if duplicates:
        reasons.add(REASON_DUPLICATES)

    future_rows = sum(
        1
        for row in rows
        if _is_utc_aware(row.event_time) and row.event_time > evaluation_time
    )
    if future_rows:
        reasons.add(REASON_FUTURE_TIMESTAMP)

    legacy_rows = sum(1 for row in rows if row.is_legacy)
    if legacy_rows:
        reasons.add(REASON_LEGACY_ROW)

    any_unavailable = any(
        row.availability != AVAILABILITY_AVAILABLE for row in rows
    )
    if any_unavailable:
        reasons.add(REASON_READ_UNAVAILABLE)

    has_grid_applicable = any(
        row.timeframe in TRUSTED_CANDLE_TIMEFRAMES for row in rows
    )
    if has_grid_applicable:
        off_grid_rows: int | None = sum(
            1
            for row in rows
            if row.timeframe in TRUSTED_CANDLE_TIMEFRAMES
            and _is_utc_aware(row.event_time)
            and not _is_aligned_utc(row.event_time, row.timeframe)
        )
        if off_grid_rows:
            reasons.add(REASON_OFF_GRID)
    else:
        off_grid_rows = None

    untrusted_rows = sum(1 for result in results if not result.trusted)

    if is_mixed_scope:
        reasons.add(REASON_MIXED_SCOPE)
        return SeriesDiagnostics(
            pair=None,
            timeframe=None,
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=legacy_rows,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if timeframe in EXCLUDED_CANDLE_TIMEFRAMES:
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_EXCLUDED,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=legacy_rows,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if timeframe not in TRUSTED_CANDLE_TIMEFRAMES:
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_EXCLUDED,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=legacy_rows,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if any_unavailable:
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_UNAVAILABLE,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=legacy_rows,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if legacy_rows:
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_LEGACY_UNTRUSTED,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=legacy_rows,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if not unique_times:
        reasons.add(REASON_EMPTY_SERIES)
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_MISSING,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=0,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=0,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    if off_grid_rows or future_rows:
        return SeriesDiagnostics(
            pair=pair,
            timeframe=timeframe,
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=tuple(sorted(reasons)),
            raw_rows=raw_rows,
            unique_timestamps=unique_timestamps,
            duplicates=duplicates,
            off_grid_rows=off_grid_rows,
            future_rows=future_rows,
            legacy_rows=0,
            untrusted_rows=untrusted_rows,
            expected_bars=NOT_AVAILABLE,
            missing_bars=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            score=None,
            score_state=SCORE_STATE_UNAVAILABLE,
            is_fresh=False,
        )

    ordered_times = sorted(unique_times)
    first = ordered_times[0]
    last = ordered_times[-1]
    interval_seconds = TIMEFRAME_SECONDS[timeframe]
    expected = int((last - first).total_seconds() // interval_seconds) + 1
    coverage = compute_coverage(unique_timestamps, expected)
    reasons.update(coverage.reasons)
    if isinstance(coverage.missing_bars, int) and coverage.missing_bars > 0:
        reasons.add(REASON_MISSED_BARS)

    trusted = (
        untrusted_rows == 0
        and duplicates == 0
        and not reasons
    )
    derived_state = DERIVED_TRUSTED if trusted else DERIVED_INCOMPLETE

    return SeriesDiagnostics(
        pair=pair,
        timeframe=timeframe,
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(sorted(reasons)),
        raw_rows=raw_rows,
        unique_timestamps=unique_timestamps,
        duplicates=duplicates,
        off_grid_rows=off_grid_rows,
        future_rows=future_rows,
        legacy_rows=0,
        untrusted_rows=untrusted_rows,
        expected_bars=coverage.expected_bars,
        missing_bars=coverage.missing_bars,
        coverage_pct=coverage.coverage_pct,
        diagnostic_only=True,
        coverage_diagnostic_only=True,
        score=None,
        score_state=(
            SCORE_STATE_NOT_APPLICABLE if trusted else SCORE_STATE_UNAVAILABLE
        ),
        is_fresh=False,
    )
