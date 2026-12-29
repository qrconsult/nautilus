"""Pure semantic contract validation for DerivativesMetric snapshots (F6-1).

Dependency-free: no Django ORM/model imports, no network, scheduler, collector,
writer or consumer imports. This module implements current-snapshot validation
only. It never claims settled funding, continuous OI history or clock fallback.

Explicit non-overridable semantics flags are present on every result:
- ``current_snapshot_only = True``
- ``settled_funding_claimed = False``
- ``continuous_oi_history_claimed = False``
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Any, Sequence

DERIVATIVES_STATUSES: tuple[str, ...] = ("OK", "PARTIAL", "MISSING", "ERROR")
DERIVATIVES_STATUS_CHOICES = (
    ("OK", "OK"),
    ("PARTIAL", "PARTIAL"),
    ("MISSING", "MISSING"),
    ("ERROR", "ERROR"),
)
FIELD_STATUSES: tuple[str, ...] = (
    "OK", "MISSING", "ERROR", "NOT_APPLICABLE",
)
FIELD_STATUS_CHOICES = (
    ("OK", "OK"),
    ("MISSING", "MISSING"),
    ("ERROR", "ERROR"),
    ("NOT_APPLICABLE", "NOT_APPLICABLE"),
)
STATUS_OK = "OK"
STATUS_PARTIAL = "PARTIAL"
STATUS_MISSING = "MISSING"
STATUS_ERROR = "ERROR"
STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"
APPROVED_DERIVATIVES_SCHEMA_VERSION = "deriv-snapshot-contract-v1"
APPROVED_DERIV_SCHEMA_VERSION = APPROVED_DERIVATIVES_SCHEMA_VERSION
DERIVATIVES_SCHEMA_VERSION = APPROVED_DERIVATIVES_SCHEMA_VERSION
DEFAULT_DERIV_MAX_AGE_MINUTES = 15.0
NOT_AVAILABLE = "NOT_AVAILABLE"
CURRENT_SNAPSHOT_ONLY = True
SETTLED_FUNDING_CLAIMED = False
CONTINUOUS_OI_HISTORY_CLAIMED = False

DERIVED_TRUSTED = "TRUSTED"
DERIVED_PARTIAL = "PARTIAL"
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
REASON_INVALID_FIELD_STATUS = "INVALID_FIELD_STATUS"
REASON_STATUS_FIELD_MISMATCH = "STATUS_FIELD_MISMATCH"
REASON_MISSING_EVALUATION_TIME = "MISSING_EVALUATION_TIME"
REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_MISSING_EVENT_TIME = "MISSING_EVENT_TIME"
REASON_NAIVE_EVENT_TIME = "NAIVE_EVENT_TIME"
REASON_EVENT_TIME_NOT_UTC = "EVENT_TIME_NOT_UTC"
REASON_MISSING_COLLECTION_TIME = "MISSING_COLLECTION_TIME"
REASON_NAIVE_COLLECTION_TIME = "NAIVE_COLLECTION_TIME"
REASON_COLLECTION_TIME_NOT_UTC = "COLLECTION_TIME_NOT_UTC"
REASON_MISSING_TIMESTAMP = "MISSING_TIMESTAMP"
REASON_TS_MIRROR_MISMATCH = "TIMESTAMP_EVENT_TIME_MISMATCH"
REASON_MISSING_SOURCE_EXCHANGE = "MISSING_SOURCE_EXCHANGE"
REASON_INVALID_SOURCE_EXCHANGE = "INVALID_SOURCE_EXCHANGE"
REASON_MISSING_SCHEMA_VERSION = "MISSING_SCHEMA_INGESTION_VERSION"
REASON_INVALID_SCHEMA_VERSION = "INVALID_SCHEMA_INGESTION_VERSION"
REASON_PROVENANCE_INCOMPLETE = "PROVENANCE_INCOMPLETE"
REASON_FUTURE_EVENT_TIMESTAMP = "FUTURE_EVENT_TIMESTAMP"
REASON_FUTURE_COLLECTION_TIMESTAMP = "FUTURE_COLLECTION_TIMESTAMP"
REASON_STALE_SNAPSHOT = "STALE_SNAPSHOT"
REASON_STALE_DERIVATIVES = REASON_STALE_SNAPSHOT
REASON_INVALID_MAX_AGE_MINUTES = "INVALID_MAX_AGE_MINUTES"
REASON_MISSING_FUNDING_RATE = "MISSING_FUNDING_RATE"
REASON_MISSING_OPEN_INTEREST = "MISSING_OPEN_INTEREST"
REASON_MISSING_MARK_PRICE = "MISSING_MARK_PRICE"
REASON_MISSING_SPOT_PRICE = "MISSING_SPOT_PRICE"
REASON_UNEXPECTED_VALUE = "UNEXPECTED_VALUE"
REASON_INVALID_VALUE = "INVALID_VALUE"
REASON_DUPLICATES = "DUPLICATES"
REASON_EMPTY_SERIES = "EMPTY_SERIES"

LEGACY_FIELDS = (
    "event_time", "collection_time", "source_exchange", "status",
    "schema_ingestion_version", "funding_status", "oi_status",
    "mark_status", "spot_status",
)


@dataclass(frozen=True)
class DerivativesRecord:
    """In-memory current snapshot candidate (no DB/network claim)."""

    pair: str | None = None
    timestamp: datetime | None = None
    event_time: datetime | None = None
    collection_time: datetime | None = None
    funding_rate: Any = None
    predicted_funding_rate: Any = None
    open_interest: Any = None
    open_interest_usd: Any = None
    mark_price: Any = None
    spot_price: Any = None
    next_funding_time: Any = None
    status: str | None = None
    funding_status: str | None = None
    oi_status: str | None = None
    mark_status: str | None = None
    spot_status: str | None = None
    source_exchange: str | None = None
    schema_ingestion_version: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    is_legacy: bool | None = None

    @property
    def event_timestamp(self) -> datetime | None:
        return self.event_time

    @property
    def collection_timestamp(self) -> datetime | None:
        return self.collection_time


DerivativesSnapshotRecord = DerivativesRecord
DerivativesMetricRecord = DerivativesRecord


@dataclass(frozen=True)
class DerivativesValidationResult:
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    status_ok: bool = False
    partial: bool = False
    provenance_complete: bool = False
    field_statuses_valid: bool = False
    funding_trusted: bool = False
    oi_trusted: bool = False
    mark_trusted: bool = False
    spot_trusted: bool = False
    event_time_valid: bool = False
    collection_time_valid: bool = False
    future_event: bool = False
    future_collection: bool = False
    stale: bool = False
    legacy: bool = False
    is_fresh: bool = False
    snapshot_age_minutes: float | None = None
    max_age_minutes: float | None = DEFAULT_DERIV_MAX_AGE_MINUTES
    current_snapshot_only: bool = CURRENT_SNAPSHOT_ONLY
    settled_funding_claimed: bool = SETTLED_FUNDING_CLAIMED
    continuous_oi_history_claimed: bool = CONTINUOUS_OI_HISTORY_CLAIMED
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE


@dataclass(frozen=True)
class DerivativesBatchResult:
    trusted: bool
    derived_state: str
    reasons: tuple[str, ...] = ()
    records: int = 0
    trusted_records: int = 0
    unique_events: int = 0
    duplicates: int = 0
    legacy_records: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    stale: bool = False
    future_events: int = 0
    future_collections: int = 0
    funding_trusted_records: int = 0
    oi_trusted_records: int = 0
    mark_trusted_records: int = 0
    spot_trusted_records: int = 0
    last_event_timestamp: datetime | None = None
    max_age_minutes: float | None = DEFAULT_DERIV_MAX_AGE_MINUTES
    current_snapshot_only: bool = CURRENT_SNAPSHOT_ONLY
    settled_funding_claimed: bool = SETTLED_FUNDING_CLAIMED
    continuous_oi_history_claimed: bool = CONTINUOUS_OI_HISTORY_CLAIMED


DerivativesSeriesResult = DerivativesBatchResult


def is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def is_legacy_derivatives_record(record: DerivativesRecord) -> bool:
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


def _normalize_max_age_minutes(value: Any):
    if value is None:
        return float(DEFAULT_DERIV_MAX_AGE_MINUTES), None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    if not math.isfinite(amount) or amount <= 0:
        return None, REASON_INVALID_MAX_AGE_MINUTES
    return amount, None


def _field_status_is_valid(value: Any) -> bool:
    return value in FIELD_STATUSES


def _value_matches_ok(role: str, record: DerivativesRecord, reasons: list[str]) -> bool:
    valid = True
    if role == "funding":
        if record.funding_rate is None:
            reasons.append(REASON_MISSING_FUNDING_RATE)
            valid = False
        else:
            try:
                _coerce_decimal(record.funding_rate)
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
        if record.predicted_funding_rate is not None:
            try:
                _coerce_decimal(record.predicted_funding_rate)
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
    elif role == "oi":
        if record.open_interest is None:
            reasons.append(REASON_MISSING_OPEN_INTEREST)
            valid = False
        else:
            try:
                value = _coerce_decimal(record.open_interest)
                if value < 0:
                    raise ValueError("negative open interest")
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
        if record.open_interest_usd is not None:
            try:
                value = _coerce_decimal(record.open_interest_usd)
                if value < 0:
                    raise ValueError("negative open interest usd")
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
    elif role == "mark":
        if record.mark_price is None:
            reasons.append(REASON_MISSING_MARK_PRICE)
            valid = False
        else:
            try:
                value = _coerce_decimal(record.mark_price)
                if value < 0:
                    raise ValueError("negative mark price")
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
    elif role == "spot":
        if record.spot_price is None:
            reasons.append(REASON_MISSING_SPOT_PRICE)
            valid = False
        else:
            try:
                value = _coerce_decimal(record.spot_price)
                if value < 0:
                    raise ValueError("negative spot price")
            except (ValueError, ArithmeticError):
                reasons.append(REASON_INVALID_VALUE)
                valid = False
    return valid


def _value_matches_null(role: str, record: DerivativesRecord) -> bool:
    if role == "funding":
        return (
            record.funding_rate is None
            and record.predicted_funding_rate is None
        )
    if role == "oi":
        return (
            record.open_interest is None
            and record.open_interest_usd is None
        )
    if role == "mark":
        return record.mark_price is None
    if role == "spot":
        return record.spot_price is None
    return True


def validate_derivatives_snapshot(
    record: DerivativesRecord,
    *,
    evaluation_time: datetime | None = None,
    max_age_minutes: float | None = None,
) -> DerivativesValidationResult:
    """Validate one current snapshot candidate fail-closed (pure/in-memory)."""
    max_age, max_age_reason = _normalize_max_age_minutes(max_age_minutes)
    if is_legacy_derivatives_record(record):
        return DerivativesValidationResult(
            trusted=False,
            derived_state=DERIVED_LEGACY_UNTRUSTED,
            reasons=(REASON_LEGACY_ROW,),
            legacy=True,
            max_age_minutes=max_age,
        )

    reasons: list[str] = []
    if max_age_reason:
        reasons.append(max_age_reason)

    eval_valid = is_utc_aware(evaluation_time)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not eval_valid:
        reasons.append(REASON_INVALID_EVALUATION_TIME)

    status = record.status
    status_valid = status in DERIVATIVES_STATUSES
    status_ok = status == STATUS_OK
    partial = status == STATUS_PARTIAL
    if not status_valid:
        reasons.append(REASON_INVALID_STATUS)
    elif status == STATUS_MISSING:
        reasons.append(REASON_STATUS_MISSING)
    elif status == STATUS_ERROR:
        reasons.append(REASON_STATUS_ERROR)

    field_status_map = {
        "funding": record.funding_status,
        "oi": record.oi_status,
        "mark": record.mark_status,
        "spot": record.spot_status,
    }
    field_statuses_valid = all(
        _field_status_is_valid(value) for value in field_status_map.values()
    )
    if not field_statuses_valid:
        reasons.append(REASON_INVALID_FIELD_STATUS)

    if record.timestamp is None:
        reasons.append(REASON_MISSING_TIMESTAMP)

    event_present = record.event_time is not None
    event_reason = _timestamp_reason(record.event_time, "event")
    if event_reason:
        if status in (STATUS_OK, STATUS_PARTIAL) or event_present:
            reasons.append(event_reason)
    event_valid = bool(
        event_present and isinstance(record.event_time, datetime)
        and is_utc_aware(record.event_time)
    )

    collection_present = record.collection_time is not None
    collection_reason = _timestamp_reason(record.collection_time, "collection")
    if collection_reason:
        if status_valid or collection_present:
            reasons.append(collection_reason)
    collection_valid = bool(
        collection_present and isinstance(record.collection_time, datetime)
        and is_utc_aware(record.collection_time)
    )

    if event_present and record.timestamp != record.event_time:
        reasons.append(REASON_TS_MIRROR_MISMATCH)

    source = record.source_exchange
    source_valid = False
    if source is None:
        if status in (STATUS_OK, STATUS_PARTIAL):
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
        if status in (STATUS_OK, STATUS_PARTIAL):
            reasons.append(REASON_MISSING_SCHEMA_VERSION)
    elif version != APPROVED_DERIVATIVES_SCHEMA_VERSION:
        reasons.append(REASON_INVALID_SCHEMA_VERSION)
    else:
        version_valid = True

    future_event = bool(
        eval_valid and event_valid and record.event_time > evaluation_time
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
        event_present and event_valid
        and record.timestamp is not None
        and record.timestamp == record.event_time
        and collection_valid and source_valid and version_valid
        and status_valid
    )
    if status in (STATUS_OK, STATUS_PARTIAL) and not provenance_complete:
        if REASON_PROVENANCE_INCOMPLETE not in reasons:
            reasons.append(REASON_PROVENANCE_INCOMPLETE)

    field_value_valid = {
        "funding": False,
        "oi": False,
        "mark": False,
        "spot": False,
    }
    for role, field_status in field_status_map.items():
        if not _field_status_is_valid(field_status):
            continue
        if field_status == STATUS_OK:
            field_value_valid[role] = _value_matches_ok(role, record, reasons)
        else:
            if _value_matches_null(role, record):
                field_value_valid[role] = True
            else:
                reasons.append(REASON_UNEXPECTED_VALUE)
                field_value_valid[role] = False

    # Overall status must be consistent with per-field status semantics.
    valid_field_statuses = [
        value for value in field_status_map.values()
        if _field_status_is_valid(value)
    ]
    status_consistent = True
    if status == STATUS_OK:
        status_consistent = (
            all(value != "MISSING" and value != "ERROR"
                for value in valid_field_statuses)
            and any(value == "OK" for value in valid_field_statuses)
        )
    elif status == STATUS_PARTIAL:
        status_consistent = (
            any(value == "OK" for value in valid_field_statuses)
            and any(value in ("MISSING", "ERROR")
                for value in valid_field_statuses)
        )
    elif status == STATUS_MISSING:
        status_consistent = (
            all(value != "OK" and value != "ERROR"
                for value in valid_field_statuses)
            and any(value == "MISSING" for value in valid_field_statuses)
        )
    elif status == STATUS_ERROR:
        status_consistent = (
            all(value != "OK" for value in valid_field_statuses)
            and any(value == "ERROR" for value in valid_field_statuses)
        )
    elif status_valid:
        status_consistent = False
    if status_valid and not status_consistent:
        reasons.append(REASON_STATUS_FIELD_MISMATCH)

    stale = False
    snapshot_age_minutes = None
    if eval_valid and event_valid:
        snapshot_age_minutes = (
            evaluation_time - record.event_time
        ).total_seconds() / 60.0
        if max_age is not None and snapshot_age_minutes > max_age:
            stale = True
            reasons.append(REASON_STALE_SNAPSHOT)

    reasons = list(dict.fromkeys(reasons))
    is_fresh = bool(
        eval_valid and event_valid and not stale
        and not future_event and not future_collection
    )
    row_contract_ok = bool(
        status in (STATUS_OK, STATUS_PARTIAL)
        and status_valid
        and field_statuses_valid
        and provenance_complete
        and eval_valid
        and event_valid
        and collection_valid
        and source_valid
        and version_valid
        and not future_event
        and not future_collection
        and not stale
        and max_age_reason is None
        and not reasons
    )
    funding_trusted = bool(
        row_contract_ok and record.funding_status == STATUS_OK
        and field_value_valid["funding"]
    )
    oi_trusted = bool(
        row_contract_ok and record.oi_status == STATUS_OK
        and field_value_valid["oi"]
    )
    mark_trusted = bool(
        row_contract_ok and record.mark_status == STATUS_OK
        and field_value_valid["mark"]
    )
    spot_trusted = bool(
        row_contract_ok and record.spot_status == STATUS_OK
        and field_value_valid["spot"]
    )
    trusted = row_contract_ok

    if trusted:
        derived_state = DERIVED_PARTIAL if partial else DERIVED_TRUSTED
    elif not eval_valid or future_event or future_collection:
        derived_state = DERIVED_INCOMPLETE
    elif stale:
        derived_state = DERIVED_STALE
    elif status == STATUS_ERROR:
        derived_state = DERIVED_ERROR
    elif status == STATUS_MISSING:
        derived_state = DERIVED_MISSING
    else:
        derived_state = DERIVED_UNTRUSTED

    return DerivativesValidationResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(reasons),
        status_ok=status_ok,
        partial=partial,
        provenance_complete=provenance_complete,
        field_statuses_valid=field_statuses_valid,
        funding_trusted=funding_trusted,
        oi_trusted=oi_trusted,
        mark_trusted=mark_trusted,
        spot_trusted=spot_trusted,
        event_time_valid=event_valid,
        collection_time_valid=collection_valid,
        future_event=future_event,
        future_collection=future_collection,
        stale=stale,
        legacy=False,
        is_fresh=is_fresh,
        snapshot_age_minutes=snapshot_age_minutes,
        max_age_minutes=max_age,
        current_snapshot_only=CURRENT_SNAPSHOT_ONLY,
        settled_funding_claimed=SETTLED_FUNDING_CLAIMED,
        continuous_oi_history_claimed=CONTINUOUS_OI_HISTORY_CLAIMED,
    )


validate_derivatives_record = validate_derivatives_snapshot
validate_derivative_snapshot = validate_derivatives_snapshot
validate_derivatives_metric_record = validate_derivatives_snapshot


def evaluate_derivatives_snapshots(
    records: Sequence[DerivativesRecord],
    *,
    evaluation_time: datetime | None = None,
    max_age_minutes: float | None = None,
) -> DerivativesBatchResult:
    """Pure batch diagnostics for current snapshots (no DB/network/mutation)."""
    record_list = list(records or [])
    max_age, max_age_reason = _normalize_max_age_minutes(max_age_minutes)
    if not record_list:
        empty_reasons: list[str] = [REASON_EMPTY_SERIES]
        if max_age_reason:
            empty_reasons.append(max_age_reason)
        if evaluation_time is None:
            empty_reasons.append(REASON_MISSING_EVALUATION_TIME)
        elif not is_utc_aware(evaluation_time):
            empty_reasons.append(REASON_INVALID_EVALUATION_TIME)
        return DerivativesBatchResult(
            trusted=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=tuple(dict.fromkeys(empty_reasons)),
            max_age_minutes=max_age,
        )

    reasons: list[str] = []
    if max_age_reason:
        reasons.append(max_age_reason)
    eval_valid = is_utc_aware(evaluation_time)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not eval_valid:
        reasons.append(REASON_INVALID_EVALUATION_TIME)

    status_counts: dict[str, int] = {}
    legacy_records = 0
    trusted_records = 0
    all_trusted = True
    any_partial = False
    stale = False
    future_events = 0
    future_collections = 0
    funding_trusted_records = 0
    oi_trusted_records = 0
    mark_trusted_records = 0
    spot_trusted_records = 0
    trusted_event_keys: list[tuple[Any, datetime]] = []
    trusted_event_times: list[datetime] = []

    for record in record_list:
        result = validate_derivatives_snapshot(
            record,
            evaluation_time=evaluation_time,
            max_age_minutes=max_age_minutes,
        )
        reasons.extend(result.reasons)
        if result.legacy:
            legacy_records += 1
        if record.status in DERIVATIVES_STATUSES:
            status_counts[record.status] = status_counts.get(record.status, 0) + 1
        if result.trusted:
            trusted_records += 1
        else:
            all_trusted = False
        if result.partial:
            any_partial = True
        if result.stale:
            stale = True
        if result.future_event:
            future_events += 1
        if result.future_collection:
            future_collections += 1
        if result.funding_trusted:
            funding_trusted_records += 1
        if result.oi_trusted:
            oi_trusted_records += 1
        if result.mark_trusted:
            mark_trusted_records += 1
        if result.spot_trusted:
            spot_trusted_records += 1
        if (
            record.status in (STATUS_OK, STATUS_PARTIAL)
            and result.event_time_valid
            and record.event_time is not None
        ):
            trusted_event_keys.append((record.pair, record.event_time))
            if result.trusted:
                trusted_event_times.append(record.event_time)

    duplicate_counts = Counter(trusted_event_keys)
    duplicates = sum(
        count - 1 for count in duplicate_counts.values() if count > 1
    )
    unique_events = len(set(trusted_event_keys))
    last_trusted_event = (
        max(trusted_event_times) if trusted_event_times else None
    )
    if duplicates:
        reasons.append(REASON_DUPLICATES)
    if stale:
        reasons.append(REASON_STALE_SNAPSHOT)
    if future_events:
        reasons.append(REASON_FUTURE_EVENT_TIMESTAMP)
    if future_collections:
        reasons.append(REASON_FUTURE_COLLECTION_TIMESTAMP)
    reasons = list(dict.fromkeys(reasons))

    trusted = bool(
        all_trusted and trusted_records == len(record_list)
        and unique_events > 0 and duplicates == 0 and not reasons
        and eval_valid and max_age_reason is None and legacy_records == 0
    )
    if trusted:
        derived_state = DERIVED_PARTIAL if any_partial else DERIVED_TRUSTED
    elif stale:
        derived_state = DERIVED_STALE
    elif legacy_records:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif (
        duplicates or future_events or future_collections
        or not eval_valid or max_age_reason
    ):
        derived_state = DERIVED_INCOMPLETE
    elif status_counts.get(STATUS_ERROR):
        derived_state = DERIVED_ERROR
    elif status_counts.get(STATUS_MISSING):
        derived_state = DERIVED_MISSING
    elif not trusted_records:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED

    return DerivativesBatchResult(
        trusted=trusted,
        derived_state=derived_state,
        reasons=tuple(reasons),
        records=len(record_list),
        trusted_records=trusted_records,
        unique_events=unique_events,
        duplicates=duplicates,
        legacy_records=legacy_records,
        status_counts=status_counts,
        stale=stale,
        future_events=future_events,
        future_collections=future_collections,
        funding_trusted_records=funding_trusted_records,
        oi_trusted_records=oi_trusted_records,
        mark_trusted_records=mark_trusted_records,
        spot_trusted_records=spot_trusted_records,
        last_event_timestamp=last_trusted_event,
        max_age_minutes=max_age,
        current_snapshot_only=CURRENT_SNAPSHOT_ONLY,
        settled_funding_claimed=SETTLED_FUNDING_CLAIMED,
        continuous_oi_history_claimed=CONTINUOUS_OI_HISTORY_CLAIMED,
    )


evaluate_derivatives_series = evaluate_derivatives_snapshots
evaluate_derivatives_batch = evaluate_derivatives_snapshots
