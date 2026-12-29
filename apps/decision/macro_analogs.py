"""Движок исторических аналогов фундаментальных режимов на локальных свечах."""

from __future__ import annotations

import logging
import math
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from django.db.models import Count, Q

from apps.decision.fundamentals import (
    CORE_SERIES,
    FundamentalRegimeService,
    _SeriesPoint,
    _evaluate_geo_stress_core,
    _to_utc,
)
from apps.decision.rag import KnowledgeRAGService
from apps.exchanges.models import TradingPair
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.models import Candle, GeopoliticalEvent, MacroSeriesPoint
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

MIN_DAILY_CANDLES_BEFORE_4H_FALLBACK = 30
SCENARIO_FUNDING_LOOKBACK = 300


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)


def _funding_admission_diagnostics(admission) -> dict:
    return _json_safe({
        'pair_id': admission.pair_id,
        'trusted': admission.trusted,
        'derived_state': admission.derived_state,
        'reasons': list(admission.reasons),
        'reason_counts': dict(admission.reason_counts),
        'raw_rows': admission.raw_rows,
        'trusted_rows': admission.trusted_rows,
        'trusted_events': admission.trusted_events,
        'unique_events': admission.unique_events,
        'duplicates': admission.duplicates,
        'legacy_rows': admission.legacy_rows,
        'missing_observations': admission.missing_observations,
        'error_observations': admission.error_observations,
        'invalid_rows': admission.invalid_rows,
        'future_rows': admission.future_rows,
        'off_grid': admission.off_grid,
        'off_grid_rows': admission.off_grid_rows,
        'stale': admission.stale,
        'status_counts': dict(admission.status_counts),
        'expected_events': admission.expected_events,
        'missing_events': admission.missing_events,
        'coverage_pct': admission.coverage_pct,
        'gap_count': admission.gap_count,
        'gaps': list(admission.gaps),
        'intervals': list(admission.intervals),
        'interval_hours': admission.interval_hours,
        'max_age_hours': admission.max_age_hours,
        'funding_age_hours': admission.funding_age_hours,
        'last_event_timestamp': admission.last_event_timestamp,
        'lookback': admission.lookback,
    })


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
    passed_pair = symbol_or_pair if isinstance(symbol_or_pair, TradingPair) else None
    raw = str(passed_pair.symbol if passed_pair is not None else (symbol_or_pair or '')).strip()
    if not raw and passed_pair is not None:
        raw = str(passed_pair.base_asset or '').strip()
    if not raw:
        return passed_pair

    base_qs = TradingPair.objects.annotate(
        d1_count=Count('candles', filter=Q(candles__timeframe='1d')),
        total_count=Count('candles'),
    ).order_by('-d1_count', '-total_count', 'id')

    def _prefer_passed_on_tie(candidate: TradingPair) -> TradingPair:
        if passed_pair is not None and passed_pair.pk is not None and candidate.pk != passed_pair.pk:
            passed_stats = base_qs.filter(pk=passed_pair.pk).values('d1_count', 'total_count').first()
            if passed_stats and (passed_stats['d1_count'], passed_stats['total_count']) == (
                candidate.d1_count,
                candidate.total_count,
            ):
                return passed_pair
        return candidate

    exact = base_qs.filter(symbol__iexact=raw).first()
    if exact is not None and (exact.d1_count > 0 or exact.total_count > 0):
        return _prefer_passed_on_tie(exact)

    upper = raw.upper()
    if passed_pair is not None and (passed_pair.base_asset or '').strip():
        base = passed_pair.base_asset.strip().upper()
    elif '/' in upper:
        base = upper.split('/')[0].strip()
    elif upper.endswith('USDT') and len(upper) > 4:
        base = upper[:-4].strip()
    else:
        base = upper

    if base:
        by_base = base_qs.filter(base_asset__iexact=base).first()
        if by_base is not None and (by_base.d1_count > 0 or by_base.total_count > 0):
            return _prefer_passed_on_tie(by_base)

    if passed_pair is not None:
        return passed_pair
    return exact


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
    return _evaluate_geo_stress_core(series_map, events_90d, as_of_utc)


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


def _has_valid_horizon(
    bar_date: date,
    horizons: tuple[int, ...],
    date_to_idx: dict[date, int],
    as_of_date: date,
) -> bool:
    for h in horizons:
        target_date = bar_date + timedelta(days=h)
        if target_date <= as_of_date and target_date in date_to_idx:
            return True
    return False


def _compute_horizon_stats(
    bars: list[_DailyBar],
    episodes: list[_HistoricalCandidate],
    horizon: int,
    as_of_date: date,
    date_to_idx: dict[date, int],
) -> dict:
    returns: list[float] = []
    mfes: list[float] = []
    maes: list[float] = []

    for ep in episodes:
        target_date = ep.bar_date + timedelta(days=horizon)
        if target_date > as_of_date:
            continue
        exit_idx = date_to_idx.get(target_date)
        if exit_idx is None or exit_idx <= ep.idx:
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
    from apps.decision.vector_store import NoopEmbeddingProvider

    ep_dt = min(
        datetime(episode_date.year, episode_date.month, episode_date.day, 23, 59, 59, tzinfo=timezone.utc),
        as_of_utc,
    )
    query = f'{base_asset} macro oil geopolitics нефть макро'.strip()
    try:
        res = KnowledgeRAGService.search(
            query,
            limit=1,
            as_of=ep_dt,
            embedding_provider=NoopEmbeddingProvider(),
        )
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

    _REGIME_MAP_TTL_SEC = 300.0
    _regime_map_lock = threading.Lock()
    _regime_map_cache: tuple[tuple, float, dict[date, tuple[str, str, str]]] | None = None

    @classmethod
    def _build_daily_regime_map(
        cls,
        dates_needed: list[date],
        as_of_utc: datetime,
    ) -> dict[date, tuple[str, str, str]]:
        preloaded_macro = _preload_core_macro_points(as_of_utc)
        preloaded_events = _preload_geo_events(as_of_utc)
        active_macro: dict[str, list[_SeriesPoint]] = {code: [] for code in CORE_SERIES}
        macro_ptrs: dict[str, int] = {code: 0 for code in CORE_SERIES}
        ev_ptr = 0
        events_90d: deque[tuple[datetime, float]] = deque()
        out: dict[date, tuple[str, str, str]] = {}

        for bar_date in sorted(set(dates_needed)):
            d_end = min(
                datetime(bar_date.year, bar_date.month, bar_date.day, 23, 59, 59, tzinfo=timezone.utc),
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

            if not any(bool(active_macro[code]) for code in CORE_SERIES):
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
            out[bar_date] = (macro_regime, oil_shock['status'], geo_stress['level'])
        return out

    @classmethod
    def _get_daily_regime_map(
        cls,
        dates_needed: list[date],
        as_of_utc: datetime,
        *,
        is_live: bool,
    ) -> dict[date, tuple[str, str, str]]:
        if not is_live:
            return cls._build_daily_regime_map(dates_needed, as_of_utc)

        cache_key = (as_of_utc.date(), FundamentalRegimeService._live_cache_key(72))
        now_mono = time.monotonic()
        with cls._regime_map_lock:
            cached = cls._regime_map_cache
            if cached is not None and cached[0] == cache_key and (now_mono - cached[1]) < cls._REGIME_MAP_TTL_SEC:
                return cached[2]

        # Build across the full calendar range from earliest macro point to today so every coin shares one map
        first_macro_date = (
            MacroSeriesPoint.objects.order_by('observation_date')
            .values_list('observation_date', flat=True)
            .first()
        )
        min_d = first_macro_date or (min(dates_needed) if dates_needed else as_of_utc.date())
        if dates_needed and min(dates_needed) < min_d:
            min_d = min(dates_needed)
        all_days: list[date] = []
        cur = min_d
        end_d = as_of_utc.date()
        while cur <= end_d:
            all_days.append(cur)
            cur += timedelta(days=1)
        regime_map = cls._build_daily_regime_map(all_days, as_of_utc)
        with cls._regime_map_lock:
            cls._regime_map_cache = (cache_key, time.monotonic(), regime_map)
        return regime_map

    @classmethod
    def find_similar_regimes(
        cls,
        symbol_or_pair,
        as_of: datetime | None = None,
        horizons: tuple[int, ...] = (3, 7, 14),
        min_spacing_days: int = 7,
        min_sample_size: int = 5,
        include_rag_context: bool = True,
    ) -> dict:
        as_of_utc = _to_utc(as_of)
        as_of_date = as_of_utc.date()
        clean_horizons = tuple(sorted({int(h) for h in (horizons or (3, 7, 14)) if int(h) > 0})) or (3, 7, 14)
        min_horizon = min(clean_horizons)
        min_n = max(1, int(min_sample_size))

        snapshot = (
            FundamentalRegimeService.get_snapshot()
            if as_of is None
            else FundamentalRegimeService.get_snapshot(as_of=as_of_utc)
        )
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
        date_to_idx = {b.bar_date: i for i, b in enumerate(bars)}
        regime_map = cls._get_daily_regime_map(
            [b.bar_date for b in bars],
            as_of_utc,
            is_live=(as_of is None),
        )
        candidates: list[_HistoricalCandidate] = []
        for idx, bar in enumerate(bars):
            if not _has_valid_horizon(bar.bar_date, clean_horizons, date_to_idx, as_of_date):
                continue
            hit = regime_map.get(bar.bar_date)
            if hit is None:
                continue
            macro_regime, oil_status, geo_level = hit
            candidates.append(
                _HistoricalCandidate(
                    idx=idx,
                    bar_date=bar.bar_date,
                    macro_regime=macro_regime,
                    oil_shock=oil_status,
                    geo_stress=geo_level,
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
            h: _compute_horizon_stats(bars, selected, h, as_of_date, date_to_idx)
            for h in clean_horizons
        }
        if all(horizons_out[h]['sample_size'] == 0 for h in clean_horizons):
            return _unavailable(0)

        base_asset = (pair.base_asset or pair.symbol.split('/')[0]).upper()
        recent_episodes = list(reversed(selected[-5:]))
        episodes_out: list[dict] = []
        for ep in recent_episodes:
            ret_7d: float | None = None
            target_7d = ep.bar_date + timedelta(days=7)
            exit_7d_idx = date_to_idx.get(target_7d)
            if (
                exit_7d_idx is not None
                and exit_7d_idx > ep.idx
                and target_7d <= as_of_date
                and bars[exit_7d_idx].bar_date <= as_of_date
                and bars[ep.idx].close > 0
            ):
                val = ((bars[exit_7d_idx].close - bars[ep.idx].close) / bars[ep.idx].close) * 100.0
                if math.isfinite(val):
                    ret_7d = round(val, 2)

            episodes_out.append({
                'date': ep.bar_date.isoformat(),
                'return_7d_pct': ret_7d,
                'rag_context': _fetch_episode_rag_context(base_asset, ep.bar_date, as_of_utc) if include_rag_context else [],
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

    @classmethod
    def build_scenario_cone(
        cls,
        symbol_or_pair,
        *,
        as_of: datetime | None = None,
        horizons: tuple[int, ...] = (1, 3, 7, 14),
        min_spacing_days: int = 7,
        min_sample_size: int = 5,
        multi_factor: bool = True,
    ) -> dict:
        """
        Многофакторный сценарный конус (макро-режим + нефть + нарратив/фандинг) с проекцией в USD.
        Не конфликтует с patterns.compute_forecast_cone() и отдаётся под ключом macro_forecast_cone.
        """
        as_of_utc = _to_utc(as_of)
        as_of_date = as_of_utc.date()
        clean_horizons = tuple(sorted({int(h) for h in (horizons or (1, 3, 7, 14)) if int(h) > 0})) or (1, 3, 7, 14)

        base_res = cls.find_similar_regimes(
            symbol_or_pair,
            as_of=as_of_utc if as_of is not None else None,
            horizons=clean_horizons,
            min_spacing_days=min_spacing_days,
            min_sample_size=min_sample_size,
            include_rag_context=False,
        )
        pair = _resolve_deepest_pair(symbol_or_pair)
        if not base_res.get('available') or pair is None:
            return {
                'available': False,
                'symbol': base_res.get('symbol') or (pair.symbol if pair else str(symbol_or_pair or '')),
                'match_level': base_res.get('match_level', 'insufficient'),
                'sample_size': base_res.get('sample_size', 0),
                'quantiles': {},
                'points': [],
                'factors': {},
                'summary_line': '',
            }

        bars = _load_closed_daily_bars(pair, as_of_utc)
        if not bars:
            return {
                'available': False,
                'symbol': pair.symbol,
                'match_level': 'insufficient',
                'sample_size': 0,
                'quantiles': {},
                'points': [],
                'factors': {},
                'summary_line': '',
            }
        date_to_idx = {b.bar_date: i for i, b in enumerate(bars)}
        anchor_bar = bars[-1]
        anchor_price = anchor_bar.close
        anchor_ts = int(datetime(
            anchor_bar.bar_date.year, anchor_bar.bar_date.month, anchor_bar.bar_date.day, tzinfo=timezone.utc
        ).timestamp())

        # Определяем доминирующий нарратив и фандинг-корзину на as_of
        dominant_topic = ''
        narrative_topic_state = 'OK'
        funding_state = 'NOT_APPLICABLE'
        funding_reasons = ['MULTI_FACTOR_DISABLED']
        funding_bucket = 'NOT_APPLICABLE'
        funding_diagnostics = {
            'pair_id': getattr(pair, 'pk', None),
            'trusted': False,
            'derived_state': 'NOT_APPLICABLE',
            'reasons': ['MULTI_FACTOR_DISABLED'],
            'reason_counts': {'MULTI_FACTOR_DISABLED': 1},
        }
        if multi_factor:
            from apps.decision.models import TimelineEvent

            try:
                ev_topics = list(
                    TimelineEvent.objects.filter(
                        published_at__gte=as_of_utc - timedelta(hours=72),
                        published_at__lte=as_of_utc,
                    ).values_list('topic', flat=True)
                )
            except Exception as exc:
                logger.warning(
                    "MacroAnalog topic lookup failed for %s: %s",
                    getattr(pair, 'symbol', pair), exc,
                )
                narrative_topic_state = 'UNAVAILABLE'
                ev_topics = []
            if ev_topics:
                dominant_topic = max(set(ev_topics), key=ev_topics.count)

            funding_state = 'UNAVAILABLE'
            funding_reasons = ['READ_UNAVAILABLE']
            funding_bucket = 'UNAVAILABLE'
            funding_diagnostics = {
                'pair_id': getattr(pair, 'pk', None),
                'trusted': False,
                'derived_state': 'UNAVAILABLE',
                'reasons': ['READ_UNAVAILABLE'],
                'reason_counts': {'READ_UNAVAILABLE': 1},
            }
            try:
                funding_admission = load_admitted_funding(
                    pair,
                    lookback=SCENARIO_FUNDING_LOOKBACK,
                    evaluation_time=as_of_utc,
                )
            except Exception as exc:
                logger.warning(
                    "MacroAnalog funding admission failed for %s: %s",
                    getattr(pair, 'symbol', pair), exc,
                )
            else:
                funding_state = funding_admission.derived_state
                funding_reasons = list(funding_admission.reasons)
                funding_diagnostics = _funding_admission_diagnostics(funding_admission)
                if funding_admission.trusted and funding_admission.points:
                    fr_val = float(funding_admission.points[-1].rate)
                    funding_bucket = 'NEUTRAL'
                    if fr_val >= 0.0003:
                        funding_bucket = 'HIGH_POS'
                    elif fr_val <= -0.0001:
                        funding_bucket = 'HIGH_NEG'
                else:
                    funding_bucket = funding_state

        # Восстанавливаем исторических кандидатов из общего daily regime map
        bucket = base_res['current_bucket']
        regime_map = cls._get_daily_regime_map(
            [b.bar_date for b in bars],
            as_of_utc,
            is_live=(as_of is None),
        )
        candidates: list[_HistoricalCandidate] = []
        for idx, bar in enumerate(bars):
            if not _has_valid_horizon(bar.bar_date, clean_horizons, date_to_idx, as_of_date):
                continue
            hit = regime_map.get(bar.bar_date)
            if hit is None:
                continue
            macro_regime, oil_status, geo_level = hit
            candidates.append(
                _HistoricalCandidate(
                    idx=idx,
                    bar_date=bar.bar_date,
                    macro_regime=macro_regime,
                    oil_shock=oil_status,
                    geo_stress=geo_level,
                )
            )

        match_level = base_res['match_level']
        if match_level == 'strict':
            matched = [
                c for c in candidates
                if c.macro_regime == bucket['macro_regime']
                and c.oil_shock == bucket['oil_shock']
                and c.geo_stress == bucket['geo_stress']
            ]
        elif match_level == 'relaxed_macro_oil':
            matched = [
                c for c in candidates
                if c.macro_regime == bucket['macro_regime'] and c.oil_shock == bucket['oil_shock']
            ]
        else:
            matched = [c for c in candidates if c.macro_regime == bucket['macro_regime']]
        selected = _dedupe_by_spacing(matched, min_spacing_days=min_spacing_days)

        def _pct_quantile(vals: list[float], q: float) -> float:
            s = sorted(vals)
            if len(s) == 1:
                return s[0]
            pos = (len(s) - 1) * q
            lo = int(math.floor(pos))
            hi = min(len(s) - 1, lo + 1)
            frac = pos - lo
            return s[lo] * (1.0 - frac) + s[hi] * frac

        quantiles: dict[int, dict] = {}
        points: list[dict] = [{
            'time': anchor_ts,
            'horizon_h': 0,
            'p10': round(anchor_price, 6),
            'p25': round(anchor_price, 6),
            'p50': round(anchor_price, 6),
            'p75': round(anchor_price, 6),
            'p90': round(anchor_price, 6),
        }]

        for h in clean_horizons:
            rets: list[float] = []
            for ep in selected:
                t_date = ep.bar_date + timedelta(days=h)
                if t_date > as_of_date:
                    continue
                ex_idx = date_to_idx.get(t_date)
                if ex_idx is not None and ex_idx > ep.idx and bars[ep.idx].close > 0:
                    r = ((bars[ex_idx].close - bars[ep.idx].close) / bars[ep.idx].close) * 100.0
                    if math.isfinite(r):
                        rets.append(r)
            if not rets:
                continue
            q10 = round(_pct_quantile(rets, 0.10), 2)
            q25 = round(_pct_quantile(rets, 0.25), 2)
            q50 = round(_pct_quantile(rets, 0.50), 2)
            q75 = round(_pct_quantile(rets, 0.75), 2)
            q90 = round(_pct_quantile(rets, 0.90), 2)
            quantiles[h] = {
                'horizon_days': h,
                'sample_size': len(rets),
                'p10_pct': q10,
                'p25_pct': q25,
                'p50_pct': q50,
                'p75_pct': q75,
                'p90_pct': q90,
            }
            points.append({
                'time': anchor_ts + h * 86400,
                'horizon_h': h * 24,
                'p10': round(anchor_price * (1.0 + q10 / 100.0), 6),
                'p25': round(anchor_price * (1.0 + q25 / 100.0), 6),
                'p50': round(anchor_price * (1.0 + q50 / 100.0), 6),
                'p75': round(anchor_price * (1.0 + q75 / 100.0), 6),
                'p90': round(anchor_price * (1.0 + q90 / 100.0), 6),
            })

        q7 = quantiles.get(7) or (next(iter(quantiles.values())) if quantiles else None)
        summary_line = ''
        if q7:
            summary_line = (
                f"Макро+Нарратив конус ({bucket['macro_regime']}, n={len(selected)}): "
                f"через {q7['horizon_days']}д P25={q7['p25_pct']:+.1f}% · P50={q7['p50_pct']:+.1f}% · P75={q7['p75_pct']:+.1f}%"
            )

        return {
            'available': len(points) >= 2,
            'symbol': pair.symbol,
            'as_of': as_of_utc.isoformat(),
            'match_level': match_level,
            'sample_size': len(selected),
            'factors': {
                **bucket,
                'narrative_topic': dominant_topic or 'any',
                'narrative_topic_state': narrative_topic_state,
                'funding_bucket': funding_bucket,
                'funding_state': funding_state,
                'funding_reasons': funding_reasons,
                'funding_diagnostics': funding_diagnostics,
            },
            'quantiles': quantiles,
            'points': points,
            'summary_line': summary_line,
        }
