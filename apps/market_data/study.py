"""Observation-only BTC/ETH study. Never feed the proposal or execution queues."""

import logging
from contextlib import closing

from django.utils import timezone

from apps.execution.signal_review import build_signal_lists
from apps.market_data.quality import evaluation_cache, timeframe_delta
from apps.market_data.study_bars import SYMBOLS, TIMEFRAMES, closed_end, reconcile, require_linear
from apps.strategies.models import RadarSnapshot
from apps.strategies.resolver import evaluate_active_strategy_multitf
from apps.strategies.snapshots import RadarSnapshotService

logger = logging.getLogger(__name__)
RADAR_MODE = 'BTC_ETH_STUDY'


def _observe(account, pair, settings, verified):
    # Dedicated cache key keeps both signals on the same bar, without replacing
    # the normal AUTO/ALL winner, WATCHLIST links or interactive radar modes.
    scans = []
    with evaluation_cache():
        for mode in ('TRIPLE_SUPERTREND', 'TREND_BREAKOUT'):
            result = evaluate_active_strategy_multitf(
                pair, account, settings, timeframes=tuple(verified), strategy_mode=mode,
            )
            for tf, scan in result['evals_by_tf'].items():
                if (scan.get('action') in ('LONG', 'SHORT') and tf in verified
                        and scan.get('signal_at') == (verified[tf] - timeframe_delta(tf)).isoformat()
                        and closed_end(tf, timezone.now()) == verified[tf]
                        and scan.get('strategy') == mode.lower() and scan.get('timeframe') == tf):
                    scans.append(scan)
    snap, _ = RadarSnapshot.objects.update_or_create(
        account=account, pair=pair, strategy_mode=RADAR_MODE,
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
                require_linear(public, pair)
                now = timezone.now()
                verified = {}
                for tf in TIMEFRAMES:
                    try:
                        reconcile(public, pair, tf, now, apply=True)
                        if tf in ('1h', '4h'):
                            verified[tf] = closed_end(tf, now)
                    except Exception as exc:
                        logger.warning('Study bars %s %s: %s', pair.symbol, tf, exc)
                if verified:
                    _observe(account, pair, settings, verified)
                    continue
            except Exception as exc:
                logger.warning('Study unavailable for %s: %s', pair.symbol, exc)
            # Retire the study payload immediately without refreshing its age or
            # changing the identity referenced by earlier manual observations.
            RadarSnapshot.objects.filter(account=account, pair=pair, strategy_mode=RADAR_MODE).update(
                scan_payload={'links': []},
            )
