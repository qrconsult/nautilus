"""Движок оценки макроэкономического, нефтяного и геополитического режима рынка."""

from __future__ import annotations

import copy
import math
import statistics
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from django.db.models import Count, Max, Sum

from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint

CORE_SERIES: tuple[str, ...] = (
    'DCOILWTICO',
    'DCOILBRENTEU',
    'DTWEXBGS',
    'DGS10',
    'VIXCLS',
    'GPR_INDEX',
)

FRESHNESS_SERIES: tuple[str, ...] = (
    'DCOILWTICO',
    'DCOILBRENTEU',
    'DTWEXBGS',
    'VIXCLS',
    'GPR_INDEX',
)

ALL_TRACKED_SERIES: tuple[str, ...] = (
    'DCOILWTICO',
    'DCOILBRENTEU',
    'DTWEXBGS',
    'DGS10',
    'VIXCLS',
    'GPR_INDEX',
    'STABLECOIN_MCAP_USD',
    'CRYPTO_FNG',
    'CMC_FNG',
)

MIN_ZSCORE_POINTS = 5
MIN_GEO_BASELINE_DAYS = 14.0
MAX_GEO_BASELINE_DAYS = 83.0


def _evaluate_geo_stress_core(
    series_map: dict[str, list[_SeriesPoint]],
    event_pairs: Iterable[tuple[datetime, float]],
    as_of_utc: datetime,
) -> dict:
    """Shared point-in-time geo-stress evaluation with cold-start baseline guard."""
    gpr_pts = series_map.get('GPR_INDEX') or []
    gpr_value = round(gpr_pts[-1].value, 2) if gpr_pts else None
    gpr_zscore_90d = _rolling_zscore(gpr_pts, window_days=90)

    window_7d_start = as_of_utc - timedelta(days=7)
    events_7d_sevs: list[float] = []
    prior_weighted = 0.0
    oldest_prior: datetime | None = None
    has_events = False

    for pub_at, sev in event_pairs:
        has_events = True
        if pub_at > window_7d_start:
            events_7d_sevs.append(sev)
        else:
            prior_weighted += sev
            if oldest_prior is None or pub_at < oldest_prior:
                oldest_prior = pub_at

    events_7d_weighted = round(sum(events_7d_sevs), 2)
    event_ratio = 0.0
    if oldest_prior is not None and prior_weighted > 0.0:
        baseline_days = min(
            MAX_GEO_BASELINE_DAYS,
            (window_7d_start - oldest_prior).total_seconds() / 86400.0,
        )
        if baseline_days >= MIN_GEO_BASELINE_DAYS:
            avg_weekly_baseline = prior_weighted / (baseline_days / 7.0)
            if avg_weekly_baseline > 0.0:
                event_ratio = events_7d_weighted / avg_weekly_baseline

    if gpr_value is None and not has_events:
        level = 'UNKNOWN'
    elif (gpr_zscore_90d is not None and gpr_zscore_90d >= 2.0) or (
        len(events_7d_sevs) >= 3 and events_7d_weighted >= 12.0 and event_ratio >= 2.0
    ):
        level = 'HIGH'
    elif (gpr_zscore_90d is not None and gpr_zscore_90d >= 1.0) or (
        len(events_7d_sevs) >= 2 and events_7d_weighted >= 6.0 and event_ratio >= 1.4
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


@dataclass(frozen=True)
class _SeriesPoint:
    observation_date: date
    published_at: datetime
    value: float


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _reference_point(points: list[_SeriesPoint], days_back: int) -> _SeriesPoint | None:
    """Return the latest point with observation_date <= latest_date - days_back."""
    if len(points) < 2:
        return None
    target_date = points[-1].observation_date - timedelta(days=days_back)
    for pt in reversed(points[:-1]):
        if pt.observation_date <= target_date:
            return pt
    return None


def _pct_change_over_days(points: list[_SeriesPoint], days_back: int) -> float | None:
    if len(points) < 2:
        return None
    prev = _reference_point(points, days_back)
    if prev is None or prev.value == 0.0:
        return None
    curr = points[-1].value
    pct = ((curr - prev.value) / prev.value) * 100.0
    if not math.isfinite(pct):
        return None
    return round(pct, 2)


def _abs_change_over_days(points: list[_SeriesPoint], days_back: int) -> float | None:
    if len(points) < 2:
        return None
    prev = _reference_point(points, days_back)
    if prev is None:
        return None
    diff = points[-1].value - prev.value
    if not math.isfinite(diff):
        return None
    return round(diff, 4)


def _rolling_zscore(points: list[_SeriesPoint], window_days: int) -> float | None:
    if len(points) < MIN_ZSCORE_POINTS:
        return None
    latest_date = points[-1].observation_date
    cutoff = latest_date - timedelta(days=window_days)
    window_vals: list[float] = []
    for pt in reversed(points):
        if pt.observation_date < cutoff:
            break
        window_vals.append(pt.value)
    n = len(window_vals)
    if n < MIN_ZSCORE_POINTS:
        return None
    latest_val = window_vals[0]
    mean_val = sum(window_vals) / n
    var = sum((x - mean_val) ** 2 for x in window_vals) / (n - 1)
    if not math.isfinite(var) or var <= 0.0:
        return None
    std_val = math.sqrt(var)
    if not math.isfinite(std_val) or std_val == 0.0:
        return None
    z = (latest_val - mean_val) / std_val
    if not math.isfinite(z):
        return None
    return round(z, 2)


class FundamentalRegimeService:
    """Вычисляет point-in-time срез макро-режима, нефтяного шока и геополитического стресса."""

    _LIVE_SNAPSHOT_TTL_SEC = 120.0
    _live_cache_lock = threading.Lock()
    _live_snapshot_cache: tuple[tuple, float, dict] | None = None

    @classmethod
    def clear_live_cache(cls) -> None:
        with cls._live_cache_lock:
            cls._live_snapshot_cache = None

    @staticmethod
    def _live_cache_key(freshness_hours: int) -> tuple:
        macro_agg = MacroSeriesPoint.objects.aggregate(
            max_id=Max('id'),
            cnt=Count('id'),
            max_pub=Max('published_at'),
            sum_val=Sum('value'),
        )
        geo_agg = GeopoliticalEvent.objects.aggregate(
            max_id=Max('id'),
            cnt=Count('id'),
            max_pub=Max('published_at'),
        )
        macro_pub = macro_agg['max_pub']
        geo_pub = geo_agg['max_pub']
        sum_val = macro_agg['sum_val']
        return (
            int(freshness_hours),
            macro_agg['max_id'],
            macro_agg['cnt'],
            _to_utc(macro_pub).isoformat() if isinstance(macro_pub, datetime) else (str(macro_pub) if macro_pub is not None else None),
            str(sum_val.normalize()) if isinstance(sum_val, Decimal) else (str(sum_val) if sum_val is not None else None),
            geo_agg['max_id'],
            geo_agg['cnt'],
            _to_utc(geo_pub).isoformat() if isinstance(geo_pub, datetime) else (str(geo_pub) if geo_pub is not None else None),
        )

    @classmethod
    def get_snapshot(
        cls,
        as_of: datetime | None = None,
        freshness_hours: int = 72,
    ) -> dict:
        if as_of is not None:
            return cls._compute_snapshot(as_of=as_of, freshness_hours=freshness_hours)

        with cls._live_cache_lock:
            cache_key = cls._live_cache_key(freshness_hours)
            cached = cls._live_snapshot_cache
            if (
                cached is not None
                and cached[0] == cache_key
                and (time.monotonic() - cached[1]) < cls._LIVE_SNAPSHOT_TTL_SEC
            ):
                return copy.deepcopy(cached[2])

            snapshot = cls._compute_snapshot(as_of=None, freshness_hours=freshness_hours)
            cls._live_snapshot_cache = (cache_key, time.monotonic(), snapshot)
            return copy.deepcopy(snapshot)

    @classmethod
    def _compute_snapshot(
        cls,
        as_of: datetime | None = None,
        freshness_hours: int = 72,
    ) -> dict:
        as_of_utc = _to_utc(as_of)
        series_map = cls._load_series(as_of_utc)
        missing_series = [code for code in ALL_TRACKED_SERIES if not series_map.get(code)]
        available = any(bool(series_map.get(code)) for code in CORE_SERIES)
        is_fresh = cls._compute_freshness(series_map, as_of_utc, freshness_hours)

        oil_shock = cls._evaluate_oil_shock(series_map)
        geo_stress = cls._evaluate_geo_stress(series_map, as_of_utc)
        crypto_liquidity = cls._evaluate_crypto_liquidity(series_map)

        stress_score, macro_regime, drivers = cls._evaluate_macro_regime(
            series_map=series_map,
            oil_shock=oil_shock,
            geo_stress=geo_stress,
            crypto_liquidity=crypto_liquidity,
            available=available,
        )

        summary_line = cls._build_summary_line(
            available=available,
            is_fresh=is_fresh,
            macro_regime=macro_regime,
            stress_score=stress_score,
            oil_shock=oil_shock,
            geo_stress=geo_stress,
        )

        return {
            'as_of': as_of_utc.isoformat(),
            'available': available,
            'is_fresh': is_fresh,
            'macro_regime': macro_regime,
            'stress_score': stress_score,
            'oil_shock': oil_shock,
            'geo_stress': geo_stress,
            'crypto_liquidity': crypto_liquidity,
            'drivers': drivers,
            'missing_series': missing_series,
            'summary_line': summary_line,
        }

    @staticmethod
    def _load_series(as_of_utc: datetime) -> dict[str, list[_SeriesPoint]]:
        rows = (
            MacroSeriesPoint.objects.filter(
                series_code__in=ALL_TRACKED_SERIES,
                published_at__lte=as_of_utc,
            )
            .order_by('series_code', 'observation_date')
            .values_list('series_code', 'observation_date', 'published_at', 'value')
        )
        series_map: dict[str, list[_SeriesPoint]] = {}
        for code, obs_date, pub_at, raw_val in rows:
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(val):
                continue
            series_map.setdefault(code, []).append(
                _SeriesPoint(
                    observation_date=obs_date,
                    published_at=_to_utc(pub_at),
                    value=val,
                )
            )
        return series_map

    @staticmethod
    def _compute_freshness(
        series_map: dict[str, list[_SeriesPoint]],
        as_of_utc: datetime,
        freshness_hours: int,
    ) -> bool:
        latest_pubs = [
            series_map[code][-1].published_at
            for code in FRESHNESS_SERIES
            if series_map.get(code)
        ]
        if not latest_pubs:
            return False
        effective_hours = (
            max(int(freshness_hours), 96)
            if as_of_utc.weekday() in (5, 6, 0)
            else int(freshness_hours)
        )
        newest_pub = max(latest_pubs)
        age = as_of_utc - newest_pub
        return timedelta(0) <= age <= timedelta(hours=effective_hours)

    @staticmethod
    def _evaluate_oil_shock(series_map: dict[str, list[_SeriesPoint]]) -> dict:
        wti_pts = series_map.get('DCOILWTICO') or []
        brent_pts = series_map.get('DCOILBRENTEU') or []
        wti_val = round(wti_pts[-1].value, 2) if wti_pts else None
        brent_val = round(brent_pts[-1].value, 2) if brent_pts else None

        primary = wti_pts if wti_pts else brent_pts
        if not primary:
            return {
                'status': 'UNKNOWN',
                'wti': None,
                'brent': None,
                'chg_5d_pct': None,
                'chg_20d_pct': None,
                'zscore_60d': None,
            }

        chg_5d_pct = _pct_change_over_days(primary, 5)
        chg_20d_pct = _pct_change_over_days(primary, 20)
        zscore_60d = _rolling_zscore(primary, window_days=60)

        if (zscore_60d is not None and zscore_60d >= 2.0) or (
            chg_5d_pct is not None and chg_5d_pct >= 8.0
        ):
            status = 'SPIKE_UP'
        elif (zscore_60d is not None and zscore_60d <= -2.0) or (
            chg_5d_pct is not None and chg_5d_pct <= -8.0
        ):
            status = 'DROP'
        else:
            status = 'NORMAL'

        return {
            'status': status,
            'wti': wti_val,
            'brent': brent_val,
            'chg_5d_pct': chg_5d_pct,
            'chg_20d_pct': chg_20d_pct,
            'zscore_60d': zscore_60d,
        }

    @staticmethod
    def _evaluate_geo_stress(
        series_map: dict[str, list[_SeriesPoint]],
        as_of_utc: datetime,
    ) -> dict:
        window_90d_start = as_of_utc - timedelta(days=90)
        window_7d_start = as_of_utc - timedelta(days=7)

        events_90d = list(
            GeopoliticalEvent.objects.filter(
                published_at__lte=as_of_utc,
                published_at__gt=window_90d_start,
            ).order_by('-severity', '-published_at')
        )
        event_pairs = [(_to_utc(ev.published_at), float(ev.severity or 1)) for ev in events_90d]
        result = _evaluate_geo_stress_core(series_map, event_pairs, as_of_utc)

        events_7d = [ev for ev in events_90d if _to_utc(ev.published_at) > window_7d_start]
        result['top_events'] = [
            {
                'title': ev.title,
                'region': ev.region,
                'topic': ev.topic,
                'severity': int(ev.severity or 1),
                'event_date': ev.event_date.isoformat(),
                'source': ev.source,
            }
            for ev in events_7d[:5]
        ]
        return result

    @staticmethod
    def _evaluate_crypto_liquidity(series_map: dict[str, list[_SeriesPoint]]) -> dict:
        stable_pts = series_map.get('STABLECOIN_MCAP_USD') or []
        fng_pts = series_map.get('CRYPTO_FNG') or []
        cmc_pts = series_map.get('CMC_FNG') or []

        stable_mcap = round(stable_pts[-1].value, 2) if stable_pts else None
        stable_7d = _pct_change_over_days(stable_pts, 7)
        stable_30d = _pct_change_over_days(stable_pts, 30)
        alt_fear_greed = int(round(fng_pts[-1].value)) if fng_pts else None
        cmc_fear_greed = int(round(cmc_pts[-1].value)) if cmc_pts else None
        # CMC — основной индекс в интерфейсе; alternative.me остаётся запасным.
        fear_greed = cmc_fear_greed if cmc_fear_greed is not None else alt_fear_greed

        return {
            'stablecoin_mcap_usd': stable_mcap,
            'stablecoin_7d_pct': stable_7d,
            'stablecoin_30d_pct': stable_30d,
            'fear_greed': fear_greed,
            'fear_greed_source': 'coinmarketcap' if cmc_fear_greed is not None else 'alternative_me',
            'cmc_fear_greed': cmc_fear_greed,
            'alternative_fear_greed': alt_fear_greed,
        }

    @staticmethod
    def _evaluate_macro_regime(
        series_map: dict[str, list[_SeriesPoint]],
        oil_shock: dict,
        geo_stress: dict,
        crypto_liquidity: dict,
        available: bool,
    ) -> tuple[int, str, list[str]]:
        if not available:
            return 40, 'UNKNOWN', []

        score = 40
        drivers: list[str] = []

        # VIX
        vix_pts = series_map.get('VIXCLS') or []
        if vix_pts:
            vix_val = vix_pts[-1].value
            if vix_val > 28.0:
                score += 25
                drivers.append(f'VIX высокий ({vix_val:.1f})')
            elif vix_val > 22.0:
                score += 12
                drivers.append(f'VIX повышен ({vix_val:.1f})')
            elif vix_val < 16.0:
                score -= 15
                drivers.append(f'VIX низкий ({vix_val:.1f})')

        # DXY (DTWEXBGS) 20d %
        dxy_pts = series_map.get('DTWEXBGS') or []
        dxy_20d = _pct_change_over_days(dxy_pts, 20)
        if dxy_20d is not None:
            if dxy_20d > 2.0:
                score += 15
                drivers.append(f'Индекс доллара (DXY) вырос за 20д (+{dxy_20d:.1f}%)')
            elif dxy_20d < -2.0:
                score -= 12
                drivers.append(f'Индекс доллара (DXY) снизился за 20д ({dxy_20d:.1f}%)')

        # US10Y (DGS10) 20d percentage points
        us10y_pts = series_map.get('DGS10') or []
        us10y_20d = _abs_change_over_days(us10y_pts, 20)
        if us10y_20d is not None:
            if us10y_20d > 0.30:
                score += 10
                drivers.append(f'Доходность US10Y выросла за 20д (+{us10y_20d:.2f} п.п.)')
            elif us10y_20d < -0.30:
                score -= 8
                drivers.append(f'Доходность US10Y снизилась за 20д ({us10y_20d:.2f} п.п.)')

        # Oil shock
        if oil_shock['status'] == 'SPIKE_UP':
            score += 15
            oil_px = oil_shock['wti'] if oil_shock['wti'] is not None else oil_shock['brent']
            chg_5d = oil_shock['chg_5d_pct']
            detail = f'${oil_px:.1f}' if oil_px is not None else ''
            if chg_5d is not None:
                detail = f'{detail}, {chg_5d:+.1f}% за 5д'.strip(', ')
            drivers.append(f'Резкий рост нефти ({detail})' if detail else 'Резкий рост нефти')
        elif oil_shock['status'] == 'DROP':
            score -= 5
            oil_px = oil_shock['wti'] if oil_shock['wti'] is not None else oil_shock['brent']
            chg_5d = oil_shock['chg_5d_pct']
            detail = f'${oil_px:.1f}' if oil_px is not None else ''
            if chg_5d is not None:
                detail = f'{detail}, {chg_5d:+.1f}% за 5д'.strip(', ')
            drivers.append(f'Снижение нефти ({detail})' if detail else 'Снижение нефти')

        # Geopolitical stress
        if geo_stress['level'] == 'HIGH':
            score += 15
            if geo_stress['gpr_zscore_90d'] is not None and geo_stress['gpr_zscore_90d'] >= 2.0:
                drivers.append(
                    f"Высокий геополитический стресс (GPR z={geo_stress['gpr_zscore_90d']:.1f})"
                )
            else:
                drivers.append(
                    f"Всплеск геополитических событий за 7д (вес {geo_stress['events_7d_weighted']:.0f})"
                )
        elif geo_stress['level'] == 'ELEVATED':
            score += 7
            drivers.append('Повышенный геополитический фон')

        # Informative crypto liquidity driver (does not distort macro score weights)
        stable_7d = crypto_liquidity.get('stablecoin_7d_pct')
        if stable_7d is not None and abs(stable_7d) >= 1.5:
            direction = 'приток' if stable_7d > 0 else 'отток'
            drivers.append(f'Ликвидность стейблкоинов: {direction} за 7д ({stable_7d:+.1f}%)')

        stress_score = max(0, min(100, int(round(score))))
        if stress_score >= 60:
            macro_regime = 'RISK_OFF'
        elif stress_score <= 35:
            macro_regime = 'RISK_ON'
        else:
            macro_regime = 'NEUTRAL'

        return stress_score, macro_regime, drivers

    @staticmethod
    def _build_summary_line(
        available: bool,
        is_fresh: bool,
        macro_regime: str,
        stress_score: int,
        oil_shock: dict,
        geo_stress: dict,
    ) -> str:
        if not available:
            return 'Фундаментальный фон: данных нет (требуется синхронизация).'

        oil_part = f"Нефть: {oil_shock['status']}"
        oil_px = oil_shock['wti'] if oil_shock['wti'] is not None else oil_shock['brent']
        if oil_px is not None:
            oil_label = 'WTI' if oil_shock['wti'] is not None else 'Brent'
            oil_part = f"Нефть: {oil_shock['status']} ({oil_label} ${oil_px:.1f})"

        freshness_label = 'свежие' if is_fresh else 'устаревшие'
        return (
            f"Режим: {macro_regime} (стресс {stress_score}/100) | "
            f"{oil_part} | Геополитика: {geo_stress['level']} | "
            f"Данные: {freshness_label}"
        )


REGIME_HUMAN: dict[str, tuple[str, str]] = {
    'RISK_ON': ('Спокойный рынок', 'Аппетит к риску высокий, макрофон поддерживает покупки.'),
    'NEUTRAL': ('Смешанный фон', 'Единого перекоса нет: часть индикаторов спокойна, часть напряжена.'),
    'RISK_OFF': ('Режим страха', 'Инвесторы уходят в защитные активы — покупки (LONG) сейчас опаснее.'),
    'UNKNOWN': ('Данных пока нет', 'Нажмите «Обновить данные» в Базе знаний, чтобы загрузить макро-показатели.'),
}
OIL_HUMAN: dict[str, str] = {
    'NORMAL': 'Цена стабильна',
    'SPIKE_UP': 'Резкий скачок вверх (риск инфляции)',
    'DROP': 'Сильное падение (риск рецессии)',
    'UNKNOWN': 'Нет данных по нефти',
}
GEO_HUMAN: dict[str, str] = {
    'LOW': 'Спокойный новостной фон',
    'ELEVATED': 'Напряжённость повышена',
    'HIGH': 'Острый кризис / всплеск конфликтов',
    'UNKNOWN': 'Нет данных по геополитике',
}


def humanize_driver(text: str) -> str:
    """Translate compact technical regime driver text into plain trader Russian."""
    raw = str(text or '').strip()
    if raw.startswith('VIX повышен'):
        return raw + ' — на фондовом рынке нервно (обычно спокойно до 20, тревожно выше 25).'
    if raw.startswith('Высокий VIX'):
        return raw + ' — сильная паника на рынках, возможны резкие проливы.'
    if raw.startswith('Низкий VIX'):
        return raw + ' — рынки спокойны, страха нет.'
    if 'DXY' in raw:
        return raw + ' — сильный доллар обычно давит на крипту, слабый помогает росту.'
    if 'Нефть' in raw:
        return raw + ' — резкий рост нефти разгоняет инфляцию и мешает снижению ставок.'
    if 'GPR' in raw or 'геополит' in raw.lower():
        return raw + ' — индекс геополитической напряжённости по мировым СМИ.'
    if 'Стейблкоины' in raw:
        return raw + ' — приток стейблкоинов означает свежие деньги на рынке.'
    return raw


def explain_arbiter_impact(snapshot: dict | None) -> dict:
    """Explain how SignalArbiter scores LONG/SHORT given the current fundamental snapshot."""
    snap = snapshot if isinstance(snapshot, dict) else {}
    if not (snap.get('available') and snap.get('is_fresh')):
        return {
            'mode': 'fallback_rag_keywords',
            'mode_label': 'Оценка по новостям (нет свежих цифр)',
            'long_penalty': 0,
            'short_penalty': 0,
            'long_label': 'Проверяет новости в RAG',
            'short_label': 'Проверяет новости в RAG',
            'explanation': 'Свежих цифр по макро/нефти нет (>3 дней), поэтому фильтр страхуется по тревожным словам в новостях.',
        }
    oil_status = str(((snap.get('oil_shock') or {}).get('status')) or 'UNKNOWN').upper()
    geo_level = str(((snap.get('geo_stress') or {}).get('level')) or 'UNKNOWN').upper()
    macro_regime = str(snap.get('macro_regime') or 'UNKNOWN').upper()

    if oil_status == 'SPIKE_UP' or geo_level == 'HIGH':
        triggers = []
        if oil_status == 'SPIKE_UP':
            triggers.append('резкий скачок нефти')
        if geo_level == 'HIGH':
            triggers.append('острый геополитический кризис')
        return {
            'mode': 'quantitative',
            'mode_label': 'Активен защитный фильтр',
            'long_penalty': 1,
            'short_penalty': 1,
            'long_label': 'Размер сделки ×0.5 (осторожно)',
            'short_label': 'Размер сделки ×0.5 (осторожно)',
            'explanation': f"Зафиксирован шок ({', '.join(triggers)}): возможны резкие выносы в обе стороны, поэтому объём новых сделок режется вдвое.",
        }
    if macro_regime == 'RISK_OFF':
        return {
            'mode': 'quantitative',
            'mode_label': 'Активен фильтр страха',
            'long_penalty': 1,
            'short_penalty': 0,
            'long_label': 'Размер сделки ×0.5 (осторожно)',
            'short_label': 'Без ограничений (×1.0)',
            'explanation': 'На рынке режим бегства из риска: новые покупки (LONG) уменьшаются вдвое, а шорты идут без ограничений.',
        }
    return {
        'mode': 'quantitative',
        'mode_label': 'Ограничений нет',
        'long_penalty': 0,
        'short_penalty': 0,
        'long_label': 'Полный объём (×1.0)',
        'short_label': 'Полный объём (×1.0)',
        'explanation': 'Критических перекосов по нефти, доллару, VIX и геополитике нет — торговля идёт в обычном режиме.',
    }


def describe_snapshot_human(snapshot: dict | None) -> dict:
    """Convert FundamentalRegimeService.get_snapshot() into plain Russian labels and descriptions."""
    snap = snapshot if isinstance(snapshot, dict) else {}
    mr_code = str(snap.get('macro_regime') or 'UNKNOWN').upper()
    mr_title, mr_desc = REGIME_HUMAN.get(mr_code, REGIME_HUMAN['UNKNOWN'])
    oil_code = str(((snap.get('oil_shock') or {}).get('status')) or 'UNKNOWN').upper()
    geo_code = str(((snap.get('geo_stress') or {}).get('level')) or 'UNKNOWN').upper()
    liq = snap.get('crypto_liquidity') or {}
    fng_val = liq.get('fear_greed')
    fng_source = str(liq.get('fear_greed_source') or '').lower()
    fng_prefix = 'CMC' if fng_source == 'coinmarketcap' else 'Alternative.me'
    if fng_val is None:
        fng_label = 'Нет данных'
    elif fng_val <= 20:
        fng_label = f'{fng_prefix} {fng_val}/100 (Экстремальный страх)'
    elif fng_val <= 40:
        fng_label = f'{fng_prefix} {fng_val}/100 (Страх)'
    elif fng_val <= 60:
        fng_label = f'{fng_prefix} {fng_val}/100 (Нейтрально)'
    elif fng_val <= 80:
        fng_label = f'{fng_prefix} {fng_val}/100 (Жадность)'
    else:
        fng_label = f'{fng_prefix} {fng_val}/100 (Экстремальная жадность)'
    return {
        'regime_title': mr_title,
        'regime_desc': mr_desc,
        'oil_title': OIL_HUMAN.get(oil_code, oil_code),
        'geo_title': GEO_HUMAN.get(geo_code, geo_code),
        'fng_label': fng_label,
        'drivers': [humanize_driver(d) for d in (snap.get('drivers') or [])],
    }
