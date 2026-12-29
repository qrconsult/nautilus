"""Pure semantic contract validation for manual research OI history (F5-1).

Dependency-free: no Django ORM/model imports, no network, scheduler, collector,
writer or consumer imports. This module implements the manual research
OpenInterestHistory contract only; it does not claim continuous OI coverage,
does not substitute DerivativesMetric snapshot funding/OI or Candle/Funding
interval rules, and never fabricates an implicit zero or clock fallback.

Manual-research flags are explicit on every result:
- ``manual_research_only = True``
- ``continuous_oi_claimed = False``
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Any, Sequence

OI_STATUSES: tuple[str, ...] = ("OK", "MISSING", "ERROR")
OI_STATUS_CHOICES = (("OK", "OK"), ("MISSING", "MISSING"), ("ERROR", "ERROR"))
STATUS_OK = "OK"
STATUS_MISSING = "MISSING"
STATUS_ERROR = "ERROR"
APPROVED_OI_SCHEMA_VERSION = "oi-history-contract-v1"
NOT_AVAILABLE = "NOT_AVAILABLE"
MANUAL_RESEARCH_ONLY = True
CONTINUOUS_OI_CLAIMED = False
DEFAULT_OI_MAX_AGE_HOURS = 24.0

DERIVED_TRUSTED = "TRUSTED"
DERIVED_INCOMPLETE = "INCOMPLETE"
DERIVED_UNTRUSTED = "UNTRUSTED"
DERIVED_LEGACY_UNTRUSTED = "LEGACY_UNTRUSTED"
DERIVED_MISSING = "MISSING"
DERIVED_ERROR = "ERROR"
DERIVED_STALE = "STALE"
SCORE_STATE_UNAVAILABLE = "UNAVAILABLE"

REASON_LEGACY_ROW = "LEGACY_ROW"
REASON_INVALID_STATUS = "INVALID_STATUS"
REASON_STATUS_MISSING = "STATUS_MISSING"
REASON_STATUS_ERROR = "STATUS_ERROR"
REASON_MISSING_EVALUATION_TIME = "MISSING_EVALUATION_TIME"
REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_MISSING_EVENT_TIME = "MISSING_EVENT_TIME"
REASON_NAIVE_EVENT_TIME = "NAIVE_EVENT_TIME"
REASON_EVENT_TIME_NOT_UTC = "EVENT_TIME_NOT_UTC"
REASON_MISSING_COLLECTION_TIME = "MISSING_COLLECTION_TIME"
REASON_NAIVE_COLLECTION_TIME = "NAIVE_COLLECTION_TIME"
REASON_COLLECTION_TIME_NOT_UTC = "COLLECTION_TIME_NOT_UTC"
REASON_TS_MIRROR_MISMATCH = "TIMESTAMP_EVENT_TIME_MISMATCH"
REASON_MISSING_OPEN_INTEREST = "MISSING_OPEN_INTEREST"
REASON_UNEXPECTED_VALUE = "UNEXPECTED_OI_VALUE"
REASON_INVALID_VALUE = "INVALID_OI_VALUE"
REASON_MISSING_SOURCE_EXCHANGE = "MISSING_SOURCE_EXCHANGE"
REASON_INVALID_SOURCE_EXCHANGE = "INVALID_SOURCE_EXCHANGE"
REASON_MISSING_SCHEMA_VERSION = "MISSING_SCHEMA_INGESTION_VERSION"
REASON_INVALID_SCHEMA_VERSION = "INVALID_SCHEMA_INGESTION_VERSION"
REASON_PROVENANCE_INCOMPLETE = "PROVENANCE_INCOMPLETE"
REASON_FUTURE_EVENT_TIMESTAMP = "FUTURE_EVENT_TIMESTAMP"
REASON_FUTURE_COLLECTION_TIMESTAMP = "FUTURE_COLLECTION_TIMESTAMP"
REASON_STALE_OI = "STALE_OI"
REASON_OFF_GRID = "OFF_GRID_TIMESTAMPS"
REASON_DUPLICATES = "DUPLICATES"
REASON_GAPS = "MISSING_OI_EVENTS"
REASON_ZERO_DENOMINATOR = "ZERO_DENOMINATOR"
REASON_EMPTY_SERIES = "EMPTY_SERIES"
REASON_INVALID_MAX_AGE_HOURS = "INVALID_MAX_AGE_HOURS"
REASON_INVALID_STEP_HOURS = "INVALID_STEP_HOURS"

LEGACY_FIELDS = (
    "event_time", "collection_time", "source_exchange", "status",
    "schema_ingestion_version",
)


@dataclass(frozen=True)
class OIRecord:
    """In-memory manual research OI-history record (no DB/network claim)."""

    pair: str | None = None
    timestamp: datetime | None = None
    event_time: datetime | None = None
    collection_time: datetime | None = None
    open_interest: Any = None
    open_interest_usd: Any = None
    mark_price: Any = None
    status: str | None = None
    source_exchange: str | None = None
    schema_ingestion_version: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    is_legacy: bool | None = None


@dataclass(frozen=True)
class OIValidationResult:
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    provenance_complete: bool = False
    status_ok: bool = False
    value_valid: bool = False
    event_time_valid: bool = False
    collection_time_valid: bool = False
    future_event: bool = False
    future_collection: bool = False
    stale: bool = False
    legacy: bool = False
    manual_research_only: bool = MANUAL_RESEARCH_ONLY
    continuous_oi_claimed: bool = CONTINUOUS_OI_CLAIMED
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE


@dataclass(frozen=True)
class OISeriesResult:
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
    future_collections: int = 0
    stale: bool = False
    trusted_events: int = 0
    grid_policy_supplied: bool = False
    grid_step_hours: float | None = None
    max_age_hours: float | None = None
    oi_age_hours: float | None = None
    last_event_timestamp: datetime | None = None
    manual_research_only: bool = MANUAL_RESEARCH_ONLY
    continuous_oi_claimed: bool = CONTINUOUS_OI_CLAIMED
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def is_legacy_oi_record(record: OIRecord) -> bool:
    if record.is_legacy is True:
        return True
    if record.is_legacy is False:
        return False
    return all(getattr(record, field_name) is None for field_name in LEGACY_FIELDS)


def _coerce_decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError("invalid numeric value")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite numeric value")
        result = Decimal(repr(value))
    else:
        result = Decimal(value)
    if not result.is_finite():
        raise ValueError("non-finite numeric value")
    return result


def _timestamp_reason(value: Any, role: str):
    if value is None:
        return (
            REASON_MISSING_EVENT_TIME
            if role == "event"
            else REASON_MISSING_COLLECTION_TIME
        )
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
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


def _normalize_positive_hours(value: Any, default: float | None, invalid_reason: str):
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None, invalid_reason
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None, invalid_reason
    if not math.isfinite(amount) or amount <= 0:
        return None, invalid_reason
    return amount, None


def validate_oi_record(
    record: OIRecord,
    *,
    evaluation_time: datetime | None = None,
) -> OIValidationResult:
    """Validate one manual research OI record fail-closed (pure/in-memory)."""
    if is_legacy_oi_record(record):
        return OIValidationResult(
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
    status_valid = status in OI_STATUSES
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
    elif version != APPROVED_OI_SCHEMA_VERSION:
        reasons.append(REASON_INVALID_SCHEMA_VERSION)
    else:
        version_valid = True

    value_valid = False
    if status == STATUS_OK:
        if record.open_interest is None:
            reasons.append(REASON_MISSING_OPEN_INTEREST)
        else:
            try:
                oi_value = _coerce_decimal(record.open_interest)
                if oi_value < 0:
                    raise ValueError("negative open interest")
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
            else:
                optional_valid = True
                for optional_value in (record.open_interest_usd, record.mark_price):
                    if optional_value is None:
                        continue
                    try:
                        coerced = _coerce_decimal(optional_value)
                        if coerced < 0:
                            raise ValueError("negative optional value")
                    except (ValueError, ArithmeticError):
                        reasons.append(REASON_INVALID_VALUE)
                        optional_valid = False
                        break
                if optional_valid:
                    value_valid = True
    elif status in (STATUS_MISSING, STATUS_ERROR):
        if (
            record.open_interest is None
            and record.open_interest_usd is None
            and record.mark_price is None
        ):
            value_valid = True
        else:
            reasons.append(REASON_UNEXPECTED_VALUE)

    future_event = bool(
        eval_valid and event_valid
        and record.event_time > evaluation_time
    )
    if future_event:
        reasons.append(REASON_FUTURE_EVENT_TIMESTAMP)
    future_collection = bool(
        eval_valid and collection_valid
        and record.collection_time > evaluation_time
    )
    if future_collection:
        reasons.append(REASON_FUTURE_COLLECTION_TIMESTAMP)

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
        status_ok and provenance_complete and value_valid and event_valid
        and collection_valid and source_valid and version_valid and eval_valid
        and not future_event and not future_collection and not reasons
    )
    if trusted:
        derived_state = DERIVED_TRUSTED
    elif status == STATUS_ERROR:
        derived_state = DERIVED_ERROR
    elif status == STATUS_MISSING:
        derived_state = DERIVED_MISSING
    elif future_event or future_collection or not eval_valid:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED
    return OIValidationResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(reasons),
        provenance_complete=provenance_complete,
        status_ok=status_ok,
        value_valid=value_valid,
        event_time_valid=event_valid,
        collection_time_valid=collection_valid,
        future_event=future_event,
        future_collection=future_collection,
        stale=False,
    )


def _is_on_grid(event_time: datetime, step_hours: float) -> bool:
    if event_time.microsecond != 0:
        return False
    step_seconds = int(round(step_hours * 3600.0))
    if step_seconds <= 0:
        return False
    return int(round(event_time.timestamp())) % step_seconds == 0


def evaluate_oi_series(
    records: Sequence[OIRecord],
    *,
    evaluation_time: datetime | None = None,
    max_age_hours: float | None = None,
    expected_step_hours: float | None = None,
) -> OISeriesResult:
    """Pure manual-research OI series diagnostics (no DB/network/mutation).

    No continuous-OI claim is made: expected/missing/coverage and off-grid/gap
    diagnostics are computed only when an explicit ``expected_step_hours``
    grid policy is supplied. Without it they remain NOT_AVAILABLE.
    """
    record_list = list(records or [])
    grid_step, step_reason = _normalize_positive_hours(
        expected_step_hours, None, REASON_INVALID_STEP_HOURS,
    )
    if grid_step is not None and int(round(grid_step * 3600.0)) < 1:
        grid_step = None
        step_reason = REASON_INVALID_STEP_HOURS
    max_age, max_age_reason = _normalize_positive_hours(
        max_age_hours, DEFAULT_OI_MAX_AGE_HOURS, REASON_INVALID_MAX_AGE_HOURS,
    )
    eval_valid = is_utc_aware(evaluation_time)
    series_reasons: list[str] = []
    if evaluation_time is None:
        series_reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not eval_valid:
        series_reasons.append(REASON_INVALID_EVALUATION_TIME)
    if step_reason:
        series_reasons.append(step_reason)
    if max_age_reason:
        series_reasons.append(max_age_reason)

    if not record_list:
        return OISeriesResult(
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=tuple(dict.fromkeys(
                [*series_reasons, REASON_EMPTY_SERIES, REASON_ZERO_DENOMINATOR]
            )),
            expected_events=NOT_AVAILABLE,
            missing_events=NOT_AVAILABLE,
            coverage_pct=NOT_AVAILABLE,
            grid_policy_supplied=expected_step_hours is not None,
            grid_step_hours=grid_step,
            max_age_hours=max_age,
        )

    status_counts: dict[str, int] = {}
    legacy_records = 0
    trusted_events = 0
    future_events = 0
    future_collections = 0
    off_grid_records = []
    all_records_trusted = True
    all_event_keys = []
    trusted_event_keys = []
    trusted_pair_values = set()
    trusted_event_times = []

    for record in record_list:
        result = validate_oi_record(record, evaluation_time=evaluation_time)
        series_reasons.extend(result.reasons)
        if result.legacy:
            legacy_records += 1
        if record.status in OI_STATUSES:
            status_counts[record.status] = status_counts.get(record.status, 0) + 1
        if result.trusted:
            trusted_events += 1
        else:
            all_records_trusted = False
        if result.future_event:
            future_events += 1
        if result.future_collection:
            future_collections += 1
        if result.event_time_valid:
            all_event_keys.append((record.pair, record.event_time))
            if grid_step is not None and not _is_on_grid(record.event_time, grid_step):
                off_grid_records.append((
                    record.pair, record.event_time, grid_step,
                ))
        if result.trusted and record.event_time is not None:
            trusted_event_keys.append((record.pair, record.event_time))
            trusted_event_times.append(record.event_time)
            if record.pair is not None:
                trusted_pair_values.add(record.pair)

    duplicate_counts = Counter(all_event_keys)
    duplicates = sum(count - 1 for count in duplicate_counts.values() if count > 1)
    unique_keys = sorted(
        set(trusted_event_keys), key=lambda item: (str(item[0]), item[1]),
    )
    unique_events = len(unique_keys)
    last_trusted_event = max(trusted_event_times) if trusted_event_times else None

    mixed_scope = len(trusted_pair_values) > 1
    if mixed_scope:
        series_reasons.append("MIXED_SERIES_SCOPE")
    if duplicates:
        series_reasons.append(REASON_DUPLICATES)
    off_grid = bool(off_grid_records)
    if off_grid:
        series_reasons.append(REASON_OFF_GRID)
    if future_events:
        series_reasons.append(REASON_FUTURE_EVENT_TIMESTAMP)
    if future_collections:
        series_reasons.append(REASON_FUTURE_COLLECTION_TIMESTAMP)

    stale = False
    oi_age_hours = None
    if eval_valid and last_trusted_event is not None:
        oi_age_hours = (
            evaluation_time - last_trusted_event
        ).total_seconds() / 3600.0
        if max_age is not None and oi_age_hours > max_age:
            stale = True
            series_reasons.append(REASON_STALE_OI)

    expected_events: Any = NOT_AVAILABLE
    missing_events: Any = NOT_AVAILABLE
    coverage_pct: Any = NOT_AVAILABLE
    gaps: list[dict] = []
    na_coverage = bool(
        not unique_keys or off_grid or future_events or future_collections
        or mixed_scope or not eval_valid or grid_step is None
    )
    if not unique_keys:
        series_reasons.append(REASON_ZERO_DENOMINATOR)
    elif grid_step is not None and not na_coverage:
        step_sec = int(round(grid_step * 3600.0))
        missing_total = 0
        for (pair_a, ts_a), (pair_b, ts_b) in zip(unique_keys, unique_keys[1:]):
            if pair_a != pair_b:
                mixed_scope = True
                na_coverage = True
                series_reasons.append("MIXED_SERIES_SCOPE")
                break
            delta_sec = (ts_b - ts_a).total_seconds()
            ratio = delta_sec / step_sec
            nearest = round(ratio)
            steps = int(nearest) if abs(ratio - nearest) <= 1e-9 else int(math.ceil(ratio))
            if steps > 1:
                missing = steps - 1
                missing_total += missing
                gaps.append({"after": ts_a, "before": ts_b, "missing": missing})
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
        and not future_collections and not stale and not mixed_scope
        and legacy_records == 0 and eval_valid and max_age_reason is None
        and step_reason is None
    )
    if trusted:
        derived_state = DERIVED_TRUSTED
    elif off_grid or future_events or future_collections or mixed_scope or not eval_valid:
        derived_state = DERIVED_INCOMPLETE
    elif stale:
        derived_state = DERIVED_STALE
    elif legacy_records:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif gaps or duplicates or missing_events not in (0, NOT_AVAILABLE):
        derived_state = DERIVED_INCOMPLETE
    elif status_counts.get(STATUS_ERROR):
        derived_state = DERIVED_ERROR
    elif status_counts.get(STATUS_MISSING):
        derived_state = DERIVED_MISSING
    elif not unique_events:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED
    return OISeriesResult(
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
        future_collections=future_collections,
        stale=stale,
        trusted_events=trusted_events,
        grid_policy_supplied=expected_step_hours is not None,
        grid_step_hours=grid_step,
        max_age_hours=max_age,
        oi_age_hours=oi_age_hours,
        last_event_timestamp=last_trusted_event,
    )
