"""Кросс-рыночная матрица перетока импульса Lead-Lag (CascadeEdge)."""

from __future__ import annotations

import bisect
import logging
import math
import statistics
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from apps.decision.models import CascadeEdge
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, GeopoliticalEvent, MacroSeriesPoint
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

LAGS_HOURS = (4, 24, 72)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def _load_series_candles(pair: TradingPair, timeframe: str, start_dt: datetime, cutoff: datetime) -> tuple[list[datetime], list[float]]:
    rows = (
        Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__gte=start_dt, timestamp__lte=cutoff)
        .order_by('timestamp')
        .values_list('timestamp', 'close')
    )
    ts_list: list[datetime] = []
    close_list: list[float] = []
    for ts, c in rows:
        try:
            cf = float(c)
        except (TypeError, ValueError):
            continue
        if cf <= 0 or not math.isfinite(cf):
            continue
        ts_list.append(_to_utc(ts))
        close_list.append(cf)
    return ts_list, close_list


def _forward_move(
    times: list[datetime],
    closes: list[float],
    t0: datetime,
    lag_hours: int,
    bar_delta: timedelta,
) -> float | None:
    if not times:
        return None
    entry_idx = bisect.bisect_right(times, t0 - bar_delta) - 1
    exit_idx = bisect.bisect_right(times, t0 + timedelta(hours=lag_hours) - bar_delta) - 1
    if entry_idx < 0 or exit_idx <= entry_idx:
        return None
    c0 = closes[entry_idx]
    c1 = closes[exit_idx]
    if c0 <= 0:
        return None
    ret = (c1 - c0) / c0 * 100.0
    return ret if math.isfinite(ret) else None


class CascadeService:
    """Рассчитывает условную передачу импульса от макро/гео/BTC/ETH к ведомым активам."""

    @classmethod
    def recompute(cls, window_days: int = 365, now: datetime | None = None) -> dict:
        now_utc = _to_utc(now or timezone.now())
        start_dt = now_utc - timedelta(days=window_days)
        cutoff_1h = closed_candle_cutoff('1h', now=now_utc)
        cutoff_1d = closed_candle_cutoff('1d', now=now_utc)

        db_bases = list(
            TradingPair.objects.filter(is_active=True).values_list('base_asset', flat=True).distinct()
        )
        followers = list(dict.fromkeys(['BTC', 'ETH', 'SOL', *[str(b).upper() for b in db_bases if b]]))[:10]

        candles_1h: dict[str, tuple[list[datetime], list[float]]] = {}
        candles_1d: dict[str, tuple[list[datetime], list[float]]] = {}
        for asset in followers:
            pair = (
                TradingPair.objects.filter(base_asset__iexact=asset)
                .order_by('-is_active', 'id')
                .first()
            )
            if pair is None:
                continue
            candles_1h[asset] = _load_series_candles(pair, '1h', start_dt, cutoff_1h)
            candles_1d[asset] = _load_series_candles(pair, '1d', start_dt, cutoff_1d)

        # Собираем события-лидеры: [(leader_key, t0_utc, leader_move_pct)]
        leader_events: dict[str, list[tuple[datetime, float]]] = {
            'MACRO_STRESS': [],
            'OIL_SPIKE': [],
            'GEO_SHOCK': [],
            'BTC': [],
            'ETH': [],
        }

        # 1. MACRO_STRESS (VIX / DXY резкий рост) и OIL_SPIKE (WTI)
        for code, lkey, pct_thresh in (('VIXCLS', 'MACRO_STRESS', 12.0), ('DTWEXBGS', 'MACRO_STRESS', 1.2), ('DCOILWTICO', 'OIL_SPIKE', 4.5)):
            pts = list(
                MacroSeriesPoint.objects.filter(series_code=code, published_at__gte=start_dt, published_at__lte=now_utc)
                .order_by('observation_date')
                .values_list('published_at', 'value')
            )
            for i in range(1, len(pts)):
                prev_v = float(pts[i - 1][1])
                cur_v = float(pts[i][1])
                if prev_v > 0:
                    chg = (cur_v - prev_v) / prev_v * 100.0
                    if chg >= pct_thresh:
                        # Для риск-шоков положительный спайк VIX/DXY/Oil обычно медвежий для риска
                        leader_events[lkey].append((_to_utc(pts[i][0]), -chg))

        # 2. GEO_SHOCK
        for pub_at, sev in GeopoliticalEvent.objects.filter(
            published_at__gte=start_dt, published_at__lte=now_utc, severity__gte=4
        ).values_list('published_at', 'severity'):
            leader_events['GEO_SHOCK'].append((_to_utc(pub_at), -float(sev)))

        # 3. BTC & ETH 24h impulse (>= 3% for BTC, >= 4% for ETH)
        for l_asset, thresh in (('BTC', 3.0), ('ETH', 4.0)):
            ts_1d, cl_1d = candles_1d.get(l_asset, ([], []))
            last_t: datetime | None = None
            for i in range(1, len(ts_1d)):
                chg = (cl_1d[i] - cl_1d[i - 1]) / cl_1d[i - 1] * 100.0
                if abs(chg) >= thresh:
                    t0 = ts_1d[i] + timedelta(days=1)
                    if last_t is None or (t0 - last_t) >= timedelta(days=2):
                        leader_events[l_asset].append((t0, chg))
                        last_t = t0

        edges_to_save: list[CascadeEdge] = []
        for lkey, events in leader_events.items():
            if not events:
                continue
            for f_asset in followers:
                if f_asset == lkey:
                    continue
                t1h, c1h = candles_1h.get(f_asset, ([], []))
                t1d, c1d = candles_1d.get(f_asset, ([], []))
                if not t1h and not t1d:
                    continue

                for lag_h in LAGS_HOURS:
                    if t1h:
                        times, closes, delta = t1h, c1h, timedelta(hours=1)
                    else:
                        if lag_h < 24:
                            continue
                        times, closes, delta = t1d, c1d, timedelta(days=1)

                    betas: list[float] = []
                    hits = 0
                    signed_moves: list[float] = []
                    for t0, l_move in events:
                        if t0 + timedelta(hours=lag_h) > now_utc:
                            continue
                        f_move = _forward_move(times, closes, t0, lag_h, delta)
                        if f_move is None:
                            continue
                        sign_l = 1.0 if l_move > 0 else -1.0
                        if (f_move * sign_l) > 0:
                            hits += 1
                        signed_moves.append(f_move * sign_l)
                        if abs(l_move) > 0.1:
                            betas.append(f_move / l_move)

                    n = len(signed_moves)
                    if n == 0:
                        continue
                    edges_to_save.append(
                        CascadeEdge(
                            leader_key=lkey,
                            follower_asset=f_asset,
                            lag_hours=lag_h,
                            sample_size=n,
                            beta_coef=round(statistics.median(betas), 3) if betas else 0.0,
                            hit_rate_pct=round(hits / n * 100.0, 1),
                            median_follower_move_pct=round(statistics.median(signed_moves), 2),
                            window_days=window_days,
                        )
                    )

        with transaction.atomic():
            CascadeEdge.objects.all().delete()
            if edges_to_save:
                CascadeEdge.objects.bulk_create(edges_to_save)

        return {'edges': len(edges_to_save)}

    @classmethod
    def recompute_if_stale(cls, max_age_hours: int = 12) -> dict:
        latest = CascadeEdge.objects.order_by('-updated_at').values_list('updated_at', flat=True).first()
        if latest is not None and (timezone.now() - _to_utc(latest)) < timedelta(hours=max_age_hours):
            return {'skipped': True, 'reason': 'fresh'}
        return cls.recompute()
