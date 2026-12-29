"""Core FundingHistory writer contract for MDF-FUNDING (F4-2, bounded scope).

This module implements only the settled-funding writer contract:
- valid trusted FundingHistory rows are validated with the F4-1 pure validator
  and written with the legacy ``timestamp = event_timestamp`` mirror;
- explicit MISSING/ERROR observations write only one FundingHistory row with
  NULL rate, explicit reason code and explicit timestamp slot;
- duplicate rejection checks canonical identity ``(pair, timestamp)`` and
  ``(pair, event_timestamp)`` before insert (including legacy collisions) with
  DB constraints as backstop;
- ``interval_hours`` must be an explicit integer 1..24 inclusive including 12;
  there is no default 8 promotion on the contract path;
- source exchange is validated against the saved pair exchange identity,
  schema/ingestion version is validated fail-closed, and no implicit zero or
  default timestamp is ever fabricated;
- legacy rows remain untouched/untrusted; no repair/backfill/upsert/delete.

No scheduler, collector, network, import activation, runtime or rollout code
is imported or invoked here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import math
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q

from apps.exchanges.models import ExchangeAccount, TradingPair

from .funding_contract import (
    APPROVED_FUNDING_SCHEMA_VERSION,
    REASON_COLLECTION_TIME_NOT_UTC,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_INVALID_EVALUATION_TIME,
    REASON_INVALID_SOURCE_EXCHANGE,
    REASON_INVALID_STATUS,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVALUATION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_MISSING_SOURCE_EXCHANGE,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_STATUS_ERROR,
    REASON_STATUS_MISSING,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_OK,
    FundingRecord,
    is_utc_aware,
    validate_funding_record,
)
from .models import FundingHistory

OUTCOME_ACCEPTED = "ACCEPTED"
OUTCOME_REJECTED = "REJECTED"
OUTCOME_OBSERVATION = "OBSERVATION"

REASON_DUPLICATE_FUNDING = "DUPLICATE_FUNDING"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_REASON_CODE = "INVALID_REASON_CODE"
REASON_INVALID_DETAIL = "INVALID_DETAIL"
REASON_INTEGRITY_ERROR = "INTEGRITY_ERROR"
REASON_INVALID_RATE = "INVALID_RATE"

SOURCE_EXCHANGE_MAX_LENGTH = 32
REASON_CODE_MAX_LENGTH = 64


@dataclass(frozen=True)
class FundingWriteOutcome:
    """Explicit writer outcome: ACCEPTED, REJECTED or OBSERVATION."""

    outcome: str
    reason: str | None = None
    reasons: tuple[str, ...] = ()
    funding_id: int | None = None
    status: str | None = None
    detail: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == OUTCOME_ACCEPTED

    @property
    def rejected(self) -> bool:
        return self.outcome == OUTCOME_REJECTED

    @property
    def observation(self) -> bool:
        return self.outcome == OUTCOME_OBSERVATION


def _timestamp_reason(value: Any, *, role: str) -> str | None:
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


def _rejected(*reasons: str, detail: str | None = None) -> FundingWriteOutcome:
    ordered = tuple(dict.fromkeys(r for r in reasons if r))
    return FundingWriteOutcome(
        outcome=OUTCOME_REJECTED,
        reason=ordered[0] if ordered else None,
        reasons=ordered,
        detail=detail,
    )


def _validate_pair_identity(pair: Any) -> tuple[ExchangeAccount | None, str | None]:
    """Validate saved pair with non-null saved exchange identity; no exceptions."""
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
    ):
        return None, REASON_INVALID_PAIR
    return exchange, None


def _valid_source_exchange(source_exchange: Any) -> bool:
    if not isinstance(source_exchange, str) or not source_exchange:
        return False
    if source_exchange != source_exchange.strip():
        return False
    return len(source_exchange) <= SOURCE_EXCHANGE_MAX_LENGTH


def _validate_source_for_exchange(
    source_exchange: Any,
    exchange: ExchangeAccount,
    *,
    required: bool,
) -> str | None:
    if source_exchange is None:
        return REASON_MISSING_SOURCE_EXCHANGE if required else None
    if not _valid_source_exchange(source_exchange):
        return REASON_INVALID_SOURCE_EXCHANGE
    if source_exchange != exchange.exchange_id:
        return REASON_INVALID_SOURCE_EXCHANGE
    return None


def _normalize_rate(rate: Any) -> Decimal:
    if isinstance(rate, bool) or not isinstance(rate, (Decimal, int, float)):
        raise ValueError("invalid rate type")
    if isinstance(rate, Decimal):
        value = rate
    elif isinstance(rate, float):
        if not math.isfinite(rate):
            raise ValueError("non-finite rate")
        value = Decimal(repr(rate))
    else:
        value = Decimal(rate)
    if not value.is_finite():
        raise ValueError("non-finite rate")
    return value


def _valid_reason_code(reason_code: Any) -> bool:
    if not isinstance(reason_code, str) or not reason_code:
        return False
    if reason_code != reason_code.strip():
        return False
    return len(reason_code) <= REASON_CODE_MAX_LENGTH


def _find_duplicate_funding(pair, timestamp: datetime) -> bool:
    """Check effective identity (pair, timestamp) / (pair, event_timestamp)."""
    return FundingHistory.objects.filter(pair=pair).filter(
        Q(timestamp=timestamp) | Q(event_timestamp=timestamp)
    ).exists()


def _is_unique_integrity_error(exc: IntegrityError) -> bool:
    text = str(exc).upper()
    return "UNIQUE" in text or "DUPLICATE" in text


def write_funding_rate(
    *,
    pair: TradingPair,
    event_timestamp: datetime,
    collection_timestamp: datetime,
    evaluation_time: datetime,
    rate: Any,
    interval_hours: int,
    source_exchange: str,
    schema_ingestion_version: str = APPROVED_FUNDING_SCHEMA_VERSION,
    detail: str | None = None,
) -> FundingWriteOutcome:
    """Validate and write one trusted settled FundingHistory row.

    Requires explicit timezone-aware UTC event/collection/evaluation timestamps.
    Returns ACCEPTED with funding_id, or REJECTED with explicit reasons and no
    DB mutation. No upsert/update/delete/repair/backfill occurs.
    """
    if evaluation_time is None:
        return _rejected(REASON_MISSING_EVALUATION_TIME)
    if not is_utc_aware(evaluation_time):
        return _rejected(REASON_INVALID_EVALUATION_TIME)

    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    if detail is not None and not isinstance(detail, str):
        return _rejected(REASON_INVALID_DETAIL)

    record = FundingRecord(
        pair=str(getattr(pair, "pk", pair)),
        timestamp=event_timestamp,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        rate=rate,
        interval_hours=interval_hours,
        status=STATUS_OK,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=None,
        detail=detail,
        is_legacy=False,
    )
    validation = validate_funding_record(record, evaluation_time=evaluation_time)
    if not validation.trusted:
        return _rejected(*validation.reasons, detail=validation.derived_state)

    source_reason = _validate_source_for_exchange(
        source_exchange, exchange, required=True,
    )
    if source_reason:
        return _rejected(source_reason, detail="source_exchange does not match pair exchange")

    try:
        stored_rate = _normalize_rate(rate)
    except Exception:
        return _rejected(REASON_INVALID_RATE)

    try:
        with transaction.atomic():
            if _find_duplicate_funding(pair, event_timestamp):
                return _rejected(REASON_DUPLICATE_FUNDING)
            funding = FundingHistory.objects.create(
                pair=pair,
                timestamp=event_timestamp,  # legacy compatibility mirror
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                rate=stored_rate,
                interval_hours=interval_hours,
                source=source_exchange,  # legacy metadata mirror
                source_exchange=source_exchange,
                status=STATUS_OK,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=None,
                detail=detail,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_FUNDING, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return FundingWriteOutcome(
        outcome=OUTCOME_ACCEPTED,
        funding_id=funding.pk,
        status=STATUS_OK,
        detail=detail,
    )


def record_funding_observation(
    *,
    pair: TradingPair,
    interval_hours: int,
    timestamp: datetime,
    collection_timestamp: datetime,
    evaluation_time: datetime,
    status: str,
    reason_code: str,
    event_timestamp: datetime | None = None,
    source_exchange: str | None = None,
    schema_ingestion_version: str | None = None,
    detail: str | None = None,
) -> FundingWriteOutcome:
    """Record one explicit MISSING/ERROR funding observation with NULL rate.

    Requires explicit UTC timestamp slot, collection and evaluation timestamps.
    No implicit zero, no default timestamp, no version promotion and no
    fabricated events are written. Duplicates fail closed without mutation.
    """
    if evaluation_time is None:
        return _rejected(REASON_MISSING_EVALUATION_TIME)
    if not is_utc_aware(evaluation_time):
        return _rejected(REASON_INVALID_EVALUATION_TIME)

    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    if status not in (STATUS_MISSING, STATUS_ERROR):
        return _rejected(REASON_INVALID_STATUS)

    if not _valid_reason_code(reason_code):
        return _rejected(REASON_INVALID_REASON_CODE)

    if detail is not None and not isinstance(detail, str):
        return _rejected(REASON_INVALID_DETAIL)

    slot_reason = _timestamp_reason(timestamp, role="event")
    if slot_reason:
        return _rejected(slot_reason)

    source_reason = _validate_source_for_exchange(
        source_exchange, exchange, required=False,
    )
    if source_reason:
        return _rejected(source_reason, detail="source_exchange does not match pair exchange")

    record = FundingRecord(
        pair=str(getattr(pair, "pk", pair)),
        timestamp=timestamp,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        rate=None,
        interval_hours=interval_hours,
        status=status,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        reason_code=reason_code,
        detail=detail,
        is_legacy=False,
    )
    validation = validate_funding_record(record, evaluation_time=evaluation_time)
    expected_status_reason = (
        REASON_STATUS_MISSING
        if status == STATUS_MISSING
        else REASON_STATUS_ERROR
    )
    if set(validation.reasons) != {expected_status_reason}:
        return _rejected(*validation.reasons, detail=validation.derived_state)

    try:
        with transaction.atomic():
            if _find_duplicate_funding(pair, timestamp):
                return _rejected(REASON_DUPLICATE_FUNDING)
            observation = FundingHistory.objects.create(
                pair=pair,
                timestamp=timestamp,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                rate=None,
                interval_hours=interval_hours,
                source=source_exchange or "",
                source_exchange=source_exchange,
                status=status,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=reason_code,
                detail=detail,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_FUNDING, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return FundingWriteOutcome(
        outcome=OUTCOME_OBSERVATION,
        reason=reason_code,
        reasons=(reason_code,),
        funding_id=observation.pk,
        status=status,
        detail=detail,
    )
