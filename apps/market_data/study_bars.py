"""Closed, aligned Bybit linear windows for the fixed account-1 study."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ccxt import ExchangeError

from apps.market_data.models import Candle
from apps.market_data.quality import timeframe_delta

SYMBOLS = ('BTC/USDT:USDT', 'ETH/USDT:USDT')
TIMEFRAMES = ('5m', '15m', '1h', '4h')
FIELDS = ('open', 'high', 'low', 'close', 'volume')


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
        source = _page(public, pair, tf, start, stop, step)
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
                delta.append(Candle(pair=pair, timeframe=tf, timestamp=ts, **dict(zip(FIELDS, values))))
        if delta:
            Candle.objects.bulk_create(delta, update_conflicts=True, update_fields=FIELDS,
                                       unique_fields=['pair', 'timeframe', 'timestamp'], batch_size=500)
        checked += len(source)
        start = stop
    return checked, missing, changed
