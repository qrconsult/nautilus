"""Pure semantic contract validation for settled FundingHistory (F4-1).

Dependency-free: no Django ORM, database, network, writer or consumer imports.
Implements FundingHistory contract constants/diagnostics only; physical schema
lives in the model/migration, writer is a later separately authorized stage.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Sequence

FUNDING_STATUSES: tuple[str, ...] = ("OK", "MISSING", "ERROR")
FUNDING_STATUS_CHOICES = (("OK", "OK"), ("MISSING", "MISSING"), ("ERROR", "ERROR"))
STATUS_OK = "OK"
STATUS_MISSING = "MISSING"
STATUS_ERROR = "ERROR"
SUPPORTED_FUNDING_INTERVAL_HOURS: tuple[int, ...] = tuple(range(1, 25))
APPROVED_FUNDING_SCHEMA_VERSION = "funding-contract-v1"
NOT_AVAILABLE = "NOT_AVAILABLE"

DERIVED_TRUSTED = "TRUSTED"
DERIVED_INCOMPLETE = "INCOMPLETE"
DERIVED_UNTRUSTED = "UNTRUSTED"
DERIVED_LEGACY_UNTRUSTED = "LEGACY_UNTRUSTED"
DERIVED_MISSING = "MISSING"
DERIVED_ERROR = "ERROR"
DERIVED_STALE = "STALE"
SCORE_STATE_UNAVAILABLE = "UNAVAILABLE"

REASON_LEGACY_ROW = "LEGACY_ROW"
REASON_INVALID_INTERVAL = "INVALID_INTERVAL_HOURS"
REASON_INVALID_STATUS = "INVALID_STATUS"
REASON_STATUS_MISSING = "STATUS_MISSING"
REASON_STATUS_ERROR = "STATUS_ERROR"
REASON_MISSING_EVENT_TIME = "MISSING_EVENT_TIME"
REASON_NAIVE_EVENT_TIME = "NAIVE_EVENT_TIME"
REASON_EVENT_TIME_NOT_UTC = "EVENT_TIME_NOT_UTC"
REASON_MISSING_COLLECTION_TIME = "MISSING_COLLECTION_TIME"
REASON_NAIVE_COLLECTION_TIME = "NAIVE_COLLECTION_TIME"
REASON_COLLECTION_TIME_NOT_UTC = "COLLECTION_TIME_NOT_UTC"
REASON_TS_MIRROR_MISMATCH = "TIMESTAMP_EVENT_TIME_MISMATCH"
REASON_MISSING_RATE = "MISSING_RATE"
REASON_UNEXPECTED_RATE = "UNEXPECTED_RATE"
REASON_INVALID_RATE = "INVALID_RATE"
REASON_MISSING_SOURCE_EXCHANGE = "MISSING_SOURCE_EXCHANGE"
REASON_INVALID_SOURCE_EXCHANGE = "INVALID_SOURCE_EXCHANGE"
REASON_MISSING_SCHEMA_VERSION = "MISSING_SCHEMA_INGESTION_VERSION"
REASON_INVALID_SCHEMA_VERSION = "INVALID_SCHEMA_INGESTION_VERSION"
REASON_PROVENANCE_INCOMPLETE = "PROVENANCE_INCOMPLETE"
REASON_FUTURE_TIMESTAMP = "FUTURE_TIMESTAMPS"
REASON_STALE_FUNDING = "STALE_FUNDING"
REASON_OFF_GRID = "OFF_GRID_TIMESTAMPS"
REASON_DUPLICATES = "DUPLICATES"
REASON_GAPS = "MISSING_FUNDING_EVENTS"
REASON_ZERO_DENOMINATOR = "ZERO_DENOMINATOR"
REASON_MIXED_SCOPE = "MIXED_SERIES_SCOPE"
REASON_MIXED_INTERVAL = "MIXED_INTERVAL_SCOPE"
REASON_MISSING_EVALUATION_TIME = "MISSING_EVALUATION_TIME"
REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_EMPTY_SERIES = "EMPTY_SERIES"
REASON_INVALID_VALUE = "INVALID_VALUE"

LEGACY_FIELDS = (
    "event_time", "collection_time", "source_exchange", "status",
    "schema_ingestion_version",
)


@dataclass(frozen=True)
class FundingRecord:
    """In-memory settled FundingHistory observation (no DB/network claim)."""

    pair: str | None = None
    timestamp: datetime | None = None
    event_time: datetime | None = None
    collection_time: datetime | None = None
    rate: Any = None
    interval_hours: Any = None
    status: str | None = None
    source_exchange: str | None = None
    schema_ingestion_version: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    is_legacy: bool | None = None


@dataclass(frozen=True)
class FundingValidationResult:
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    provenance_complete: bool = False
    status_ok: bool = False
    interval_valid: bool = False
    rate_valid: bool = False
    aligned_grid: bool | None = None
    off_grid: bool = False
    future: bool = False
    stale: bool = False
    legacy: bool = False
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE


@dataclass(frozen=True)
class FundingSeriesResult:
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    records: int = 0
    unique_events: int = 0
    duplicates: int = 0
    legacy_records: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    expected_events: Any = NOT_AVAILABLE
    missing_events: Any = NOT_AVAILABLE
    coverage_pct: Any = NOT_AVAILABLE
    gap_count: int = 0
    gaps: tuple[dict, ...] = ()
    off_grid_records: tuple = ()
    off_grid: bool = False
    future_events: int = 0
    stale: bool = False
    trusted_events: int = 0
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE


def is_supported_funding_interval_hours(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= 24
    )


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def is_legacy_funding_record(record: FundingRecord) -> bool:
    if record.is_legacy is True:
        return True
    if record.is_legacy is False:
        return False
    return all(getattr(record, field_name) is None for field_name in LEGACY_FIELDS)


def _coerce_rate(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError("invalid rate type")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite rate")
        result = Decimal(repr(value))
    else:
        result = Decimal(value)
    if not result.is_finite():
        raise ValueError("non-finite rate")
    return result


def _timestamp_reason(value: Any, role: str):
    if value is None:
        return (
            REASON_MISSING_EVENT_TIME if role == "event"
            else REASON_MISSING_COLLECTION_TIME
        )
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return (
            REASON_NAIVE_EVENT_TIME if role == "event"
            else REASON_NAIVE_COLLECTION_TIME
        )
    if value.utcoffset() != timedelta(0):
        return (
            REASON_EVENT_TIME_NOT_UTC if role == "event"
            else REASON_COLLECTION_TIME_NOT_UTC
        )
    return None


def max_funding_age_hours(interval_hours: int) -> float:
    return float(max(2 * int(interval_hours), 24))


def _is_aligned_event(event_time: datetime, interval_hours: int) -> bool:
    if event_time.microsecond != 0:
        return False
    step = int(interval_hours) * 3600
    if step <= 0:
        return False
    return int(round(event_time.timestamp())) % step == 0


def validate_funding_record(
    record: FundingRecord,
    *,
    evaluation_time: datetime | None = None,
) -> FundingValidationResult:
    """Validate one settled funding record fail-closed (pure/in-memory)."""
    if is_legacy_funding_record(record):
        return FundingValidationResult(
            trusted=False,
            derived_state=DERIVED_LEGACY_UNTRUSTED,
            reasons=(REASON_LEGACY_ROW,),
            legacy=True,
        )

    reasons: list[str] = []
    eval_valid = is_utc_aware(evaluation_time)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not eval_valid:
        reasons.append(REASON_INVALID_EVALUATION_TIME)

    status = record.status
    status_valid = status in FUNDING_STATUSES
    status_ok = status == STATUS_OK
    if not status_valid:
        reasons.append(REASON_INVALID_STATUS)
    elif status == STATUS_MISSING:
        reasons.append(REASON_STATUS_MISSING)
    elif status == STATUS_ERROR:
        reasons.append(REASON_STATUS_ERROR)

    event_reason = _timestamp_reason(record.event_time, "event")
    event_present = record.event_time is not None
    if event_reason:
        if status == STATUS_OK or event_present:
            reasons.append(event_reason)
    event_valid = bool(
        event_present and isinstance(record.event_time, datetime)
        and is_utc_aware(record.event_time)
    )
    collection_reason = _timestamp_reason(record.collection_time, "collection")
    if collection_reason:
        reasons.append(collection_reason)
    collection_valid = bool(
        record.collection_time is not None
        and isinstance(record.collection_time, datetime)
        and is_utc_aware(record.collection_time)
    )

    if event_present and record.timestamp != record.event_time:
        reasons.append(REASON_TS_MIRROR_MISMATCH)

    interval_valid = is_supported_funding_interval_hours(record.interval_hours)
    if not interval_valid:
        reasons.append(REASON_INVALID_INTERVAL)

    source = record.source_exchange
    source_valid = False
    if source is None:
        if status == STATUS_OK:
            reasons.append(REASON_MISSING_SOURCE_EXCHANGE)
    elif (
        not isinstance(source, str)
        or not source
        or source != source.strip()
        or len(source) > 32
    ):
        reasons.append(REASON_INVALID_SOURCE_EXCHANGE)
    else:
        source_valid = True

    version = record.schema_ingestion_version
    version_valid = False
    if version is None:
        if status == STATUS_OK:
            reasons.append(REASON_MISSING_SCHEMA_VERSION)
    elif version != APPROVED_FUNDING_SCHEMA_VERSION:
        reasons.append(REASON_INVALID_SCHEMA_VERSION)
    else:
        version_valid = True

    rate_valid = False
    if status == STATUS_OK:
        if record.rate is None:
            reasons.append(REASON_MISSING_RATE)
        else:
            try:
                _coerce_rate(record.rate)
            except (ValueError, InvalidOperation):
                reasons.append(REASON_INVALID_RATE)
            else:
                rate_valid = True
    elif status in (STATUS_MISSING, STATUS_ERROR):
        if record.rate is not None:
            reasons.append(REASON_UNEXPECTED_RATE)
        else:
            rate_valid = True

    aligned_grid = None
    off_grid = False
    if interval_valid and event_valid:
        aligned_grid = _is_aligned_event(record.event_time, record.interval_hours)
        off_grid = not aligned_grid
        if off_grid:
            reasons.append(REASON_OFF_GRID)

    future = bool(
        eval_valid and event_valid
        and record.event_time > evaluation_time
    )
    if future:
        reasons.append(REASON_FUTURE_TIMESTAMP)

    stale = False
    provenance_complete = bool(
        event_present and event_valid and collection_valid
        and source_valid and status_valid and version_valid
        and record.timestamp == record.event_time
    )
    if status == STATUS_OK and not provenance_complete:
        if REASON_PROVENANCE_INCOMPLETE not in reasons:
            reasons.append(REASON_PROVENANCE_INCOMPLETE)

    reasons = list(dict.fromkeys(reasons))
    trusted = bool(
        status_ok and provenance_complete and rate_valid and interval_valid
        and eval_valid and event_valid and collection_valid and source_valid
        and version_valid and not off_grid and not future and not stale
        and not reasons
    )
    if trusted:
        derived_state = DERIVED_TRUSTED
    elif status == STATUS_ERROR:
        derived_state = DERIVED_ERROR
    elif status == STATUS_MISSING:
        derived_state = DERIVED_MISSING
    elif stale:
        derived_state = DERIVED_STALE
    elif off_grid or future or not eval_valid:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED
    return FundingValidationResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(reasons),
        provenance_complete=provenance_complete,
        status_ok=status_ok,
        interval_valid=interval_valid,
        rate_valid=rate_valid,
        aligned_grid=aligned_grid,
        off_grid=off_grid,
        future=future,
        stale=stale,
    )


def evaluate_funding_series(
    records: Sequence[FundingRecord],
    *,
    evaluation_time: datetime | None = None,
) -> FundingSeriesResult:
    """Pure settled-funding series diagnostics (no DB/network/mutation)."""
    record_list = list(records or [])
    if not record_list:
        return FundingSeriesResult(
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=(REASON_EMPTY_SERIES, REASON_ZERO_DENOMINATOR),
            expected_events=NOT_AVAILABLE,
            missing_events=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
        )

    eval_valid = is_utc_aware(evaluation_time)
    series_reasons: list[str] = []
    if evaluation_time is None:
        series_reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not eval_valid:
        series_reasons.append(REASON_INVALID_EVALUATION_TIME)

    status_counts: dict[str, int] = {}
    legacy_records = 0
    trusted_events = 0
    off_grid_records = []
    future_events = 0
    any_stale = False
    all_records_trusted = True
    per_record_results = []
    event_keys = []
    intervals = set()
    pairs = set()
    for record in record_list:
        result = validate_funding_record(
            record, evaluation_time=evaluation_time,
        )
        per_record_results.append(result)
        series_reasons.extend(result.reasons)
        if result.legacy:
            legacy_records += 1
        if record.status in FUNDING_STATUSES:
            status_counts[record.status] = status_counts.get(record.status, 0) + 1
        if result.trusted:
            trusted_events += 1
        else:
            all_records_trusted = False
        if result.future:
            future_events += 1
        if result.stale:
            any_stale = True
        if result.off_grid:
            off_grid_records.append((
                record.pair, record.event_time, record.interval_hours,
            ))
        if record.pair is not None:
            pairs.add(record.pair)
        if record.event_time is not None and result.interval_valid:
            if isinstance(record.event_time, datetime) and is_utc_aware(record.event_time):
                event_keys.append((record.pair, record.event_time))
                intervals.add(record.interval_hours)
            elif is_utc_aware(record.event_time):
                event_keys.append((record.pair, record.event_time))

    counts = Counter(event_keys)
    duplicates = sum(count - 1 for count in counts.values() if count > 1)
    unique_keys = sorted(set(event_keys), key=lambda item: (str(item[0]), item[1]))
    unique_events = len(unique_keys)

    mixed_scope = len(pairs) > 1
    mixed_interval = len(intervals) > 1
    if mixed_scope:
        series_reasons.append(REASON_MIXED_SCOPE)
    if mixed_interval:
        series_reasons.append(REASON_MIXED_INTERVAL)
    if duplicates:
        series_reasons.append(REASON_DUPLICATES)

    off_grid = bool(off_grid_records)
    if off_grid:
        series_reasons.append(REASON_OFF_GRID)
    if future_events:
        series_reasons.append(REASON_FUTURE_TIMESTAMP)
    if any_stale:
        series_reasons.append(REASON_STALE_FUNDING)

    if (
        eval_valid and unique_keys and len(intervals) == 1
        and future_events == 0
    ):
        interval_hours = next(iter(intervals))
        last_event = unique_keys[-1][1]
        age_hours = (
            evaluation_time - last_event
        ).total_seconds() / 3600.0
        if age_hours > max_funding_age_hours(interval_hours):
            any_stale = True
            series_reasons.append(REASON_STALE_FUNDING)

    expected_events: Any = NOT_AVAILABLE
    missing_events: Any = NOT_AVAILABLE
    coverage_pct: Any = NOT_AVAILABLE
    gaps = []
    na_coverage = bool(
        not unique_events or off_grid or future_events or mixed_scope
        or mixed_interval or not eval_valid
    )
    if not unique_events:
        series_reasons.append(REASON_ZERO_DENOMINATOR)
    if not na_coverage:
        interval_hours = next(iter(intervals))
        interval_sec = int(interval_hours) * 3600
        missing_total = 0
        for (pair_a, ts_a), (pair_b, ts_b) in zip(unique_keys, unique_keys[1:]):
            if pair_a != pair_b:
                mixed_scope = True
                series_reasons.append(REASON_MIXED_SCOPE)
                na_coverage = True
                break
            delta_sec = (ts_b - ts_a).total_seconds()
            ratio = delta_sec / interval_sec
            nearest = round(ratio)
            steps = int(nearest) if abs(ratio - nearest) <= 1e-9 else int(math.ceil(ratio))
            if steps > 1:
                missing = steps - 1
                missing_total += missing
                gaps.append({
                    "after": ts_a,
                    "before": ts_b,
                    "missing": missing,
                })
        if not na_coverage:
            expected_events = unique_events + missing_total
            missing_events = missing_total
            if expected_events > 0:
                coverage_pct = min(
                    100.0,
                    round(100.0 * unique_events / expected_events, 1),
                )
            else:
                expected_events = NOT_AVAILABLE
                missing_events = NOT_AVAILABLE
                coverage_pct = NOT_AVAILABLE
                series_reasons.append(REASON_ZERO_DENOMINATOR)
            if gaps:
                series_reasons.append(REASON_GAPS)

    series_reasons = list(dict.fromkeys(series_reasons))
    trusted = bool(
        all_records_trusted and unique_events > 0 and not series_reasons
        and not duplicates and not off_grid and not future_events
        and not any_stale and not mixed_scope and not mixed_interval
        and legacy_records == 0 and eval_valid
    )
    if trusted:
        derived_state = DERIVED_TRUSTED
    elif off_grid or future_events or (gaps and na_coverage):
        derived_state = DERIVED_INCOMPLETE
    elif any_stale:
        derived_state = DERIVED_STALE
    elif legacy_records:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif gaps or missing_events not in (0, NOT_AVAILABLE) or duplicates:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED
    return FundingSeriesResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(series_reasons),
        records=len(record_list),
        unique_events=unique_events,
        duplicates=duplicates,
        legacy_records=legacy_records,
        status_counts=status_counts,
        expected_events=expected_events,
        missing_events=missing_events,
        coverage_pct=coverage_pct,
        gap_count=len(gaps),
        gaps=tuple(gaps),
        off_grid_records=tuple(off_grid_records),
        off_grid=off_grid,
        future_events=future_events,
        stale=any_stale,
        trusted_events=trusted_events,
    )
