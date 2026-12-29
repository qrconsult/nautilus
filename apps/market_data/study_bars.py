"""Closed, aligned Bybit linear windows for the fixed account-1 study."""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ccxt import ExchangeError
from django.conf import settings
from django.utils import timezone as django_timezone

from apps.market_data import candle_writer
from apps.market_data.models import Candle
from apps.market_data.quality import timeframe_delta

logger = logging.getLogger(__name__)
SCHEMA_INGESTION_VERSION = "candle-contract-v1"

SYMBOLS = ('BTC/USDT:USDT', 'ETH/USDT:USDT')
TIMEFRAMES = ('5m', '15m', '1h', '4h')
FIELDS = ('open', 'high', 'low', 'close', 'volume')


def _candle_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_CANDLE_WRITER_INTEGRATION_ENABLED", False))


def _pair_exchange_id(pair):
    try:
        exchange = pair.exchange
        if exchange is None or getattr(exchange, "pk", None) is None:
            return None
        return getattr(exchange, "exchange_id", None)
    except Exception:
        return None


def _study_read_error_code(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "READ_TIMEOUT"
    if isinstance(exc, ValueError):
        return "READ_VALIDATION_ERROR"
    if isinstance(exc, (TypeError, KeyError, ArithmeticError)):
        return "READ_PARSE_ERROR"
    if isinstance(exc, ExchangeError):
        return "SOURCE_UNAVAILABLE"
    return "READ_ERROR"


def _record_study_observation(pair, tf, reason_code, collection_timestamp, detail=None):
    try:
        return candle_writer.record_candle_observation(
            pair=pair,
            timeframe=tf,
            reason_code=reason_code,
            collection_timestamp=collection_timestamp,
            event_timestamp=None,
            source_exchange=_pair_exchange_id(pair),
            schema_ingestion_version=SCHEMA_INGESTION_VERSION,
            detail=detail,
        )
    except Exception as exc:
        logger.warning("Study candle observation failed for %s %s: %s", getattr(pair, "symbol", pair), tf, exc)
        return None


def _reconcile_write_contract(pair, tf, ts, values, *, evaluation_time, collection_timestamp):
    """Enabled-branch writer adapter; contains no direct Candle ORM writes."""
    return candle_writer.write_candle(
        pair=pair,
        timeframe=tf,
        event_timestamp=ts,
        collection_timestamp=collection_timestamp,
        open=values[0],
        high=values[1],
        low=values[2],
        close=values[3],
        volume=values[4],
        source_exchange=_pair_exchange_id(pair),
        schema_ingestion_version=SCHEMA_INGESTION_VERSION,
        evaluation_time=evaluation_time,
    )


def require_linear(public, pair):
    if pair.exchange_id != 1 or pair.symbol not in SYMBOLS or not pair.is_active:
        raise ValueError('Outside study scope')
    market = public.get_market(pair.symbol)
    if not (market and market.get('swap') and market.get('linear') and market.get('settle') == 'USDT'):
        raise ValueError('No active Bybit USDT linear swap')


def closed_end(tf, now):
    step = int(timeframe_delta(tf).total_seconds())
    return datetime.fromtimestamp(int(now.timestamp()) // step * step, tz=timezone.utc)


def _page(public, pair, tf, start, stop, step):
    count = (stop - start) // step
    try:
        rows = public.exchange.fetch_ohlcv(
            pair.symbol, timeframe=tf, since=int(start.timestamp()) * 1000, limit=count,
            params={'category': 'linear', 'end': int(stop.timestamp()) * 1000 - 1},
        )
    except ExchangeError as exc:
        # Bybit sometimes rejects a specific kline range but serves its halves.
        if count <= 1 or '10016' not in str(exc) or 'Get kline failed' not in str(exc):
            raise
        mid = start + (count // 2) * step
        return {**_page(public, pair, tf, start, mid, step), **_page(public, pair, tf, mid, stop, step)}
    verified = {}
    for stamp, *values in rows:
        ts = datetime.fromtimestamp(stamp / 1000, tz=timezone.utc)
        if not start <= ts < stop:
            continue
        if (ts - start) % step or ts in verified:
            raise ValueError(f'Duplicate or misaligned Bybit bar at {ts}')
        data = tuple(Decimal(str(v)) for v in values)
        o, h, low, c, volume = data
        if (not all(v.is_finite() for v in data) or volume < 0 or low <= 0
                or not low <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f'Invalid Bybit OHLCV at {ts}')
        verified[ts] = data
    if len(verified) != count:
        raise ValueError(f'Incomplete Bybit page from {start}: {len(verified)}/{count}')
    return verified


def reconcile(public, pair, tf, now, *, history=False, apply=False):
    """Verify a rolling window, or page through history in bounded, retryable batches."""
    contract = _candle_writer_integration_enabled()
    step = timeframe_delta(tf)
    end = closed_end(tf, now)
    series = Candle.objects.filter(pair=pair, timeframe=tf)
    start = end - (timedelta(days=90) if history else 300 * step)
    if history and tf in ('1h', '4h'):
        oldest = series.order_by('timestamp').values_list('timestamp', flat=True).first()
        if oldest:
            start = min(start, closed_end(tf, oldest))
    checked = missing = changed = 0
    while start < end:
        stop = min(start + 1000 * step, end)
        collection_timestamp = django_timezone.now() if (contract and apply) else None
        try:
            source = _page(public, pair, tf, start, stop, step)
        except Exception as exc:
            if contract and apply:
                _record_study_observation(
                    pair, tf, _study_read_error_code(exc), collection_timestamp, detail=str(exc),
                )
            raise
        local = {ts: tuple(values) for ts, *values in series.filter(
            timestamp__gte=start, timestamp__lt=stop,
        ).values_list('timestamp', *FIELDS)}
        if local.keys() - source.keys():
            raise ValueError(f'Misaligned local bars from {start}; manual review required')
        delta = []
        for ts, values in source.items():
            if local.get(ts) == values:
                continue
            if ts in local:
                changed += 1
            else:
                missing += 1
            if apply:
                if contract:
                    try:
                        _reconcile_write_contract(
                            pair, tf, ts, values,
                            evaluation_time=now,
                            collection_timestamp=collection_timestamp,
                        )
                    except Exception as exc:
                        logger.warning("Study contract candle write failed for %s %s %s: %s", getattr(pair, "symbol", pair), tf, ts, exc)
                else:
                    delta.append(Candle(pair=pair, timeframe=tf, timestamp=ts, **dict(zip(FIELDS, values))))
        if apply and not contract and delta:
            Candle.objects.bulk_create(delta, update_conflicts=True, update_fields=FIELDS,
                                       unique_fields=['pair', 'timeframe', 'timestamp'], batch_size=500)
        checked += len(source)
        start = stop
    return checked, missing, changed
