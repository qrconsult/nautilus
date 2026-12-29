"""Manual research OI-history writer contract for MDF-OI-HISTORY (F5-2).

This is a pure DB writer reusing the accepted F5-1 ``oi_contract`` semantics
(``oi-history-contract-v1``). It is manual-research only: every outcome exposes
``manual_research_only=True`` and ``continuous_oi_claimed=False``. No network,
ccxt, requests, urllib, scheduler, runtime, DerivativesMetric, Candle or
FundingHistory imports or fallbacks are used.

- ``write_oi_history`` writes one trusted ``status='OK'`` row with explicit
  UTC event/collection/evaluation timestamps and a strict non-negative value;
- ``record_oi_observation`` writes explicit MISSING/ERROR observations with
  NULL numeric values (never implicit zero);
- duplicate trusted/legacy identities are rejected fail-closed via pre-check
  plus IntegrityError guard; no upsert/update/delete/repair/backfill exists.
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

from .models import OpenInterestHistory
from .oi_contract import (
    APPROVED_OI_SCHEMA_VERSION,
    OIRecord,
    REASON_COLLECTION_TIME_NOT_UTC,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_FUTURE_COLLECTION_TIMESTAMP,
    REASON_FUTURE_EVENT_TIMESTAMP,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_SCHEMA_VERSION,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_VALUE,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_OPEN_INTEREST,
    REASON_MISSING_SCHEMA_VERSION,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_OK,
    validate_oi_record,
)

OUTCOME_ACCEPTED = "ACCEPTED"
OUTCOME_REJECTED = "REJECTED"
OUTCOME_OBSERVATION = "OBSERVATION"

REASON_DUPLICATE_OI = "DUPLICATE_OI"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_REASON_CODE = "INVALID_REASON_CODE"
REASON_INVALID_DETAIL = "INVALID_DETAIL"
REASON_INTEGRITY_ERROR = "INTEGRITY_ERROR"

OBSERVATION_REASON_STATUS_MAP = {
    "NO_DATA": STATUS_MISSING,
    "SOURCE_UNAVAILABLE": STATUS_ERROR,
    "READ_TIMEOUT": STATUS_ERROR,
    "READ_PARSE_ERROR": STATUS_ERROR,
    "READ_VALIDATION_ERROR": STATUS_ERROR,
    "READ_ERROR": STATUS_ERROR,
}
REASON_CODE_STATUS_MAP = OBSERVATION_REASON_STATUS_MAP

SOURCE_EXCHANGE_MAX_LENGTH = 32


@dataclass(frozen=True)
class OIWriteOutcome:
    """Explicit manual-research OI writer outcome."""

    outcome: str
    reason: str | None = None
    reasons: tuple[str, ...] = ()
    oi_id: int | None = None
    status: str | None = None
    detail: str | None = None
    manual_research_only: bool = field(default=True, init=False)
    continuous_oi_claimed: bool = field(default=False, init=False)

    @property
    def accepted(self) -> bool:
        return self.outcome == OUTCOME_ACCEPTED

    @property
    def rejected(self) -> bool:
        return self.outcome == OUTCOME_REJECTED

    @property
    def observation(self) -> bool:
        return self.outcome == OUTCOME_OBSERVATION


def _rejected(*reasons: str, detail: str | None = None) -> OIWriteOutcome:
    ordered = tuple(dict.fromkeys(r for r in reasons if r))
    return OIWriteOutcome(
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
    *,
    required: bool,
) -> str | None:
    if source_exchange is None:
        return REASON_MISSING_SOURCE_EXCHANGE if required else None
    if (
        not isinstance(source_exchange, str)
        or not source_exchange
        or source_exchange != source_exchange.strip()
        or len(source_exchange) > SOURCE_EXCHANGE_MAX_LENGTH
    ):
        return REASON_INVALID_SOURCE_EXCHANGE
    if source_exchange != exchange.exchange_id:
        return REASON_INVALID_SOURCE_EXCHANGE
    try:
        if not ExchangeAccount.objects.filter(
            exchange_id=source_exchange,
        ).exists():
            return REASON_INVALID_SOURCE_EXCHANGE
    except Exception:
        return REASON_INVALID_SOURCE_EXCHANGE
    return None


def _coerce_nonnegative_decimal(value: Any) -> Decimal:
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
    if not result.is_finite() or result < 0:
        raise ValueError("non-finite or negative numeric value")
    return result


def _normalize_optional_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return _coerce_nonnegative_decimal(value)


def _find_duplicate_oi(pair, timestamp: datetime) -> bool:
    """Check duplicate identity on legacy timestamp and event_timestamp."""
    return OpenInterestHistory.objects.filter(pair=pair).filter(
        Q(timestamp=timestamp) | Q(event_timestamp=timestamp)
    ).exists()


def _is_unique_integrity_error(exc: IntegrityError) -> bool:
    text = str(exc).upper()
    return "UNIQUE" in text or "DUPLICATE" in text


def write_oi_history(
    *,
    pair: TradingPair,
    event_timestamp: datetime,
    collection_timestamp: datetime,
    evaluation_time: datetime,
    open_interest: Any,
    open_interest_usd: Any = None,
    mark_price: Any = None,
    source_exchange: str,
    schema_ingestion_version: str = APPROVED_OI_SCHEMA_VERSION,
    detail: str | None = None,
) -> OIWriteOutcome:
    """Validate and write one trusted OK manual OI-history row."""
    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    if detail is not None and not isinstance(detail, str):
        return _rejected(REASON_INVALID_DETAIL)

    record = OIRecord(
        pair=str(getattr(pair, "pk", pair)),
        timestamp=event_timestamp,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        open_interest=open_interest,
        open_interest_usd=open_interest_usd,
        mark_price=mark_price,
        status=STATUS_OK,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=None,
        detail=detail,
        is_legacy=False,
    )
    validation = validate_oi_record(record, evaluation_time=evaluation_time)
    reasons = list(validation.reasons)
    source_reason = _validate_source_exchange(
        source_exchange, exchange, required=True,
    )
    if source_reason and source_reason not in reasons:
        reasons.append(source_reason)
    if not validation.trusted or reasons:
        return _rejected(*reasons, detail=validation.derived_state)

    try:
        stored_oi = _coerce_nonnegative_decimal(open_interest)
        stored_usd = _normalize_optional_decimal(open_interest_usd)
        stored_mark = _normalize_optional_decimal(mark_price)
    except (ValueError, ArithmeticError):
        return _rejected(REASON_INVALID_VALUE)

    try:
        with transaction.atomic():
            if _find_duplicate_oi(pair, event_timestamp):
                return _rejected(REASON_DUPLICATE_OI)
            row = OpenInterestHistory.objects.create(
                pair=pair,
                timestamp=event_timestamp,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                open_interest=stored_oi,
                open_interest_usd=stored_usd,
                mark_price=stored_mark,
                source=source_exchange,
                source_exchange=source_exchange,
                status=STATUS_OK,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=None,
                detail=detail,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_OI, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return OIWriteOutcome(
        outcome=OUTCOME_ACCEPTED,
        oi_id=row.pk,
        status=STATUS_OK,
        detail=detail,
    )


def record_oi_observation(
    *,
    pair: TradingPair,
    reason_code: str,
    collection_timestamp: datetime,
    evaluation_time: datetime,
    event_timestamp: datetime | None = None,
    source_exchange: str | None = None,
    schema_ingestion_version: str | None = None,
    detail: str | None = None,
) -> OIWriteOutcome:
    """Record one explicit MISSING/ERROR OI observation with NULL values."""
    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    if not isinstance(reason_code, str) or reason_code not in OBSERVATION_REASON_STATUS_MAP:
        return _rejected(REASON_INVALID_REASON_CODE)
    if detail is not None and not isinstance(detail, str):
        return _rejected(REASON_INVALID_DETAIL)

    if source_exchange is not None:
        source_reason = _validate_source_exchange(
            source_exchange, exchange, required=False,
        )
        if source_reason:
            return _rejected(
                source_reason, detail="source_exchange does not match pair exchange",
            )
    if schema_ingestion_version is not None:
        if (
            not isinstance(schema_ingestion_version, str)
            or schema_ingestion_version != APPROVED_OI_SCHEMA_VERSION
        ):
            return _rejected(REASON_INVALID_SCHEMA_VERSION)

    status = OBSERVATION_REASON_STATUS_MAP[reason_code]
    timestamp_slot = (
        event_timestamp if event_timestamp is not None else collection_timestamp
    )
    record = OIRecord(
        pair=str(getattr(pair, "pk", pair)),
        timestamp=timestamp_slot,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        open_interest=None,
        open_interest_usd=None,
        mark_price=None,
        status=status,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=reason_code,
        detail=detail,
        is_legacy=False,
    )
    validation = validate_oi_record(record, evaluation_time=evaluation_time)
    expected_status_reason = (
        REASON_STATUS_MISSING if status == STATUS_MISSING else REASON_STATUS_ERROR
    )
    if set(validation.reasons) != {expected_status_reason}:
        return _rejected(*validation.reasons, detail=validation.derived_state)

    try:
        with transaction.atomic():
            if _find_duplicate_oi(pair, timestamp_slot):
                return _rejected(REASON_DUPLICATE_OI)
            row = OpenInterestHistory.objects.create(
                pair=pair,
                timestamp=timestamp_slot,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                open_interest=None,
                open_interest_usd=None,
                mark_price=None,
                source=source_exchange or "",
                source_exchange=source_exchange,
                status=status,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=reason_code,
                detail=detail,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_OI, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return OIWriteOutcome(
        outcome=OUTCOME_OBSERVATION,
        reason=reason_code,
        reasons=(reason_code,),
        oi_id=row.pk,
        status=status,
        detail=detail,
    )
