"""Движок исторических аналогов фундаментальных режимов на локальных свечах."""

from __future__ import annotations

import logging
import math
import statistics
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from django.db.models import Count, Q

from apps.decision.fundamentals import (
    CORE_SERIES,
    FundamentalRegimeService,
    _SeriesPoint,
    _rolling_zscore,
    _to_utc,
)
from apps.decision.rag import KnowledgeRAGService
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, GeopoliticalEvent, MacroSeriesPoint
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

MIN_DAILY_CANDLES_BEFORE_4H_FALLBACK = 30


@dataclass(frozen=True)
class _DailyBar:
    bar_date: date
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class _HistoricalCandidate:
    idx: int
    bar_date: date
    macro_regime: str
    oil_shock: str
    geo_stress: str


def _resolve_deepest_pair(symbol_or_pair) -> TradingPair | None:
    """Выбрать TradingPair с максимальным числом свечей по объекту, symbol или base_asset."""
    if isinstance(symbol_or_pair, TradingPair):
        return symbol_or_pair

    raw = str(symbol_or_pair or '').strip()
    if not raw:
        return None

    base_qs = TradingPair.objects.annotate(
        d1_count=Count('candles', filter=Q(candles__timeframe='1d')),
        total_count=Count('candles'),
    ).order_by('-d1_count', '-total_count', 'id')

    exact = base_qs.filter(symbol__iexact=raw).first()
    if exact is not None:
        return exact

    upper = raw.upper()
    if '/' in upper:
        base = upper.split('/')[0].strip()
    elif upper.endswith('USDT') and len(upper) > 4:
        base = upper[:-4].strip()
    else:
        base = upper

    if not base:
        return None
    return base_qs.filter(base_asset__iexact=base).first()


def _load_closed_daily_bars(pair: TradingPair, as_of_utc: datetime) -> list[_DailyBar]:
    """Загрузить закрытые дневные свечи одним ORM-запросом (с fallback на агрегацию 4h)."""
    cutoff_1d = closed_candle_cutoff('1d', now=as_of_utc)
    rows_1d = (
        Candle.objects.filter(
            pair=pair,
            timeframe='1d',
            timestamp__lte=cutoff_1d,
        )
        .order_by('timestamp')
        .values_list('timestamp', 'open', 'high', 'low', 'close')
    )

    by_date_1d: dict[date, _DailyBar] = {}
    for ts, o, h, l, c in rows_1d:
        dt_utc = _to_utc(ts)
        d = dt_utc.date()
        try:
            bar = _DailyBar(
                bar_date=d,
                open=float(o),
                high=float(h),
                low=float(l),
                close=float(c),
            )
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(bar.open) and math.isfinite(bar.high) and math.isfinite(bar.low) and math.isfinite(bar.close)):
            continue
        by_date_1d[d] = bar

    bars_1d = [by_date_1d[d] for d in sorted(by_date_1d)]
    if len(bars_1d) >= MIN_DAILY_CANDLES_BEFORE_4H_FALLBACK:
        return bars_1d

    cutoff_4h = closed_candle_cutoff('4h', now=as_of_utc)
    max_closed_day = cutoff_1d.date()
    rows_4h = (
        Candle.objects.filter(
            pair=pair,
            timeframe='4h',
            timestamp__lte=cutoff_4h,
        )
        .order_by('timestamp')
        .values_list('timestamp', 'open', 'high', 'low', 'close')
    )

    grouped: dict[date, list[tuple[float, float, float, float]]] = {}
    for ts, o, h, l, c in rows_4h:
        dt_utc = _to_utc(ts)
        d = dt_utc.date()
        if d > max_closed_day:
            continue
        try:
            vals = (float(o), float(h), float(l), float(c))
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in vals):
            continue
        grouped.setdefault(d, []).append(vals)

    bars_4h_agg = [
        _DailyBar(
            bar_date=d,
            open=pts[0][0],
            high=max(p[1] for p in pts),
            low=min(p[2] for p in pts),
            close=pts[-1][3],
        )
        for d, pts in sorted(grouped.items())
    ]

    return bars_4h_agg if len(bars_4h_agg) > len(bars_1d) else bars_1d


def _preload_core_macro_points(as_of_utc: datetime) -> dict[str, list[_SeriesPoint]]:
    """Предзагрузить все ключевые макро-ряды с published_at <= as_of_utc одним ORM-запросом."""
    rows = (
        MacroSeriesPoint.objects.filter(
            series_code__in=CORE_SERIES,
            published_at__lte=as_of_utc,
        )
        .order_by('series_code', 'published_at', 'observation_date')
        .values_list('series_code', 'observation_date', 'published_at', 'value')
    )
    out: dict[str, list[_SeriesPoint]] = {code: [] for code in CORE_SERIES}
    for code, obs_date, pub_at, raw_val in rows:
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        out.setdefault(code, []).append(
            _SeriesPoint(
                observation_date=obs_date,
                published_at=_to_utc(pub_at),
                value=val,
            )
        )
    return out


def _preload_geo_events(as_of_utc: datetime) -> list[tuple[datetime, float]]:
    """Предзагрузить геополитические события с published_at <= as_of_utc одним ORM-запросом."""
    rows = (
        GeopoliticalEvent.objects.filter(published_at__lte=as_of_utc)
        .order_by('published_at')
        .values_list('published_at', 'severity')
    )
    return [(_to_utc(pub_at), float(sev or 1)) for pub_at, sev in rows]


def _insert_by_obs_date(active: list[_SeriesPoint], pt: _SeriesPoint) -> None:
    if not active or pt.observation_date >= active[-1].observation_date:
        active.append(pt)
        return
    idx = len(active)
    while idx > 0 and active[idx - 1].observation_date > pt.observation_date:
        idx -= 1
    active.insert(idx, pt)


def _evaluate_geo_stress_from_preloaded(
    series_map: dict[str, list[_SeriesPoint]],
    events_90d: deque[tuple[datetime, float]],
    as_of_utc: datetime,
) -> dict:
    gpr_pts = series_map.get('GPR_INDEX') or []
    gpr_value = round(gpr_pts[-1].value, 2) if gpr_pts else None
    gpr_zscore_90d = _rolling_zscore(gpr_pts, window_days=90)

    window_7d_start = as_of_utc - timedelta(days=7)
    events_7d = [sev for pub_at, sev in events_90d if pub_at > window_7d_start]
    events_7d_weighted = round(sum(events_7d), 2)
    events_90d_weighted = sum(sev for _, sev in events_90d)
    avg_weekly_90d = events_90d_weighted / (90.0 / 7.0) if events_90d_weighted > 0 else 0.0
    event_ratio = (events_7d_weighted / avg_weekly_90d) if avg_weekly_90d > 0 else 0.0

    if gpr_value is None and not events_90d:
        level = 'UNKNOWN'
    elif (gpr_zscore_90d is not None and gpr_zscore_90d >= 2.0) or (
        len(events_7d) >= 3 and events_7d_weighted >= 12.0 and event_ratio >= 2.0
    ):
        level = 'HIGH'
    elif (gpr_zscore_90d is not None and gpr_zscore_90d >= 1.0) or (
        len(events_7d) >= 2 and events_7d_weighted >= 6.0 and event_ratio >= 1.4
    ):
        level = 'ELEVATED'
    else:
        level = 'LOW'

    return {
        'level': level,
        'gpr_value': gpr_value,
        'gpr_zscore_90d': gpr_zscore_90d,
        'events_7d_weighted': events_7d_weighted,
    }


def _dedupe_by_spacing(
    candidates: list[_HistoricalCandidate],
    min_spacing_days: int,
) -> list[_HistoricalCandidate]:
    spacing = max(1, int(min_spacing_days))
    selected: list[_HistoricalCandidate] = []
    last_date: date | None = None
    for cand in candidates:
        if last_date is None or (cand.bar_date - last_date).days >= spacing:
            selected.append(cand)
            last_date = cand.bar_date
    return selected


def _compute_horizon_stats(
    bars: list[_DailyBar],
    episodes: list[_HistoricalCandidate],
    horizon: int,
    as_of_date: date,
) -> dict:
    returns: list[float] = []
    mfes: list[float] = []
    maes: list[float] = []

    n_bars = len(bars)
    for ep in episodes:
        exit_idx = ep.idx + horizon
        if exit_idx >= n_bars:
            continue
        if ep.bar_date + timedelta(days=horizon) > as_of_date:
            continue
        if bars[exit_idx].bar_date > as_of_date:
            continue

        entry_close = bars[ep.idx].close
        if entry_close <= 0:
            continue
        exit_close = bars[exit_idx].close
        ret_pct = ((exit_close - entry_close) / entry_close) * 100.0
        max_high = max(bars[j].high for j in range(ep.idx + 1, exit_idx + 1))
        min_low = min(bars[j].low for j in range(ep.idx + 1, exit_idx + 1))
        mfe_pct = ((max_high - entry_close) / entry_close) * 100.0
        mae_pct = ((min_low - entry_close) / entry_close) * 100.0

        if math.isfinite(ret_pct) and math.isfinite(mfe_pct) and math.isfinite(mae_pct):
            returns.append(ret_pct)
            mfes.append(mfe_pct)
            maes.append(mae_pct)

    sample_n = len(returns)
    if sample_n == 0:
        return {
            'sample_size': 0,
            'win_rate_pct': 0.0,
            'median_return_pct': 0.0,
            'median_mfe_pct': 0.0,
            'median_mae_pct': 0.0,
        }

    win_rate = (sum(1 for r in returns if r > 0.0) / sample_n) * 100.0
    return {
        'sample_size': sample_n,
        'win_rate_pct': round(win_rate, 1),
        'median_return_pct': round(statistics.median(returns), 2),
        'median_mfe_pct': round(statistics.median(mfes), 2),
        'median_mae_pct': round(statistics.median(maes), 2),
    }


def _fetch_episode_rag_context(
    base_asset: str,
    episode_date: date,
    as_of_utc: datetime,
) -> list[str]:
    ep_dt = min(
        datetime(episode_date.year, episode_date.month, episode_date.day, 23, 59, 59, tzinfo=timezone.utc),
        as_of_utc,
    )
    query = f'{base_asset} macro oil geopolitics нефть макро'.strip()
    try:
        res = KnowledgeRAGService.search(query, limit=1, as_of=ep_dt)
        hits = res.get('results') or []
        if not hits:
            return []
        title = str(hits[0].get('title') or '').strip()
        snippet = str(hits[0].get('snippet') or '').strip()
        label = title or snippet
        return [label[:140]] if label else []
    except Exception as exc:
        logger.debug('MacroAnalog RAG lookup failed for %s: %s', episode_date, exc)
        return []


class MacroAnalogService:
    """Поиск исторических аналогов фундаментального режима на локальных свечах."""

    @classmethod
    def find_similar_regimes(
        cls,
        symbol_or_pair,
        as_of: datetime | None = None,
        horizons: tuple[int, ...] = (3, 7, 14),
        min_spacing_days: int = 7,
        min_sample_size: int = 5,
    ) -> dict:
        as_of_utc = _to_utc(as_of)
        as_of_date = as_of_utc.date()
        clean_horizons = tuple(sorted({int(h) for h in (horizons or (3, 7, 14)) if int(h) > 0})) or (3, 7, 14)
        min_horizon = min(clean_horizons)
        min_n = max(1, int(min_sample_size))

        snapshot = FundamentalRegimeService.get_snapshot(as_of=as_of_utc)
        current_bucket = {
            'oil_shock': snapshot['oil_shock']['status'],
            'macro_regime': snapshot['macro_regime'],
            'geo_stress': snapshot['geo_stress']['level'],
        }

        pair = _resolve_deepest_pair(symbol_or_pair)
        resolved_symbol = pair.symbol if pair is not None else str(symbol_or_pair or '')

        def _unavailable(sample_n: int = 0) -> dict:
            return {
                'available': False,
                'symbol': resolved_symbol,
                'as_of': as_of_utc.isoformat(),
                'current_bucket': current_bucket,
                'match_level': 'insufficient',
                'sample_size': sample_n,
                'horizons': {},
                'episodes': [],
                'summary_line': (
                    f"Исторические аналоги ({current_bucket['macro_regime']} / {current_bucket['oil_shock']}): "
                    f"недостаточно данных (n={sample_n}, минимум {min_n})."
                ),
            }

        if not snapshot['available'] or current_bucket['macro_regime'] == 'UNKNOWN' or pair is None:
            return _unavailable(0)

        bars = _load_closed_daily_bars(pair, as_of_utc)
        if len(bars) <= min_horizon:
            return _unavailable(0)

        preloaded_macro = _preload_core_macro_points(as_of_utc)
        preloaded_events = _preload_geo_events(as_of_utc)

        active_macro: dict[str, list[_SeriesPoint]] = {code: [] for code in CORE_SERIES}
        macro_ptrs: dict[str, int] = {code: 0 for code in CORE_SERIES}
        ev_ptr = 0
        events_90d: deque[tuple[datetime, float]] = deque()

        candidates: list[_HistoricalCandidate] = []
        n_bars = len(bars)

        for idx, bar in enumerate(bars):
            d_end = min(
                datetime(bar.bar_date.year, bar.bar_date.month, bar.bar_date.day, 23, 59, 59, tzinfo=timezone.utc),
                as_of_utc,
            )

            for code in CORE_SERIES:
                pts = preloaded_macro.get(code) or []
                ptr = macro_ptrs[code]
                active_list = active_macro[code]
                while ptr < len(pts) and pts[ptr].published_at <= d_end:
                    _insert_by_obs_date(active_list, pts[ptr])
                    ptr += 1
                macro_ptrs[code] = ptr

            while ev_ptr < len(preloaded_events) and preloaded_events[ev_ptr][0] <= d_end:
                events_90d.append(preloaded_events[ev_ptr])
                ev_ptr += 1
            cutoff_90d = d_end - timedelta(days=90)
            while events_90d and events_90d[0][0] <= cutoff_90d:
                events_90d.popleft()

            # Anti-lookahead gate: candidate must have at least the shortest forward horizon closed <= as_of
            if idx + min_horizon >= n_bars:
                continue
            if bar.bar_date + timedelta(days=min_horizon) > as_of_date:
                continue
            if bars[idx + min_horizon].bar_date > as_of_date:
                continue

            has_core = any(bool(active_macro[code]) for code in CORE_SERIES)
            if not has_core:
                continue

            oil_shock = FundamentalRegimeService._evaluate_oil_shock(active_macro)
            geo_stress = _evaluate_geo_stress_from_preloaded(active_macro, events_90d, d_end)
            _, macro_regime, _ = FundamentalRegimeService._evaluate_macro_regime(
                series_map=active_macro,
                oil_shock=oil_shock,
                geo_stress=geo_stress,
                crypto_liquidity={},
                available=True,
            )

            candidates.append(
                _HistoricalCandidate(
                    idx=idx,
                    bar_date=bar.bar_date,
                    macro_regime=macro_regime,
                    oil_shock=oil_shock['status'],
                    geo_stress=geo_stress['level'],
                )
            )

        # Cascading filter relaxation with cooldown deduplication
        cascade_levels = (
            (
                'strict',
                lambda c: (
                    c.macro_regime == current_bucket['macro_regime']
                    and c.oil_shock == current_bucket['oil_shock']
                    and c.geo_stress == current_bucket['geo_stress']
                ),
            ),
            (
                'relaxed_macro_oil',
                lambda c: (
                    c.macro_regime == current_bucket['macro_regime']
                    and c.oil_shock == current_bucket['oil_shock']
                ),
            ),
            (
                'relaxed_macro_only',
                lambda c: c.macro_regime == current_bucket['macro_regime'],
            ),
        )

        match_level = 'insufficient'
        selected: list[_HistoricalCandidate] = []
        best_count = 0

        for level_name, predicate in cascade_levels:
            matched = [c for c in candidates if predicate(c)]
            spaced = _dedupe_by_spacing(matched, min_spacing_days=min_spacing_days)
            best_count = max(best_count, len(spaced))
            if len(spaced) >= min_n:
                match_level = level_name
                selected = spaced
                break

        if match_level == 'insufficient':
            return _unavailable(best_count)

        horizons_out = {
            h: _compute_horizon_stats(bars, selected, h, as_of_date)
            for h in clean_horizons
        }

        base_asset = (pair.base_asset or pair.symbol.split('/')[0]).upper()
        recent_episodes = list(reversed(selected[-5:]))
        episodes_out: list[dict] = []
        for ep in recent_episodes:
            ret_7d: float | None = None
            if (
                ep.idx + 7 < n_bars
                and ep.bar_date + timedelta(days=7) <= as_of_date
                and bars[ep.idx + 7].bar_date <= as_of_date
                and bars[ep.idx].close > 0
            ):
                val = ((bars[ep.idx + 7].close - bars[ep.idx].close) / bars[ep.idx].close) * 100.0
                if math.isfinite(val):
                    ret_7d = round(val, 2)

            episodes_out.append({
                'date': ep.bar_date.isoformat(),
                'return_7d_pct': ret_7d,
                'rag_context': _fetch_episode_rag_context(base_asset, ep.bar_date, as_of_utc),
            })

        primary_h = (
            7 if (7 in horizons_out and horizons_out[7]['sample_size'] > 0)
            else next((h for h in clean_horizons if horizons_out[h]['sample_size'] > 0), clean_horizons[0])
        )
        p_stats = horizons_out[primary_h]
        bucket_desc = (
            current_bucket['macro_regime']
            if match_level == 'relaxed_macro_only'
            else f"{current_bucket['macro_regime']} / {current_bucket['oil_shock']}"
        )
        summary_line = (
            f"Исторические аналоги ({bucket_desc}, n={len(selected)}): "
            f"{base_asset} за {primary_h}д медиана {p_stats['median_return_pct']:+.1f}%, "
            f"win-rate {p_stats['win_rate_pct']:.0f}%, MAE {p_stats['median_mae_pct']:+.1f}%"
        )

        return {
            'available': True,
            'symbol': resolved_symbol,
            'as_of': as_of_utc.isoformat(),
            'current_bucket': current_bucket,
            'match_level': match_level,
            'sample_size': len(selected),
            'horizons': horizons_out,
            'episodes': episodes_out,
            'summary_line': summary_line,
        }
