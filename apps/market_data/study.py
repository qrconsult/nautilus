"""Observation-only BTC/ETH study. Never feed the proposal or execution queues."""

import logging
from contextlib import closing
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from apps.execution.signal_review import build_signal_lists
from apps.market_data.models import Candle
from apps.market_data.quality import evaluation_cache, timeframe_delta
from apps.strategies.models import RadarSnapshot
from apps.strategies.resolver import evaluate_active_strategy_multitf
from apps.strategies.snapshots import RadarSnapshotService

logger = logging.getLogger(__name__)
SYMBOLS = ('BTC/USDT:USDT', 'ETH/USDT:USDT')


def _collect_closed(public, pair, tf, now):
    step = int(timeframe_delta(tf).total_seconds())
    end = int(now.timestamp()) // step * step
    latest = datetime.fromtimestamp(end - step, tz=dt_timezone.utc)
    if Candle.objects.filter(pair=pair, timeframe=tf, timestamp=latest).exists():
        return
    # Use the verified Bybit client directly: generic history can switch venues.
    rows = public.exchange.fetch_ohlcv(pair.symbol, timeframe=tf, limit=300)
    closed = {}
    for stamp, *values in rows:
        if stamp % (step * 1000) or stamp >= end * 1000:
            continue
        closed[stamp] = Candle(
            pair=pair, timeframe=tf, timestamp=datetime.fromtimestamp(stamp / 1000, tz=dt_timezone.utc),
            **dict(zip(('open', 'high', 'low', 'close', 'volume'),
                       (Decimal(str(v)) for v in values), strict=True)),
        )
    Candle.objects.bulk_create(list(closed.values()), ignore_conflicts=True)


def _observe(account, pair, settings):
    # Dedicated cache key keeps both signals on the same bar, without replacing
    # the normal AUTO/ALL winner, WATCHLIST links or interactive radar modes.
    scans = []
    with evaluation_cache():
        for mode in ('TRIPLE_SUPERTREND', 'TREND_BREAKOUT'):
            result = evaluate_active_strategy_multitf(
                pair, account, settings, timeframes=('1h', '4h'), strategy_mode=mode,
            )
            for tf, scan in result['evals_by_tf'].items():
                if (scan.get('action') in ('LONG', 'SHORT') and scan.get('signal_at')
                        and scan.get('strategy') == mode.lower() and scan.get('timeframe') == tf):
                    scans.append(scan)
    snap, _ = RadarSnapshot.objects.update_or_create(
        account=account, pair=pair, strategy_mode='BTC_ETH_STUDY',
        defaults={'scan_payload': RadarSnapshotService.build_scan_payload({'links': scans})},
    )
    build_signal_lists(account, [], [snap], timezone.now(), settings=settings)


def collect_study(account, pairs, settings, collector_class):
    if (account.pk != 1 or not account.is_active or account.exchange_id != 'bybit'
            or settings.execution_mode != 'SIGNALS'):
        return
    targets = [p for p in pairs if p.is_active and p.exchange_id == account.pk and p.symbol in SYMBOLS]
    if not targets:
        return
    public = collector_class('bybit')
    with closing(public.exchange):
        for pair in targets:
            try:
                market = public.get_market(pair.symbol)
                if not (market and market.get('swap') and market.get('linear') and market.get('settle') == 'USDT'):
                    continue
                for tf in ('5m', '15m'):
                    try:
                        _collect_closed(public, pair, tf, timezone.now())
                    except Exception as exc:
                        logger.warning('Study bars %s %s: %s', pair.symbol, tf, exc)
                _observe(account, pair, settings)
            except Exception as exc:
                logger.warning('Study unavailable for %s: %s', pair.symbol, exc)
