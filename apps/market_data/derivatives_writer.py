"""DerivativesMetric current-snapshot writer contract for MDF-DERIV-SNAPSHOT (F6-2).

This is a pure DB writer reusing the accepted F6-1 ``derivatives_contract``
semantics (``deriv-snapshot-contract-v1``). It writes only current snapshots:
every outcome exposes non-overridable flags ``current_snapshot_only=True``,
``settled_funding_claimed=False`` and ``continuous_oi_history_claimed=False``.

No network, ccxt, requests, urllib, scheduler, runtime, Candle, FundingHistory
or OpenInterestHistory imports or fallbacks are used. Legacy rows are never
edited, backfilled, repaired, deleted or promoted; duplicate identities are
rejected fail-closed via pre-check and IntegrityError guard.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import math
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q

from apps.exchanges.models import ExchangeAccount, TradingPair

from .derivatives_contract import (
    APPROVED_DERIVATIVES_SCHEMA_VERSION,
    FIELD_STATUSES,
    REASON_COLLECTION_TIME_NOT_UTC,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_FIELD_STATUS,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_VALUE,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_STATUS_ERROR,
    REASON_STATUS_FIELD_MISMATCH,
    REASON_STATUS_MISSING,
    REASON_UNEXPECTED_VALUE,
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

OUTCOME_ACCEPTED = "ACCEPTED"
OUTCOME_PARTIAL = "PARTIAL"
OUTCOME_OBSERVATION = "OBSERVATION"
OUTCOME_REJECTED = "REJECTED"

REASON_DUPLICATE_SNAPSHOT = "DUPLICATE_SNAPSHOT"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_REASON_CODE = "INVALID_REASON_CODE"
REASON_INVALID_DETAIL = "INVALID_DETAIL"
REASON_INVALID_NEXT_FUNDING_TIME = "INVALID_NEXT_FUNDING_TIME"
REASON_INTEGRITY_ERROR = "INTEGRITY_ERROR"

SOURCE_EXCHANGE_MAX_LENGTH = 32
REASON_CODE_MAX_LENGTH = 64
# Writer storage must not reject a structurally valid snapshot solely because
# evaluation happens later; short-lived freshness remains a consumer policy.
WRITER_MAX_AGE_MINUTES = 10 ** 9


@dataclass(frozen=True)
class DerivativesWriteOutcome:
    """Explicit current-snapshot writer outcome with non-overridable semantics."""

    outcome: str
    reason: str | None = None
    reasons: tuple[str, ...] = ()
    metric_id: int | None = None
    status: str | None = None
    funding_status: str | None = None
    oi_status: str | None = None
    mark_status: str | None = None
    spot_status: str | None = None
    detail: str | None = None
    current_snapshot_only: bool = field(default=True, init=False)
    settled_funding_claimed: bool = field(default=False, init=False)
    continuous_oi_history_claimed: bool = field(default=False, init=False)

    @property
    def accepted(self) -> bool:
        return self.outcome == OUTCOME_ACCEPTED

    @property
    def partial(self) -> bool:
        return self.outcome == OUTCOME_PARTIAL

    @property
    def rejected(self) -> bool:
        return self.outcome == OUTCOME_REJECTED

    @property
    def observation(self) -> bool:
        return self.outcome == OUTCOME_OBSERVATION


def _rejected(*reasons: str, detail: str | None = None) -> DerivativesWriteOutcome:
    ordered = tuple(dict.fromkeys(r for r in reasons if r))
    return DerivativesWriteOutcome(
        outcome=OUTCOME_REJECTED,
        reason=ordered[0] if ordered else None,
        reasons=ordered,
        detail=detail,
    )


def _validate_pair_identity(pair: Any) -> tuple[ExchangeAccount | None, str | None]:
    if not isinstance(pair, TradingPair):
        return None, REASON_INVALID_PAIR
    if getattr(pair, "pk", None) is None:
        return None, REASON_INVALID_PAIR
    pair_state = getattr(pair, "_state", None)
    if pair_state is not None and getattr(pair_state, "adding", False):
        return None, REASON_INVALID_PAIR
    if not getattr(pair, "exchange_id", None):
        return None, REASON_INVALID_PAIR
    try:
        exchange = pair.exchange
    except Exception:
        return None, REASON_INVALID_PAIR
    if exchange is None or getattr(exchange, "pk", None) is None:
        return None, REASON_INVALID_PAIR
    exchange_state = getattr(exchange, "_state", None)
    if exchange_state is not None and getattr(exchange_state, "adding", False):
        return None, REASON_INVALID_PAIR
    exchange_id = getattr(exchange, "exchange_id", None)
    if (
        not isinstance(exchange_id, str)
        or not exchange_id
        or exchange_id != exchange_id.strip()
        or len(exchange_id) > SOURCE_EXCHANGE_MAX_LENGTH
    ):
        return None, REASON_INVALID_PAIR
    return exchange, None


def _validate_source_exchange(
    source_exchange: Any,
    exchange: ExchangeAccount,
) -> str | None:
    if source_exchange is None:
        return REASON_MISSING_SOURCE_EXCHANGE
    if (
        not isinstance(source_exchange, str)
        or not source_exchange
        or source_exchange != source_exchange.strip()
        or len(source_exchange) > SOURCE_EXCHANGE_MAX_LENGTH
    ):
        return REASON_INVALID_SOURCE_EXCHANGE
    if source_exchange != exchange.exchange_id:
        return REASON_INVALID_SOURCE_EXCHANGE
    return None


def _valid_reason_code(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip():
        return False
    return len(value) <= REASON_CODE_MAX_LENGTH


def _coerce_decimal(value: Any, *, nonnegative: bool = False) -> Decimal:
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
    if nonnegative and result < 0:
        raise ValueError("negative numeric value")
    return result


def _derive_row_status(
    funding_status: str,
    oi_status: str,
    mark_status: str,
    spot_status: str,
) -> str | None:
    statuses = [funding_status, oi_status, mark_status, spot_status]
    if any(status not in FIELD_STATUSES for status in statuses):
        return None
    has_ok = any(status == STATUS_OK for status in statuses)
    has_error = any(status == STATUS_ERROR for status in statuses)
    has_missing = any(status == STATUS_MISSING for status in statuses)
    if has_ok:
        return STATUS_PARTIAL if (has_error or has_missing) else STATUS_OK
    if has_error:
        return STATUS_ERROR
    if has_missing:
        return STATUS_MISSING
    return None


def _find_duplicate_snapshot(
    pair: TradingPair,
    timestamp_slot: datetime | None,
    event_timestamp: datetime | None,
) -> bool:
    query = Q(timestamp=timestamp_slot)
    if event_timestamp is not None:
        query |= Q(event_timestamp=event_timestamp)
    return DerivativesMetric.objects.filter(pair=pair).filter(query).exists()


def _is_unique_integrity_error(exc: IntegrityError) -> bool:
    text = str(exc).upper()
    return "UNIQUE" in text or "DUPLICATE" in text


def write_derivatives_snapshot(
    *,
    pair: TradingPair,
    collection_timestamp: datetime | None = None,
    evaluation_time: datetime | None = None,
    funding_status: str | None = None,
    oi_status: str | None = None,
    mark_status: str | None = None,
    spot_status: str | None = None,
    event_timestamp: datetime | None = None,
    funding_rate: Any = None,
    predicted_funding_rate: Any = None,
    open_interest: Any = None,
    open_interest_usd: Any = None,
    mark_price: Any = None,
    spot_price: Any = None,
    next_funding_time: datetime | None = None,
    source_exchange: str | None = None,
    schema_ingestion_version: str | None = APPROVED_DERIVATIVES_SCHEMA_VERSION,
    reason_code: str | None = None,
    detail: str | None = None,
) -> DerivativesWriteOutcome:
    """Validate and write one current DerivativesMetric snapshot/observation.

    Requires explicit UTC collection/evaluation timestamps, explicit source
    exchange matching the saved pair exchange, approved schema version, and
    per-field statuses/values. Returns ACCEPTED, PARTIAL, OBSERVATION or
    REJECTED; duplicate identities fail closed without mutating existing rows.
    """
    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    reasons: list[str] = []

    if detail is not None and not isinstance(detail, str):
        reasons.append(REASON_INVALID_DETAIL)

    row_status = _derive_row_status(
        funding_status, oi_status, mark_status, spot_status,
    )
    if row_status is None:
        if not all(
            status in FIELD_STATUSES
            for status in (funding_status, oi_status, mark_status, spot_status)
        ):
            reasons.append(REASON_INVALID_FIELD_STATUS)
        else:
            reasons.append(REASON_STATUS_FIELD_MISMATCH)

    symbol = str(getattr(pair, "symbol", "") or "")
    is_spot_pair = ":" not in symbol
    if is_spot_pair:
        if funding_status != STATUS_NOT_APPLICABLE or oi_status != STATUS_NOT_APPLICABLE:
            reasons.append(REASON_STATUS_FIELD_MISMATCH)

    if row_status in (STATUS_MISSING, STATUS_ERROR, STATUS_PARTIAL):
        if not _valid_reason_code(reason_code):
            reasons.append(REASON_INVALID_REASON_CODE)
    elif reason_code is not None and not _valid_reason_code(reason_code):
        reasons.append(REASON_INVALID_REASON_CODE)

    if next_funding_time is not None:
        if not is_utc_aware(next_funding_time):
            reasons.append(REASON_INVALID_NEXT_FUNDING_TIME)
        if funding_status != STATUS_OK:
            reasons.append(REASON_UNEXPECTED_VALUE)

    source_reason = _validate_source_exchange(source_exchange, exchange)
    if source_reason:
        reasons.append(source_reason)

    if schema_ingestion_version is None:
        reasons.append(REASON_MISSING_SCHEMA_VERSION)
    elif schema_ingestion_version != APPROVED_DERIVATIVES_SCHEMA_VERSION:
        reasons.append(REASON_INVALID_SCHEMA_VERSION)

    if row_status is None:
        return _rejected(
            *reasons,
            detail=detail if isinstance(detail, str) else None,
        )

    timestamp_slot = (
        event_timestamp if event_timestamp is not None else collection_timestamp
    )
    record = DerivativesRecord(
        pair=str(getattr(pair, "pk", pair)),
        timestamp=timestamp_slot,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        funding_rate=funding_rate,
        predicted_funding_rate=predicted_funding_rate,
        open_interest=open_interest,
        open_interest_usd=open_interest_usd,
        mark_price=mark_price,
        spot_price=spot_price,
        next_funding_time=next_funding_time,
        status=row_status,
        funding_status=funding_status,
        oi_status=oi_status,
        mark_status=mark_status,
        spot_status=spot_status,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=reason_code,
        detail=detail,
        is_legacy=False,
    )
    validation = validate_derivatives_snapshot(
        record,
        evaluation_time=evaluation_time,
        max_age_minutes=WRITER_MAX_AGE_MINUTES,
    )
    reasons.extend(validation.reasons)
    reasons = list(dict.fromkeys(reasons))
    detail_text = detail if isinstance(detail, str) else None

    if row_status in (STATUS_OK, STATUS_PARTIAL):
        if not validation.trusted or validation.reasons or reasons:
            return _rejected(*reasons, detail=detail_text)
    else:
        expected_status_reason = (
            REASON_STATUS_MISSING
            if row_status == STATUS_MISSING
            else REASON_STATUS_ERROR
        )
        if (
            validation.derived_state != row_status
            or set(validation.reasons) != {expected_status_reason}
            or set(reasons) != {expected_status_reason}
        ):
            return _rejected(*reasons, detail=detail_text)

    try:
        if funding_status == STATUS_OK:
            stored_funding = _coerce_decimal(funding_rate)
            stored_predicted = (
                _coerce_decimal(predicted_funding_rate)
                if predicted_funding_rate is not None
                else None
            )
        else:
            stored_funding = None
            stored_predicted = None
        if oi_status == STATUS_OK:
            stored_oi = _coerce_decimal(open_interest, nonnegative=True)
            stored_oi_usd = (
                _coerce_decimal(open_interest_usd, nonnegative=True)
                if open_interest_usd is not None
                else None
            )
        else:
            stored_oi = None
            stored_oi_usd = None
        if mark_status == STATUS_OK:
            stored_mark = _coerce_decimal(mark_price, nonnegative=True)
        else:
            stored_mark = None
        if spot_status == STATUS_OK:
            stored_spot = _coerce_decimal(spot_price, nonnegative=True)
        else:
            stored_spot = None
    except (ValueError, ArithmeticError):
        return _rejected(REASON_INVALID_VALUE, detail=detail_text)

    try:
        with transaction.atomic():
            if _find_duplicate_snapshot(pair, timestamp_slot, event_timestamp):
                return _rejected(REASON_DUPLICATE_SNAPSHOT)
            row = DerivativesMetric.objects.create(
                pair=pair,
                timestamp=timestamp_slot,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                funding_rate=stored_funding,
                predicted_funding_rate=stored_predicted,
                open_interest=stored_oi,
                open_interest_usd=stored_oi_usd,
                mark_price=stored_mark,
                spot_price=stored_spot,
                next_funding_time=next_funding_time,
                source_exchange=source_exchange,
                status=row_status,
                funding_status=funding_status,
                oi_status=oi_status,
                mark_status=mark_status,
                spot_status=spot_status,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=reason_code,
                detail=detail,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_SNAPSHOT, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    if row_status == STATUS_OK:
        outcome_value = OUTCOME_ACCEPTED
        outcome_reason = None
        outcome_reasons: tuple[str, ...] = ()
    elif row_status == STATUS_PARTIAL:
        outcome_value = OUTCOME_PARTIAL
        outcome_reason = reason_code
        outcome_reasons = (reason_code,) if reason_code else ()
    else:
        outcome_value = OUTCOME_OBSERVATION
        outcome_reason = reason_code
        outcome_reasons = (reason_code,) if reason_code else ()

    return DerivativesWriteOutcome(
        outcome=outcome_value,
        reason=outcome_reason,
        reasons=outcome_reasons,
        metric_id=row.pk,
        status=row_status,
        funding_status=funding_status,
        oi_status=oi_status,
        mark_status=mark_status,
        spot_status=spot_status,
        detail=detail,
    )
