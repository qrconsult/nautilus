"""Предвычисление реакции рынка на события (Zero-Lookahead Candle Lookup)."""

from __future__ import annotations

import bisect
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Count, Q
from django.utils import timezone

from apps.decision.models import EventImpact, TimelineEvent
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

BIT_4H = 1
BIT_24H = 2
BIT_72H = 4
BIT_7D = 8
ALL_HORIZONS_MASK = BIT_4H | BIT_24H | BIT_72H | BIT_7D


@dataclass(frozen=True)
class _CandleBar:
    ts: datetime
    high: float
    low: float
    close: float


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def _resolve_pair_for_asset(asset: str) -> TradingPair | None:
    asset_up = str(asset or '').strip().upper()
    if not asset_up:
        return None
    qs = (
        TradingPair.objects.filter(base_asset__iexact=asset_up)
        .annotate(
            h1_cnt=Count('candles', filter=Q(candles__timeframe='1h')),
            d1_cnt=Count('candles', filter=Q(candles__timeframe='1d')),
        )
        .order_by('-h1_cnt', '-d1_cnt', 'id')
    )
    return qs.first()


def _load_candles_for_pair(pair: TradingPair, timeframe: str, cutoff: datetime) -> tuple[list[datetime], list[_CandleBar]]:
    rows = (
        Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__lte=cutoff)
        .order_by('timestamp')
        .values_list('timestamp', 'high', 'low', 'close')
    )
    times: list[datetime] = []
    bars: list[_CandleBar] = []
    for ts, h, l, c in rows:
        try:
            hf, lf, cf = float(h), float(l), float(c)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(hf) and math.isfinite(lf) and math.isfinite(cf)) or cf <= 0:
            continue
        dt_utc = _to_utc(ts)
        times.append(dt_utc)
        bars.append(_CandleBar(ts=dt_utc, high=hf, low=lf, close=cf))
    return times, bars


class EventImpactService:
    """Рассчитывает фактическое движение цены (+4h/+24h/+72h/+7d, MFE/MAE) строго после published_at."""

    @classmethod
    def backfill_pending(cls, limit: int = 400, now: datetime | None = None) -> dict:
        now_utc = _to_utc(now or timezone.now())
        cutoff_1h = closed_candle_cutoff('1h', now=now_utc)
        cutoff_1d = closed_candle_cutoff('1d', now=now_utc)

        candidates = list(
            TimelineEvent.objects.filter(
                Q(impacts__isnull=True) | Q(impacts__settled_mask__lt=ALL_HORIZONS_MASK)
            )
            .distinct()
            .order_by('-published_at')[:limit]
        )
        if not candidates:
            return {'evaluated': 0, 'impacts_saved': 0}

        pair_cache: dict[str, TradingPair | None] = {}
        candles_cache: dict[tuple[int, str], tuple[list[datetime], list[_CandleBar]]] = {}
        regime_day_cache: dict[str, str] = {}

        def _get_candles(asset: str, tf: str) -> tuple[list[datetime], list[_CandleBar]]:
            if asset not in pair_cache:
                pair_cache[asset] = _resolve_pair_for_asset(asset)
            pair = pair_cache[asset]
            if pair is None:
                return [], []
            key = (pair.id, tf)
            if key not in candles_cache:
                cutoff = cutoff_1h if tf == '1h' else cutoff_1d
                candles_cache[key] = _load_candles_for_pair(pair, tf, cutoff)
            return candles_cache[key]

        def _get_regime(pub_dt: datetime) -> str:
            day_key = pub_dt.date().isoformat()
            if day_key not in regime_day_cache:
                try:
                    from apps.decision.fundamentals import FundamentalRegimeService
                    snap = FundamentalRegimeService.get_snapshot(as_of=pub_dt)
                    regime_day_cache[day_key] = str(snap.get('macro_regime') or '')
                except Exception:
                    regime_day_cache[day_key] = ''
            return regime_day_cache[day_key]

        evaluated = 0
        impacts_saved = 0

        for ev in candidates:
            pub_utc = _to_utc(ev.published_at)
            raw_assets = [str(a).upper() for a in (ev.assets_json or []) if a]
            target_pairs: list[tuple[str, bool]] = []
            for a in raw_assets:
                if a == 'GLOBAL':
                    if ('BTC', True) not in target_pairs and ('BTC', False) not in target_pairs:
                        target_pairs.append(('BTC', True))
                else:
                    if (a, False) not in target_pairs:
                        target_pairs.append((a, False))
            if not target_pairs:
                target_pairs = [('BTC', True)]

            evaluated += 1
            for asset, is_proxy in target_pairs:
                times_1h, bars_1h = _get_candles(asset, '1h')
                times_1d, bars_1d = _get_candles(asset, '1d')

                is_approx = (ev.date_precision == 'approx')
                use_tf = '1d' if is_approx else '1h'
                times, bars = (times_1d, bars_1d) if use_tf == '1d' else (times_1h, bars_1h)
                bar_delta = timedelta(days=1) if use_tf == '1d' else timedelta(hours=1)

                # Zero-lookahead entry candle: last closed bar <= pub_utc - bar_delta
                entry_cutoff = pub_utc - bar_delta
                idx = bisect.bisect_right(times, entry_cutoff) - 1
                if idx < 0 and use_tf == '1h' and times_1d:
                    # Fallback to 1d for deep multi-year historical events
                    use_tf = '1d'
                    times, bars = times_1d, bars_1d
                    bar_delta = timedelta(days=1)
                    entry_cutoff = pub_utc - bar_delta
                    idx = bisect.bisect_right(times, entry_cutoff) - 1

                if idx < 0:
                    continue

                entry_px = bars[idx].close
                if entry_px <= 0:
                    continue

                impact, _ = EventImpact.objects.get_or_create(
                    event=ev,
                    asset=asset,
                    defaults={
                        'is_global_proxy': is_proxy,
                        'candle_timeframe': use_tf,
                        'entry_price': round(entry_px, 6),
                        'regime_at_event': _get_regime(pub_utc),
                    },
                )
                impact.is_global_proxy = is_proxy
                impact.candle_timeframe = use_tf
                impact.entry_price = round(entry_px, 6)
                if not impact.regime_at_event:
                    impact.regime_at_event = _get_regime(pub_utc)

                mask = int(impact.settled_mask or 0)

                def _eval_horizon(hours: int, bit: int, attr_name: str) -> None:
                    nonlocal mask
                    target_end = pub_utc + timedelta(hours=hours)
                    if target_end > now_utc:
                        return
                    if use_tf == '1d' and hours < 24:
                        # 1d свечи не позволяют честно замерить +4h; закрываем бит без искажения
                        mask |= bit
                        return
                    # Последняя закрытая свеча с timestamp <= target_end - bar_delta (или <= target_end для дневных)
                    search_ts = target_end - bar_delta if use_tf == '1h' else target_end
                    e_idx = bisect.bisect_right(times, search_ts) - 1
                    if e_idx > idx and times[e_idx] > pub_utc:
                        ret_pct = ((bars[e_idx].close - entry_px) / entry_px) * 100.0
                        if math.isfinite(ret_pct):
                            setattr(impact, attr_name, round(ret_pct, 2))
                            mask |= bit

                if not is_approx:
                    _eval_horizon(4, BIT_4H, 'ret_4h_pct')
                    _eval_horizon(24, BIT_24H, 'ret_24h_pct')
                    _eval_horizon(72, BIT_72H, 'ret_72h_pct')
                else:
                    mask |= (BIT_4H | BIT_24H | BIT_72H)

                _eval_horizon(168, BIT_7D, 'ret_7d_pct')

                # MFE / MAE strictly in (pub_utc, pub_utc + 72h]
                if not is_approx and (pub_utc + timedelta(hours=72)) <= now_utc:
                    win_end = pub_utc + timedelta(hours=72)
                    lo_idx = bisect.bisect_right(times, pub_utc)
                    hi_idx = bisect.bisect_right(times, win_end)
                    if hi_idx > lo_idx:
                        max_h = max(b.high for b in bars[lo_idx:hi_idx])
                        min_l = min(b.low for b in bars[lo_idx:hi_idx])
                        impact.mfe_72h_pct = round(((max_h - entry_px) / entry_px) * 100.0, 2)
                        impact.mae_72h_pct = round(((min_l - entry_px) / entry_px) * 100.0, 2)

                impact.settled_mask = mask
                impact.save()
                impacts_saved += 1

        return {'evaluated': evaluated, 'impacts_saved': impacts_saved}
