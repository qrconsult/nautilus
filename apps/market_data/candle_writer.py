"""Core Candle writer contract for MDF-CANDLE (P3-06A, bounded scope).

This module implements only the core writer contract:
- valid trusted Candle rows are validated with the P3-04 semantic validator and
  written with Option A legacy ``timestamp = event_timestamp`` mirror;
- missing/failed reads write only ``CandleObservation`` with explicit
  MISSING/ERROR status and approved reason codes, never a Candle row or zero;
- U-03 duplicate rejection checks effective canonical identity
  ``(pair, timeframe, event_timestamp)`` before insert (including legacy
  timestamp collisions) with DB constraints as backstop;
- Candle ``12h`` and unsupported timeframes are rejected without fallback;
- source/exchange and schema/ingestion version are validated fail-closed;
- legacy rows remain untouched/untrusted; no repair/backfill/upsert/delete.

No scheduler, collector, network, import activation, runtime or rollout code
is imported or invoked here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from django.db import IntegrityError, models, transaction
from django.db.models import Q

from apps.exchanges.models import ExchangeAccount, TradingPair

from .candle_contract import (
    AVAILABILITY_AVAILABLE,
    CandleRecord,
    REASON_CANDLE_12H_EXCLUDED,
    REASON_COLLECTION_TIME_NOT_UTC,
    REASON_EVENT_TIME_NOT_UTC,
    REASON_MISSING_COLLECTION_TIME,
    REASON_MISSING_EVENT_TIME,
    REASON_NAIVE_COLLECTION_TIME,
    REASON_NAIVE_EVENT_TIME,
    REASON_UNSUPPORTED_TIMEFRAME,
    TRUSTED_CANDLE_TIMEFRAMES,
    validate_candle_record,
)
from .models import Candle, CandleObservation

OUTCOME_ACCEPTED = "ACCEPTED"
OUTCOME_REJECTED = "REJECTED"
OUTCOME_OBSERVATION = "OBSERVATION"

REASON_DUPLICATE_CANDLE = "DUPLICATE_CANDLE"
REASON_CANDLE_NOT_CLOSED_A1 = "CANDLE_NOT_CLOSED_A1"
REASON_MISSING_EVALUATION_TIME = "MISSING_EVALUATION_TIME"
REASON_INVALID_SOURCE_EXCHANGE = "INVALID_SOURCE_EXCHANGE"
REASON_INVALID_SCHEMA_INGESTION_VERSION = "INVALID_SCHEMA_INGESTION_VERSION"
REASON_INVALID_PAIR = "INVALID_PAIR"
REASON_INVALID_REASON_CODE = "INVALID_REASON_CODE"
REASON_INVALID_DETAIL = "INVALID_DETAIL"
REASON_INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"
REASON_INTEGRITY_ERROR = "INTEGRITY_ERROR"

CANDLE_STATUS_OK = "OK"
OBSERVATION_MISSING = "MISSING"
OBSERVATION_ERROR = "ERROR"

REASON_CODE_STATUS_MAP = {
    "NO_DATA": OBSERVATION_MISSING,
    "SOURCE_UNAVAILABLE": OBSERVATION_ERROR,
    "READ_TIMEOUT": OBSERVATION_ERROR,
    "READ_PARSE_ERROR": OBSERVATION_ERROR,
    "READ_VALIDATION_ERROR": OBSERVATION_ERROR,
    "READ_ERROR": OBSERVATION_ERROR,
}

SCHEMA_INGESTION_VERSION_RE = re.compile(r"^candle-contract-v[1-9][0-9]*$")

# Approved A1 open-time bar deltas (exact mapping; 12h/unsupported excluded).
TIMEFRAME_DELTAS = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}


@dataclass(frozen=True)
class WriteOutcome:
    """Explicit writer outcome: ACCEPTED, REJECTED or OBSERVATION."""

    outcome: str
    reason: str | None = None
    reasons: tuple[str, ...] = ()
    candle_id: int | None = None
    observation_id: int | None = None
    observation_status: str | None = None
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


def _is_utc_aware(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None or value.utcoffset() is None:
        return False
    return value.utcoffset() == timedelta(0)


def _timestamp_reason(value: Any, *, role: str) -> str | None:
    if not isinstance(value, datetime):
        return (
            REASON_MISSING_EVENT_TIME
            if role == "event"
            else REASON_MISSING_COLLECTION_TIME
        )
    if value.tzinfo is None or value.utcoffset() is None:
        return (
            REASON_NAIVE_EVENT_TIME if role == "event" else REASON_NAIVE_COLLECTION_TIME
        )
    if value.utcoffset() != timedelta(0):
        return (
            REASON_EVENT_TIME_NOT_UTC if role == "event" else REASON_COLLECTION_TIME_NOT_UTC
        )
    return None


def _rejected(*reasons: str, detail: str | None = None) -> WriteOutcome:
    ordered = tuple(dict.fromkeys(r for r in reasons if r))
    return WriteOutcome(
        outcome=OUTCOME_REJECTED,
        reason=ordered[0] if ordered else None,
        reasons=ordered,
        detail=detail,
    )


def _exchange_catalog_metadata() -> tuple[int, int, set[str]]:
    """Read existing ExchangeAccount metadata/catalog without duplicating it."""
    exchange_field = ExchangeAccount._meta.get_field("exchange_id")
    source_field = Candle._meta.get_field("source_exchange")
    exchange_max = exchange_field.max_length or 64
    source_max = source_field.max_length or 32
    choices = set()
    if exchange_field.choices:
        choices = {
            choice[0] for choice in exchange_field.choices
            if isinstance(choice, (tuple, list)) and choice
        }
    return exchange_max, source_max, choices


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
    return exchange, None


def _valid_source_exchange(source_exchange: Any) -> bool:
    if not isinstance(source_exchange, str) or not source_exchange:
        return False
    if source_exchange != source_exchange.strip():
        return False
    exchange_max, source_max, choices = _exchange_catalog_metadata()
    if len(source_exchange) > min(exchange_max, source_max):
        return False
    if source_exchange in choices:
        return True
    try:
        return ExchangeAccount.objects.filter(exchange_id=source_exchange).exists()
    except Exception:
        return False


def _valid_schema_ingestion_version(version: Any) -> bool:
    if not isinstance(version, str):
        return False
    source_field = Candle._meta.get_field("schema_ingestion_version")
    max_length = source_field.max_length or 32
    if len(version) > max_length:
        return False
    return SCHEMA_INGESTION_VERSION_RE.fullmatch(version) is not None


def _find_duplicate_candle(pair, timeframe: str, event_timestamp: datetime) -> bool:
    """Check effective identity (pair, timeframe, event_timestamp), including legacy."""
    return Candle.objects.filter(pair=pair, timeframe=timeframe).filter(
        Q(event_timestamp=event_timestamp) | Q(timestamp=event_timestamp)
    ).exists()


def _is_unique_integrity_error(exc: IntegrityError) -> bool:
    text = str(exc).upper()
    return "UNIQUE" in text or "DUPLICATE" in text


def write_candle(
    *,
    pair: TradingPair,
    timeframe: str,
    event_timestamp: datetime,
    collection_timestamp: datetime,
    open: Any,
    high: Any,
    low: Any,
    close: Any,
    volume: Any,
    source_exchange: str,
    schema_ingestion_version: str,
    evaluation_time: datetime | None = None,
) -> WriteOutcome:
    """Validate and write one trusted Candle row, rejecting duplicates fail-closed.

    Requires an explicit timezone-aware UTC ``evaluation_time`` (collection_timestamp
    is never used as fallback A1 cutoff). Returns ACCEPTED with candle_id, or
    REJECTED with explicit reasons and no DB mutation. No upsert/update/delete/
    repair/backfill occurs.
    """
    if evaluation_time is None:
        return _rejected(REASON_MISSING_EVALUATION_TIME)
    if not _is_utc_aware(evaluation_time):
        return _rejected(REASON_INVALID_EVALUATION_TIME)

    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    event_reason = _timestamp_reason(event_timestamp, role="event")
    collection_reason = _timestamp_reason(collection_timestamp, role="collection")
    if event_reason or collection_reason:
        return _rejected(*[r for r in (event_reason, collection_reason) if r])

    effective_eval = evaluation_time

    # Reuse P3-04 validator semantics without modifying candle_contract.py.
    record = CandleRecord(
        pair=str(getattr(pair, "pk", pair)),
        timeframe=timeframe,
        event_time=event_timestamp,
        collection_time=collection_timestamp,
        open=open,
        high=high,
        low=low,
        close=close,
        volume=volume,
        status=CANDLE_STATUS_OK,
        source_exchange=source_exchange,
        schema_ingestion_version=schema_ingestion_version,
        availability=AVAILABILITY_AVAILABLE,
        is_legacy=False,
    )
    validation = validate_candle_record(record, evaluation_time=effective_eval)
    if not validation.trusted:
        return _rejected(*validation.reasons, detail=validation.derived_state)

    if not _valid_source_exchange(source_exchange):
        return _rejected(REASON_INVALID_SOURCE_EXCHANGE)
    if source_exchange != exchange.exchange_id:
        return _rejected(
            REASON_INVALID_SOURCE_EXCHANGE,
            detail="source_exchange does not match pair exchange",
        )
    if not _valid_schema_ingestion_version(schema_ingestion_version):
        return _rejected(REASON_INVALID_SCHEMA_INGESTION_VERSION)

    # A1 strictly-before closed-candle cutoff (open-time bar):
    # boundary(T,D)=T-D; eligible iff E < T-D, equivalently E+D < T.
    delta = TIMEFRAME_DELTAS.get(timeframe)
    if delta is None:
        return _rejected(REASON_UNSUPPORTED_TIMEFRAME)
    boundary = effective_eval - delta
    if not (event_timestamp < boundary):
        return _rejected(
            REASON_CANDLE_NOT_CLOSED_A1,
            detail=(
                f"event_timestamp={event_timestamp.isoformat()} is not strictly "
                f"before A1 boundary={boundary.isoformat()} (requires E+D<T)"
            ),
        )

    try:
        with transaction.atomic():
            if _find_duplicate_candle(pair, timeframe, event_timestamp):
                return _rejected(REASON_DUPLICATE_CANDLE)
            candle = Candle.objects.create(
                pair=pair,
                timeframe=timeframe,
                timestamp=event_timestamp,  # Option A compatibility mirror
                open=open,
                high=high,
                low=low,
                close=close,
                volume=volume,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                source_exchange=source_exchange,
                status=CANDLE_STATUS_OK,
                schema_ingestion_version=schema_ingestion_version,
            )
    except IntegrityError as exc:
        if _is_unique_integrity_error(exc):
            return _rejected(REASON_DUPLICATE_CANDLE, detail=str(exc))
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return WriteOutcome(
        outcome=OUTCOME_ACCEPTED,
        candle_id=candle.pk,
        observation_status=None,
    )


def record_candle_observation(
    *,
    pair: TradingPair,
    timeframe: str,
    reason_code: str,
    collection_timestamp: datetime,
    event_timestamp: datetime | None = None,
    source_exchange: str | None = None,
    schema_ingestion_version: str | None = None,
    detail: str | None = None,
) -> WriteOutcome:
    """Record a MISSING/ERROR CandleObservation without writing a Candle row.

    Reason codes map fail-closed to explicit status:
    NO_DATA -> MISSING; SOURCE_UNAVAILABLE/READ_TIMEOUT/READ_PARSE_ERROR/
    READ_VALIDATION_ERROR/READ_ERROR -> ERROR. No OHLCV values or implicit zero.
    """
    exchange, pair_reason = _validate_pair_identity(pair)
    if pair_reason:
        return _rejected(pair_reason)

    if timeframe == "12h" or timeframe not in TRUSTED_CANDLE_TIMEFRAMES:
        reason = REASON_CANDLE_12H_EXCLUDED if timeframe == "12h" else REASON_UNSUPPORTED_TIMEFRAME
        return _rejected(reason)

    if not isinstance(reason_code, str) or reason_code not in REASON_CODE_STATUS_MAP:
        return _rejected(REASON_INVALID_REASON_CODE)
    observation_status = REASON_CODE_STATUS_MAP[reason_code]

    collection_reason = _timestamp_reason(collection_timestamp, role="collection")
    if collection_reason:
        return _rejected(collection_reason)

    if event_timestamp is not None:
        event_reason = _timestamp_reason(event_timestamp, role="event")
        if event_reason:
            return _rejected(event_reason)

    if source_exchange is not None:
        if not _valid_source_exchange(source_exchange):
            return _rejected(REASON_INVALID_SOURCE_EXCHANGE)
        if source_exchange != exchange.exchange_id:
            return _rejected(
                REASON_INVALID_SOURCE_EXCHANGE,
                detail="source_exchange does not match pair exchange",
            )
    if schema_ingestion_version is not None and not _valid_schema_ingestion_version(
        schema_ingestion_version
    ):
        return _rejected(REASON_INVALID_SCHEMA_INGESTION_VERSION)
    if detail is not None and not isinstance(detail, str):
        return _rejected(REASON_INVALID_DETAIL)

    try:
        with transaction.atomic():
            observation = CandleObservation.objects.create(
                pair=pair,
                timeframe=timeframe,
                event_timestamp=event_timestamp,
                collection_timestamp=collection_timestamp,
                source_exchange=source_exchange,
                status=observation_status,
                schema_ingestion_version=schema_ingestion_version,
                reason_code=reason_code,
                detail=detail,
            )
    except IntegrityError as exc:
        return _rejected(REASON_INTEGRITY_ERROR, detail=str(exc))

    return WriteOutcome(
        outcome=OUTCOME_OBSERVATION,
        observation_id=observation.pk,
        observation_status=observation_status,
        reason=reason_code,
    )
