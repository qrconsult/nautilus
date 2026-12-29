"""Central read-only DerivativesMetric snapshot admission API (F6-3A).

Bounded, strictly read-only admission over the accepted F6-1 DerivativesMetric
schema and pure ``derivatives_contract`` semantics. Every point/result exposes
non-overridable current-snapshot-only invariants:
- ``current_snapshot_only = True``
- ``settled_funding_claimed = False``
- ``continuous_oi_history_claimed = False``

No writes, mutations, repairs, promotions, external fallbacks, clock fallbacks
or network/runtime actions occur here. Legacy rows remain untrusted/unchanged;
MISSING/ERROR observations never count as trusted coverage and are never
converted to zero. Spot pairs use the existing no-colon symbol convention.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
import math
from typing import Any

from apps.exchanges.models import TradingPair

from .derivatives_contract import (
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
    DEFAULT_DERIV_MAX_AGE_MINUTES,
    DERIVED_ERROR,
    DERIVED_INCOMPLETE,
    DERIVED_LEGACY_UNTRUSTED,
    DERIVED_MISSING,
    DERIVED_PARTIAL,
    DERIVED_STALE,
    DERIVED_TRUSTED,
    DERIVED_UNTRUSTED,
    DERIVATIVES_STATUSES,
    REASON_DUPLICATES,
    REASON_EMPTY_SERIES,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_FIELD_STATUS,
    REASON_INVALID_MAX_AGE_MINUTES,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_VALUE,
    REASON_LEGACY_ROW,
    REASON_MISSING_EVALUATION_TIME,
    REASON_STALE_SNAPSHOT,
    REASON_STATUS_ERROR,
    REASON_STATUS_FIELD_MISMATCH,
    REASON_STATUS_MISSING,
    SCORE_STATE_UNAVAILABLE,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_NOT_APPLICABLE,
    STATUS_OK,
    STATUS_PARTIAL,
    DerivativesRecord,
    is_utc_aware,
    validate_derivatives_snapshot,
)
from .models import DerivativesMetric

DERIVED_UNAVAILABLE = "UNAVAILABLE"
DERIVED_NOT_APPLICABLE = "NOT_APPLICABLE"

REASON_READ_UNAVAILABLE = "READ_UNAVAILABLE"
REASON_NOT_APPLICABLE = "NOT_APPLICABLE"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_ADMISSION_LOOKBACK = "INVALID_ADMISSION_LOOKBACK"
REASON_INVALID_REQUIRED_FIELDS = "INVALID_REQUIRED_FIELDS"
REASON_REQUIRED_FIELD_UNTRUSTED = "REQUIRED_FIELD_UNTRUSTED"
REASON_MIXED_SCOPE = "MIXED_SERIES_SCOPE"

DEFAULT_ADMISSION_LOOKBACK = 20
MAX_ADMISSION_LOOKBACK = 500
VALID_REQUIRED_FIELDS = ("funding", "oi", "mark", "spot")

# Structural admission uses an effectively unbounded age; the result-level
# task-dependent staleness policy is applied explicitly to the latest snapshot.
_STRUCTURAL_MAX_AGE_MINUTES = 10 ** 9


@dataclass(frozen=True)
class DerivativesSnapshotPoint:
    """One admitted trusted/partial current DerivativesMetric snapshot point."""

    pair_id: int | None = None
    metric_id: int | None = None
    event_timestamp: datetime | None = None
    collection_timestamp: datetime | None = None
    status: str | None = None
    funding_status: str | None = None
    oi_status: str | None = None
    mark_status: str | None = None
    spot_status: str | None = None
    funding_trusted: bool = False
    oi_trusted: bool = False
    mark_trusted: bool = False
    spot_trusted: bool = False
    funding_rate: Decimal | None = None
    predicted_funding_rate: Decimal | None = None
    open_interest: Decimal | None = None
    open_interest_usd: Decimal | None = None
    mark_price: Decimal | None = None
    spot_price: Decimal | None = None
    next_funding_time: datetime | None = None
    source_exchange: str | None = None
    schema_ingestion_version: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    current_snapshot_only: bool = field(default=True, init=False)
    settled_funding_claimed: bool = field(default=False, init=False)
    continuous_oi_history_claimed: bool = field(default=False, init=False)

    def __post_init__(self):
        for flag, values in (
            (
                self.funding_trusted,
                (
                    self.funding_rate,
                    self.predicted_funding_rate,
                    self.next_funding_time,
                ),
            ),
            (self.oi_trusted, (self.open_interest, self.open_interest_usd)),
            (self.mark_trusted, (self.mark_price,)),
            (self.spot_trusted, (self.spot_price,)),
        ):
            if not flag and any(value is not None for value in values):
                raise ValueError("untrusted snapshot field must be None")


@dataclass(frozen=True)
class DerivativesAdmissionResult:
    """Read-only central DerivativesMetric admission result plus diagnostics."""

    pair_id: int | None = None
    is_spot_pair: bool = False
    evaluation_time: datetime | None = None
    trusted: bool = False
    partial: bool = False
    derived_state: str = DERIVED_INCOMPLETE
    reasons: tuple[str, ...] = ()
    reason_counts: dict[str, int] = field(default_factory=dict)
    rows: tuple = ()
    points: tuple[DerivativesSnapshotPoint, ...] = ()
    latest_point: DerivativesSnapshotPoint | None = None
    funding_trusted: bool = False
    oi_trusted: bool = False
    mark_trusted: bool = False
    spot_trusted: bool = False
    funding_status: str | None = None
    oi_status: str | None = None
    mark_status: str | None = None
    spot_status: str | None = None
    raw_rows: int = 0
    trusted_rows: int = 0
    partial_rows: int = 0
    unique_events: int = 0
    duplicates: int = 0
    legacy_rows: int = 0
    missing_observations: int = 0
    error_observations: int = 0
    invalid_rows: int = 0
    future_events: int = 0
    future_collections: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    stale: bool = False
    snapshot_age_minutes: float | None = None
    max_age_minutes: float | None = None
    last_event_timestamp: datetime | None = None
    lookback: int | None = None
    required_fields: tuple[str, ...] | None = None
    score: None = None
    score_state: str = SCORE_STATE_UNAVAILABLE
    current_snapshot_only: bool = field(default=True, init=False)
    settled_funding_claimed: bool = field(default=False, init=False)
    continuous_oi_history_claimed: bool = field(default=False, init=False)

    @property
    def diagnostics(self) -> dict:
        return {
            "pair_id": self.pair_id,
            "is_spot_pair": self.is_spot_pair,
            "evaluation_time": self.evaluation_time,
            "trusted": self.trusted,
            "partial": self.partial,
            "derived_state": self.derived_state,
            "reasons": self.reasons,
            "reason_counts": dict(self.reason_counts),
            "rows_count": len(self.rows),
            "points_count": len(self.points),
            "funding_trusted": self.funding_trusted,
            "oi_trusted": self.oi_trusted,
            "mark_trusted": self.mark_trusted,
            "spot_trusted": self.spot_trusted,
            "funding_status": self.funding_status,
            "oi_status": self.oi_status,
            "mark_status": self.mark_status,
            "spot_status": self.spot_status,
            "raw_rows": self.raw_rows,
            "trusted_rows": self.trusted_rows,
            "partial_rows": self.partial_rows,
            "unique_events": self.unique_events,
            "duplicates": self.duplicates,
            "legacy_rows": self.legacy_rows,
            "missing_observations": self.missing_observations,
            "error_observations": self.error_observations,
            "invalid_rows": self.invalid_rows,
            "future_events": self.future_events,
            "future_collections": self.future_collections,
            "status_counts": dict(self.status_counts),
            "stale": self.stale,
            "snapshot_age_minutes": self.snapshot_age_minutes,
            "max_age_minutes": self.max_age_minutes,
            "last_event_timestamp": self.last_event_timestamp,
            "lookback": self.lookback,
            "required_fields": self.required_fields,
            "score": self.score,
            "score_state": self.score_state,
            "current_snapshot_only": self.current_snapshot_only,
            "settled_funding_claimed": self.settled_funding_claimed,
            "continuous_oi_history_claimed": self.continuous_oi_history_claimed,
        }


def _validate_pair_for_admission(pair) -> tuple[int | None, str | None, str | None]:
    if not isinstance(pair, TradingPair):
        return None, None, REASON_INVALID_PAIR
    pair_id = getattr(pair, "pk", None)
    if pair_id is None:
        return None, None, REASON_INVALID_PAIR
    pair_state = getattr(pair, "_state", None)
    if pair_state is not None and getattr(pair_state, "adding", False):
        return None, None, REASON_INVALID_PAIR
    if not getattr(pair, "exchange_id", None):
        return pair_id, None, REASON_INVALID_PAIR
    symbol = getattr(pair, "symbol", None)
    if not isinstance(symbol, str) or not symbol.strip():
        return pair_id, None, REASON_INVALID_PAIR
    try:
        exchange = pair.exchange
    except Exception:
        return pair_id, None, REASON_INVALID_PAIR
    if exchange is None or getattr(exchange, "pk", None) is None:
        return pair_id, None, REASON_INVALID_PAIR
    exchange_state = getattr(exchange, "_state", None)
    if exchange_state is not None and getattr(exchange_state, "adding", False):
        return pair_id, None, REASON_INVALID_PAIR
    exchange_id = getattr(exchange, "exchange_id", None)
    if (
        not isinstance(exchange_id, str)
        or not exchange_id
        or exchange_id != exchange_id.strip()
        or len(exchange_id) > 32
    ):
        return pair_id, None, REASON_INVALID_PAIR
    return pair_id, exchange_id, None


def _normalize_lookback(lookback):
    if lookback is None:
        return DEFAULT_ADMISSION_LOOKBACK, None
    if isinstance(lookback, bool):
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    try:
        need = int(lookback)
    except (TypeError, ValueError):
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    if need <= 0 or need > MAX_ADMISSION_LOOKBACK:
        return None, REASON_INVALID_ADMISSION_LOOKBACK
    return need, None


def _normalize_max_age_minutes(max_age_minutes):
    if max_age_minutes is None:
        return float(DEFAULT_DERIV_MAX_AGE_MINUTES), None
    if isinstance(max_age_minutes, bool) or not isinstance(
        max_age_minutes, (int, float, Decimal),
    ):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    try:
        value = float(max_age_minutes)
    except (TypeError, ValueError, OverflowError):
        return None, REASON_INVALID_MAX_AGE_MINUTES
    if not math.isfinite(value) or value <= 0:
        return None, REASON_INVALID_MAX_AGE_MINUTES
    return value, None


def _normalize_required_fields(required_fields):
    if required_fields is None:
        return None, None
    if isinstance(required_fields, (str, bytes, bytearray)):
        return None, REASON_INVALID_REQUIRED_FIELDS
    try:
        raw_values = list(required_fields)
    except TypeError:
        return None, REASON_INVALID_REQUIRED_FIELDS
    for field_name in raw_values:
        if not isinstance(field_name, str) or field_name not in VALID_REQUIRED_FIELDS:
            return None, REASON_INVALID_REQUIRED_FIELDS
    if isinstance(required_fields, (set, frozenset)):
        normalized = tuple(
            field_name for field_name in VALID_REQUIRED_FIELDS
            if field_name in set(raw_values)
        )
    else:
        normalized = tuple(dict.fromkeys(raw_values))
    return normalized, None


def _is_spot_symbol(symbol) -> bool:
    return isinstance(symbol, str) and ":" not in symbol


def _normalize_decimal(value, *, nonnegative: bool = False) -> Decimal:
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ValueError("invalid numeric value")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite numeric value")
        result = Decimal(repr(value))
    else:
        result = Decimal(value)
    if not result.is_finite():
        raise ValueError("invalid numeric value")
    if nonnegative and result < 0:
        raise ValueError("invalid numeric value")
    return result


def _scope_rows_for_admission(rows, need):
    if len(rows) <= need:
        return list(rows)

    def sort_key(item):
        index, row = item
        identity = getattr(row, "event_timestamp", None)
        if identity is None:
            identity = getattr(row, "timestamp", None)
        if isinstance(identity, datetime):
            if identity.tzinfo is None:
                identity = identity.replace(tzinfo=dt_timezone.utc)
            return (0, identity.timestamp(), index)
        return (1, 0.0, index)

    ordered = [row for _, row in sorted(enumerate(rows), key=sort_key)]
    return ordered[-need:]


def _admission_precheck(pair, lookback, evaluation_time, max_age_minutes,
                        required_fields):
    pair_id, pair_exchange_id, pair_reason = _validate_pair_for_admission(pair)
    reasons = []
    if pair_reason:
        reasons.append(pair_reason)
    if evaluation_time is None:
        reasons.append(REASON_MISSING_EVALUATION_TIME)
    elif not is_utc_aware(evaluation_time):
        reasons.append(REASON_INVALID_EVALUATION_TIME)
    need, lookback_reason = _normalize_lookback(lookback)
    if lookback_reason:
        reasons.append(lookback_reason)
    max_age_effective, max_age_reason = _normalize_max_age_minutes(
        max_age_minutes,
    )
    if max_age_reason:
        reasons.append(max_age_reason)
    norm_required, required_reason = _normalize_required_fields(required_fields)
    if required_reason:
        reasons.append(required_reason)
    symbol = getattr(pair, "symbol", None) if pair_reason is None else None
    is_spot_pair = bool(pair_reason is None and _is_spot_symbol(symbol))
    return (
        pair_id,
        pair_exchange_id,
        need,
        max_age_effective,
        norm_required,
        is_spot_pair,
        tuple(dict.fromkeys(reasons)),
    )


def _precheck_result(pair_id, is_spot_pair, evaluation_time, reasons, *,
                     raw_rows=0, lookback=None, required_fields=None,
                     max_age_minutes=None):
    eval_for_result = (
        evaluation_time if isinstance(evaluation_time, datetime) else None
    )
    return DerivativesAdmissionResult(
        pair_id=pair_id,
        is_spot_pair=is_spot_pair,
        evaluation_time=eval_for_result,
        trusted=False,
        partial=False,
        derived_state=DERIVED_INCOMPLETE,
        reasons=tuple(reasons),
        reason_counts={reason: 1 for reason in reasons},
        raw_rows=raw_rows,
        lookback=lookback,
        required_fields=required_fields,
        max_age_minutes=max_age_minutes,
    )


def _spot_not_applicable_result(pair_id, evaluation_time, *, raw_rows=0,
                                lookback=None, required_fields=None,
                                max_age_minutes=None):
    return DerivativesAdmissionResult(
        pair_id=pair_id,
        is_spot_pair=True,
        evaluation_time=(
            evaluation_time if isinstance(evaluation_time, datetime) else None
        ),
        trusted=False,
        partial=False,
        derived_state=DERIVED_NOT_APPLICABLE,
        reasons=(REASON_NOT_APPLICABLE,),
        reason_counts={REASON_NOT_APPLICABLE: 1},
        raw_rows=raw_rows,
        lookback=lookback,
        required_fields=required_fields,
        max_age_minutes=max_age_minutes,
    )


def _row_value(row, name, default=None):
    return getattr(row, name, default)


def admit_derivatives_records(
    pair,
    rows=(),
    *,
    evaluation_time=None,
    lookback=DEFAULT_ADMISSION_LOOKBACK,
    max_age_minutes=None,
    required_fields=None,
) -> DerivativesAdmissionResult:
    """Admit already-loaded DerivativesMetric-like snapshot rows read-only."""
    (
        pair_id,
        pair_exchange_id,
        need,
        max_age_effective,
        norm_required,
        is_spot_pair,
        precheck_reasons,
    ) = _admission_precheck(
        pair, lookback, evaluation_time, max_age_minutes, required_fields,
    )
    raw_input = list(rows or [])
    if precheck_reasons:
        return _precheck_result(
            pair_id, is_spot_pair, evaluation_time, precheck_reasons,
            raw_rows=len(raw_input), lookback=need,
            required_fields=norm_required, max_age_minutes=max_age_effective,
        )
    if is_spot_pair and norm_required is not None and any(
        field_name in ("funding", "oi") for field_name in norm_required
    ):
        return _spot_not_applicable_result(
            pair_id, evaluation_time,
            raw_rows=len(raw_input), lookback=need,
            required_fields=norm_required, max_age_minutes=max_age_effective,
        )

    rows = _scope_rows_for_admission(raw_input, need)
    if not rows:
        return DerivativesAdmissionResult(
            pair_id=pair_id,
            is_spot_pair=is_spot_pair,
            evaluation_time=(
                evaluation_time
                if isinstance(evaluation_time, datetime) else None
            ),
            trusted=False,
            partial=False,
            derived_state=DERIVED_INCOMPLETE,
            reasons=(REASON_EMPTY_SERIES,),
            reason_counts={REASON_EMPTY_SERIES: 1},
            raw_rows=0,
            lookback=need,
            required_fields=norm_required,
            max_age_minutes=max_age_effective,
        )

    reason_order: list[str] = []
    reason_counts: dict[str, int] = {}

    def add_reason(code: str | None) -> None:
        if not code:
            return
        if code not in reason_counts:
            reason_order.append(code)
            reason_counts[code] = 0
        reason_counts[code] += 1

    status_counts: dict[str, int] = {}
    legacy_rows = 0
    missing_observations = 0
    error_observations = 0
    invalid_rows = 0
    future_events = 0
    future_collections = 0
    duplicates = 0
    mixed_scope = False
    seen_identities = set()
    candidates: list[dict] = []

    for row in rows:
        if row is None:
            invalid_rows += 1
            add_reason(REASON_INVALID_VALUE)
            continue
        row_pair_id = _row_value(row, "pair_id")
        row_scope_ok = True
        if row_pair_id is not None and pair_id is not None and row_pair_id != pair_id:
            mixed_scope = True
            row_scope_ok = False
            add_reason(REASON_MIXED_SCOPE)

        timestamp = _row_value(row, "timestamp")
        event_ts = _row_value(row, "event_timestamp")
        collection_ts = _row_value(row, "collection_timestamp")
        funding_rate = _row_value(row, "funding_rate")
        predicted_funding_rate = _row_value(row, "predicted_funding_rate")
        open_interest = _row_value(row, "open_interest")
        open_interest_usd = _row_value(row, "open_interest_usd")
        mark_price = _row_value(row, "mark_price")
        spot_price = _row_value(row, "spot_price")
        next_funding_time = _row_value(row, "next_funding_time")
        status = _row_value(row, "status")
        funding_status = _row_value(row, "funding_status")
        oi_status = _row_value(row, "oi_status")
        mark_status = _row_value(row, "mark_status")
        spot_status = _row_value(row, "spot_status")
        source = _row_value(row, "source_exchange")
        version = _row_value(row, "schema_ingestion_version")

        if event_ts is not None:
            try:
                identity_key = (
                    row_pair_id if row_pair_id is not None else pair_id,
                    event_ts,
                )
                hash(identity_key)
            except TypeError:
                identity_key = None
            if identity_key is not None:
                if identity_key in seen_identities:
                    duplicates += 1
                else:
                    seen_identities.add(identity_key)

        is_legacy = all(
            value is None for value in (
                event_ts, collection_ts, source, status, version,
                funding_status, oi_status, mark_status, spot_status,
            )
        )
        if is_legacy:
            legacy_rows += 1
            add_reason(REASON_LEGACY_ROW)
            continue

        if status in DERIVATIVES_STATUSES:
            status_counts[status] = status_counts.get(status, 0) + 1
        if status == STATUS_MISSING:
            missing_observations += 1
        elif status == STATUS_ERROR:
            error_observations += 1

        record = DerivativesRecord(
            pair=str(pair_id),
            timestamp=timestamp,
            event_time=event_ts,
            collection_time=collection_ts,
            funding_rate=funding_rate,
            predicted_funding_rate=predicted_funding_rate,
            open_interest=open_interest,
            open_interest_usd=open_interest_usd,
            mark_price=mark_price,
            spot_price=spot_price,
            next_funding_time=next_funding_time,
            status=status,
            funding_status=funding_status,
            oi_status=oi_status,
            mark_status=mark_status,
            spot_status=spot_status,
            source_exchange=source,
            schema_ingestion_version=version,
            reason_code=_row_value(row, "reason_code"),
            detail=_row_value(row, "detail"),
            is_legacy=False,
        )
        validation = validate_derivatives_snapshot(
            record,
            evaluation_time=evaluation_time,
            max_age_minutes=_STRUCTURAL_MAX_AGE_MINUTES,
        )
        row_reasons = list(validation.reasons)

        source_mismatch = False
        if source is not None:
            if (
                not isinstance(source, str)
                or not source
                or source != source.strip()
                or len(source) > 32
                or source != pair_exchange_id
            ):
                source_mismatch = True
                if REASON_INVALID_SOURCE_EXCHANGE not in row_reasons:
                    row_reasons.append(REASON_INVALID_SOURCE_EXCHANGE)
        if version is not None and version != APPROVED_DERIVATIVES_SCHEMA_VERSION:
            if REASON_INVALID_SCHEMA_VERSION not in row_reasons:
                row_reasons.append(REASON_INVALID_SCHEMA_VERSION)

        spot_claim_invalid = bool(
            is_spot_pair
            and (
                funding_status == STATUS_OK
                or oi_status == STATUS_OK
            )
        )
        if spot_claim_invalid:
            if REASON_STATUS_FIELD_MISMATCH not in row_reasons:
                row_reasons.append(REASON_STATUS_FIELD_MISMATCH)
            if REASON_INVALID_FIELD_STATUS not in row_reasons:
                row_reasons.append(REASON_INVALID_FIELD_STATUS)

        row_reasons = list(dict.fromkeys(row_reasons))
        for code in row_reasons:
            add_reason(code)

        if validation.future_event:
            future_events += 1
        if validation.future_collection:
            future_collections += 1

        is_valid_trusted = bool(
            validation.trusted
            and not source_mismatch
            and not spot_claim_invalid
            and row_scope_ok
            and not row_reasons
        )
        status_reason = (
            REASON_STATUS_MISSING
            if status == STATUS_MISSING
            else REASON_STATUS_ERROR
            if status == STATUS_ERROR
            else None
        )
        clean_observation = bool(
            status_reason is not None
            and set(row_reasons) == {status_reason}
            and not source_mismatch
            and not spot_claim_invalid
            and row_scope_ok
        )
        if not is_valid_trusted and not clean_observation:
            invalid_rows += 1

        if is_valid_trusted:
            try:
                stored_funding = (
                    _normalize_decimal(funding_rate)
                    if validation.funding_trusted else None
                )
                stored_predicted = (
                    _normalize_decimal(predicted_funding_rate)
                    if validation.funding_trusted
                    and predicted_funding_rate is not None else None
                )
                stored_oi = (
                    _normalize_decimal(open_interest, nonnegative=True)
                    if validation.oi_trusted else None
                )
                stored_oi_usd = (
                    _normalize_decimal(open_interest_usd, nonnegative=True)
                    if validation.oi_trusted
                    and open_interest_usd is not None else None
                )
                stored_mark = (
                    _normalize_decimal(mark_price, nonnegative=True)
                    if validation.mark_trusted else None
                )
                stored_spot = (
                    _normalize_decimal(spot_price, nonnegative=True)
                    if validation.spot_trusted else None
                )
                stored_next_funding = (
                    next_funding_time if validation.funding_trusted else None
                )
            except Exception:
                invalid_rows += 1
                add_reason(REASON_INVALID_VALUE)
            else:
                candidates.append({
                    "row": row,
                    "metric_id": (
                        getattr(row, "pk", None)
                        if getattr(row, "pk", None) is not None
                        else getattr(row, "id", None)
                    ),
                    "event_timestamp": event_ts,
                    "collection_timestamp": collection_ts,
                    "status": status,
                    "funding_status": funding_status,
                    "oi_status": oi_status,
                    "mark_status": mark_status,
                    "spot_status": spot_status,
                    "funding_trusted": bool(validation.funding_trusted),
                    "oi_trusted": bool(validation.oi_trusted),
                    "mark_trusted": bool(validation.mark_trusted),
                    "spot_trusted": bool(validation.spot_trusted),
                    "funding_rate": stored_funding,
                    "predicted_funding_rate": stored_predicted,
                    "open_interest": stored_oi,
                    "open_interest_usd": stored_oi_usd,
                    "mark_price": stored_mark,
                    "spot_price": stored_spot,
                    "next_funding_time": stored_next_funding,
                    "source_exchange": source,
                    "schema_ingestion_version": version,
                    "reason_code": _row_value(row, "reason_code"),
                    "detail": _row_value(row, "detail"),
                })

    if duplicates:
        add_reason(REASON_DUPLICATES)
    if mixed_scope:
        # The mixed-scope reason was already recorded per row; ensure presence.
        if REASON_MIXED_SCOPE not in reason_counts:
            add_reason(REASON_MIXED_SCOPE)
    if future_events:
        if REASON_FUTURE_EVENT_TIMESTAMP not in reason_counts:
            add_reason(REASON_FUTURE_EVENT_TIMESTAMP)
    if future_collections:
        if REASON_FUTURE_COLLECTION_TIMESTAMP not in reason_counts:
            add_reason(REASON_FUTURE_COLLECTION_TIMESTAMP)

    candidates_sorted = sorted(
        candidates,
        key=lambda candidate: candidate["event_timestamp"],
    )
    trusted_by_event = {}
    for candidate in candidates_sorted:
        trusted_by_event.setdefault(candidate["event_timestamp"], candidate)
    unique_events = len(trusted_by_event)
    trusted_rows = len(candidates_sorted)
    partial_rows = sum(
        1 for candidate in candidates_sorted
        if candidate["status"] == STATUS_PARTIAL
    )
    partial = partial_rows > 0
    latest_candidate = candidates_sorted[-1] if candidates_sorted else None
    last_event_timestamp = (
        latest_candidate["event_timestamp"] if latest_candidate else None
    )

    snapshot_age_minutes = None
    stale = False
    if last_event_timestamp is not None and is_utc_aware(evaluation_time):
        snapshot_age_minutes = (
            evaluation_time - last_event_timestamp
        ).total_seconds() / 60.0
        if (
            max_age_effective is not None
            and snapshot_age_minutes > max_age_effective
        ):
            stale = True
            add_reason(REASON_STALE_SNAPSHOT)

    core_clean = bool(
        candidates_sorted
        and len(candidates_sorted) == len(rows)
        and legacy_rows == 0
        and missing_observations == 0
        and error_observations == 0
        and invalid_rows == 0
        and duplicates == 0
        and future_events == 0
        and future_collections == 0
        and not mixed_scope
        and not stale
        and not reason_order
    )
    required_fields_unsatisfied = False
    required_derived_state = None
    if (
        core_clean
        and norm_required is not None
        and latest_candidate is not None
    ):
        unsatisfied = []
        for field_name in norm_required:
            if not latest_candidate[f"{field_name}_trusted"]:
                unsatisfied.append(field_name)
        if unsatisfied:
            required_fields_unsatisfied = True
            add_reason(REASON_REQUIRED_FIELD_UNTRUSTED)
            statuses = [
                latest_candidate[f"{field_name}_status"]
                for field_name in unsatisfied
            ]
            if STATUS_NOT_APPLICABLE in statuses:
                required_derived_state = DERIVED_NOT_APPLICABLE
            elif STATUS_ERROR in statuses:
                required_derived_state = DERIVED_ERROR
            elif STATUS_MISSING in statuses:
                required_derived_state = DERIVED_MISSING
            else:
                required_derived_state = DERIVED_INCOMPLETE

    trusted = bool(core_clean and not required_fields_unsatisfied)
    if trusted:
        derived_state = DERIVED_PARTIAL if partial else DERIVED_TRUSTED
    elif required_fields_unsatisfied:
        derived_state = required_derived_state or DERIVED_INCOMPLETE
    elif error_observations > 0:
        derived_state = DERIVED_ERROR
    elif missing_observations > 0:
        derived_state = DERIVED_MISSING
    elif legacy_rows > 0 and not candidates_sorted:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif future_events or future_collections or mixed_scope or not is_utc_aware(evaluation_time):
        derived_state = DERIVED_INCOMPLETE
    elif stale:
        derived_state = DERIVED_STALE
    elif legacy_rows > 0:
        derived_state = DERIVED_LEGACY_UNTRUSTED
    elif not candidates_sorted:
        derived_state = DERIVED_INCOMPLETE
    elif duplicates or invalid_rows or reason_order:
        derived_state = DERIVED_INCOMPLETE
    else:
        derived_state = DERIVED_UNTRUSTED

    points = ()
    admitted_rows = ()
    latest_point = None
    if trusted and candidates_sorted:
        points = tuple(
            DerivativesSnapshotPoint(
                pair_id=pair_id,
                metric_id=candidate["metric_id"],
                event_timestamp=candidate["event_timestamp"],
                collection_timestamp=candidate["collection_timestamp"],
                status=candidate["status"],
                funding_status=candidate["funding_status"],
                oi_status=candidate["oi_status"],
                mark_status=candidate["mark_status"],
                spot_status=candidate["spot_status"],
                funding_trusted=candidate["funding_trusted"],
                oi_trusted=candidate["oi_trusted"],
                mark_trusted=candidate["mark_trusted"],
                spot_trusted=candidate["spot_trusted"],
                funding_rate=candidate["funding_rate"],
                predicted_funding_rate=candidate["predicted_funding_rate"],
                open_interest=candidate["open_interest"],
                open_interest_usd=candidate["open_interest_usd"],
                mark_price=candidate["mark_price"],
                spot_price=candidate["spot_price"],
                next_funding_time=candidate["next_funding_time"],
                source_exchange=candidate["source_exchange"],
                schema_ingestion_version=candidate["schema_ingestion_version"],
                reason_code=candidate["reason_code"],
                detail=candidate["detail"],
            )
            for candidate in candidates_sorted
        )
        admitted_rows = tuple(
            candidate["row"] for candidate in candidates_sorted
        )
        latest_point = points[-1]

    latest_fields = latest_point or latest_candidate
    if latest_point is not None:
        result_funding_trusted = latest_point.funding_trusted
        result_oi_trusted = latest_point.oi_trusted
        result_mark_trusted = latest_point.mark_trusted
        result_spot_trusted = latest_point.spot_trusted
        result_funding_status = latest_point.funding_status
        result_oi_status = latest_point.oi_status
        result_mark_status = latest_point.mark_status
        result_spot_status = latest_point.spot_status
    elif latest_fields is not None:
        result_funding_trusted = latest_fields["funding_trusted"]
        result_oi_trusted = latest_fields["oi_trusted"]
        result_mark_trusted = latest_fields["mark_trusted"]
        result_spot_trusted = latest_fields["spot_trusted"]
        result_funding_status = latest_fields["funding_status"]
        result_oi_status = latest_fields["oi_status"]
        result_mark_status = latest_fields["mark_status"]
        result_spot_status = latest_fields["spot_status"]
    else:
        result_funding_trusted = False
        result_oi_trusted = False
        result_mark_trusted = False
        result_spot_trusted = False
        result_funding_status = None
        result_oi_status = None
        result_mark_status = None
        result_spot_status = None

    return DerivativesAdmissionResult(
        pair_id=pair_id,
        is_spot_pair=is_spot_pair,
        evaluation_time=(
            evaluation_time if isinstance(evaluation_time, datetime) else None
        ),
        trusted=trusted,
        partial=partial,
        derived_state=derived_state,
        reasons=tuple(reason_order),
        reason_counts=dict(reason_counts),
        rows=admitted_rows,
        points=points,
        latest_point=latest_point,
        funding_trusted=result_funding_trusted,
        oi_trusted=result_oi_trusted,
        mark_trusted=result_mark_trusted,
        spot_trusted=result_spot_trusted,
        funding_status=result_funding_status,
        oi_status=result_oi_status,
        mark_status=result_mark_status,
        spot_status=result_spot_status,
        raw_rows=len(rows),
        trusted_rows=trusted_rows,
        partial_rows=partial_rows,
        unique_events=unique_events,
        duplicates=duplicates,
        legacy_rows=legacy_rows,
        missing_observations=missing_observations,
        error_observations=error_observations,
        invalid_rows=invalid_rows,
        future_events=future_events,
        future_collections=future_collections,
        status_counts=dict(status_counts),
        stale=stale,
        snapshot_age_minutes=snapshot_age_minutes,
        max_age_minutes=max_age_effective,
        last_event_timestamp=last_event_timestamp,
        lookback=need,
        required_fields=norm_required,
    )


def load_admitted_derivatives(
    pair,
    *,
    evaluation_time=None,
    lookback=DEFAULT_ADMISSION_LOOKBACK,
    max_age_minutes=None,
    required_fields=None,
) -> DerivativesAdmissionResult:
    """Central read-only trusted DerivativesMetric loader/admission API."""
    (
        pair_id,
        _pair_exchange_id,
        need,
        max_age_effective,
        norm_required,
        is_spot_pair,
        precheck_reasons,
    ) = _admission_precheck(
        pair, lookback, evaluation_time, max_age_minutes, required_fields,
    )
    if precheck_reasons:
        return _precheck_result(
            pair_id, is_spot_pair, evaluation_time, precheck_reasons,
            raw_rows=0, lookback=need,
            required_fields=norm_required, max_age_minutes=max_age_effective,
        )
    if is_spot_pair and norm_required is not None and any(
        field_name in ("funding", "oi") for field_name in norm_required
    ):
        return _spot_not_applicable_result(
            pair_id, evaluation_time,
            raw_rows=0, lookback=need,
            required_fields=norm_required, max_age_minutes=max_age_effective,
        )
    try:
        rows_desc = list(
            DerivativesMetric.objects.filter(pair=pair)
            .order_by("-timestamp", "-id")[:need]
        )
        rows = list(reversed(rows_desc))
    except Exception:
        return DerivativesAdmissionResult(
            pair_id=pair_id,
            is_spot_pair=is_spot_pair,
            evaluation_time=(
                evaluation_time
                if isinstance(evaluation_time, datetime) else None
            ),
            trusted=False,
            partial=False,
            derived_state=DERIVED_UNAVAILABLE,
            reasons=(REASON_READ_UNAVAILABLE,),
            reason_counts={REASON_READ_UNAVAILABLE: 1},
            lookback=need,
            required_fields=norm_required,
            max_age_minutes=max_age_effective,
        )
    return admit_derivatives_records(
        pair,
        rows,
        evaluation_time=evaluation_time,
        lookback=need,
        max_age_minutes=max_age_effective,
        required_fields=required_fields,
    )
