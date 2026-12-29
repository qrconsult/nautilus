"""Движок 3-слойных структурных дивергенций: Нарратив ↔ Деривативы ↔ Макро-ликвидность."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from apps.decision.credibility import SourceCredibilityService
from apps.decision.fundamentals import FundamentalRegimeService
from apps.decision.models import DivergenceSnapshot, NarrativeCluster, TimelineEvent
from apps.exchanges.models import TradingPair
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.models import Candle
from apps.market_data.oi_admission import load_admitted_oi

logger = logging.getLogger(__name__)

DIVERGENCE_FUNDING_LOOKBACK = 750
DIVERGENCE_FUNDING_WINDOW_DAYS = 30
DIVERGENCE_OI_LOOKBACK = 300
DIVERGENCE_OI_WINDOW_HOURS = 36


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)


def _funding_admission_diagnostics(admission) -> dict:
    if admission is None:
        return {
            'pair_id': None,
            'trusted': False,
            'derived_state': 'UNAVAILABLE',
            'reasons': ['READ_UNAVAILABLE'],
            'reason_counts': {'READ_UNAVAILABLE': 1},
        }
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


def _oi_admission_diagnostics(admission) -> dict:
    if admission is None:
        return {
            'pair_id': None,
            'trusted': False,
            'derived_state': 'UNAVAILABLE',
            'reasons': ['READ_UNAVAILABLE'],
            'reason_counts': {'READ_UNAVAILABLE': 1},
            'manual_research_only': True,
            'continuous_oi_claimed': False,
        }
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
        'future_events': admission.future_events,
        'future_collections': admission.future_collections,
        'off_grid': admission.off_grid,
        'off_grid_rows': admission.off_grid_rows,
        'stale': admission.stale,
        'status_counts': dict(admission.status_counts),
        'expected_events': admission.expected_events,
        'missing_events': admission.missing_events,
        'coverage_pct': admission.coverage_pct,
        'gap_count': admission.gap_count,
        'gaps': list(admission.gaps),
        'grid_policy_supplied': admission.grid_policy_supplied,
        'grid_step_hours': admission.grid_step_hours,
        'max_age_hours': admission.max_age_hours,
        'oi_age_hours': admission.oi_age_hours,
        'last_event_timestamp': admission.last_event_timestamp,
        'lookback': admission.lookback,
        'manual_research_only': admission.manual_research_only,
        'continuous_oi_claimed': admission.continuous_oi_claimed,
    })


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return timezone.now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def _clamp(val: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(val)))


def _resolve_main_pair(asset: str) -> TradingPair | None:
    qs = TradingPair.objects.filter(base_asset__iexact=asset).order_by('-is_active', 'id')
    perp = qs.filter(symbol__contains=':USDT').first()
    return perp or qs.first()


class DivergenceService:
    """Вычисляет DivergenceSnapshot по каждому активу."""

    @classmethod
    def compute_for_asset(
        cls,
        asset: str,
        *,
        as_of: datetime | None = None,
        fundamental_snapshot: dict | None = None,
        save: bool = True,
    ) -> dict:
        asset_up = str(asset or 'BTC').strip().upper()
        as_of_utc = _to_utc(as_of)

        if fundamental_snapshot is None:
            try:
                fundamental_snapshot = FundamentalRegimeService.get_snapshot(as_of=as_of_utc)
            except Exception:
                fundamental_snapshot = {'available': False, 'macro_regime': 'UNKNOWN', 'stress_score': 50}

        regime = str(fundamental_snapshot.get('macro_regime') or 'ALL')

        # 1. Layer 1: Narrative Score [-1, +1] over last 72h
        win_start = as_of_utc - timedelta(hours=72)
        events = list(
            TimelineEvent.objects.filter(
                published_at__gte=win_start,
                published_at__lte=as_of_utc,
            ).order_by('-published_at')
        )

        num = 0.0
        den = 0.0
        contrarian_weight_sum = 0.0
        active_clusters: dict[int, dict] = {}
        cred_cache: dict[tuple[str, str], dict] = {}

        for ev in events:
            ev_assets = {str(a).upper() for a in (ev.assets_json or []) if a}
            if asset_up in ev_assets:
                scope_mult = 1.0
                cred_asset = asset_up
            elif 'GLOBAL' in ev_assets:
                scope_mult = 0.6
                cred_asset = 'GLOBAL'
            else:
                continue

            ckey = (ev.source_id, cred_asset)
            if ckey not in cred_cache:
                cred_cache[ckey] = SourceCredibilityService.resolve_claim_weight(
                    ev.source_id, cred_asset, regime=regime, horizon_hours=72
                )
            cred = cred_cache[ckey]
            dt_hours = max(0.0, (as_of_utc - _to_utc(ev.published_at)).total_seconds() / 3600.0)
            decay = math.exp(-dt_hours / 36.0)
            w = float(ev.novelty_score or 1.0) * float(cred['effective_weight']) * decay * scope_mult
            s_val = float(ev.sentiment_score or 0.0)
            if s_val == 0.0:
                s_val = 0.5 if ev.sentiment == 'BULLISH' else (-0.5 if ev.sentiment == 'BEARISH' else 0.0)
            num += s_val * w
            den += w
            if cred.get('contrarian_flag'):
                contrarian_weight_sum += w
            if ev.cluster_id and ev.cluster_id not in active_clusters:
                active_clusters[ev.cluster_id] = {
                    'title': ev.title[:100],
                    'sentiment': ev.sentiment,
                    'source': ev.source_label,
                }

        narrative_score = round(_clamp(num / den), 3) if den > 0 else 0.0
        contrarian_pressure = round(contrarian_weight_sum / den, 3) if den > 0 else 0.0

        # 2. Layer 2: Derivatives Crowding [-1, +1]
        pair = _resolve_main_pair(asset_up)
        funding_pctile: float | None = None
        latest_fr_pct: float | None = None
        oi_change_24h_pct: float | None = None
        price_change_24h_pct: float | None = None
        derivatives_score = 0.0
        funding_state = 'MISSING'
        funding_reasons = ['NO_PAIR']
        funding_diagnostics = {
            'pair_id': None,
            'trusted': False,
            'derived_state': 'MISSING',
            'reasons': ['NO_PAIR'],
            'reason_counts': {'NO_PAIR': 1},
        }
        oi_state = 'MISSING'
        oi_reasons = ['NO_PAIR']
        oi_diagnostics = {
            'pair_id': None,
            'trusted': False,
            'derived_state': 'MISSING',
            'reasons': ['NO_PAIR'],
            'reason_counts': {'NO_PAIR': 1},
            'manual_research_only': True,
            'continuous_oi_claimed': False,
        }

        if pair is not None:
            try:
                funding_admission = load_admitted_funding(
                    pair,
                    lookback=DIVERGENCE_FUNDING_LOOKBACK,
                    evaluation_time=as_of_utc,
                )
            except Exception as exc:
                logger.warning(
                    "Funding admission failed for %s: %s",
                    getattr(pair, 'symbol', pair), exc,
                )
                funding_state = 'UNAVAILABLE'
                funding_reasons = ['READ_UNAVAILABLE']
                funding_diagnostics = {
                    'pair_id': getattr(pair, 'pk', None),
                    'trusted': False,
                    'derived_state': 'UNAVAILABLE',
                    'reasons': ['READ_UNAVAILABLE'],
                    'reason_counts': {'READ_UNAVAILABLE': 1},
                }
            else:
                funding_state = funding_admission.derived_state
                funding_reasons = list(funding_admission.reasons)
                funding_diagnostics = _funding_admission_diagnostics(funding_admission)
                if funding_admission.trusted and funding_admission.points:
                    window_start = as_of_utc - timedelta(days=DIVERGENCE_FUNDING_WINDOW_DAYS)
                    window_points = [
                        point for point in funding_admission.points
                        if point.event_timestamp >= window_start
                    ]
                    if window_points:
                        fr_rows = [float(point.rate) for point in window_points]
                        cur_fr = fr_rows[-1]
                        latest_fr_pct = round(cur_fr * 100.0, 4)
                        less_or_eq = sum(1 for v in fr_rows if v <= cur_fr)
                        funding_pctile = round(less_or_eq / len(fr_rows), 3)
                        derivatives_score = (funding_pctile - 0.5) * 2.0

            try:
                oi_admission = load_admitted_oi(
                    pair,
                    evaluation_time=as_of_utc,
                    lookback=DIVERGENCE_OI_LOOKBACK,
                )
            except Exception as exc:
                logger.warning(
                    "OI admission failed for %s: %s",
                    getattr(pair, 'symbol', pair), exc,
                )
                oi_state = 'UNAVAILABLE'
                oi_reasons = ['READ_UNAVAILABLE']
                oi_diagnostics = {
                    'pair_id': getattr(pair, 'pk', None),
                    'trusted': False,
                    'derived_state': 'UNAVAILABLE',
                    'reasons': ['READ_UNAVAILABLE'],
                    'reason_counts': {'READ_UNAVAILABLE': 1},
                    'manual_research_only': True,
                    'continuous_oi_claimed': False,
                }
            else:
                oi_state = oi_admission.derived_state
                oi_reasons = list(oi_admission.reasons)
                oi_diagnostics = _oi_admission_diagnostics(oi_admission)
                if oi_admission.trusted and oi_admission.points:
                    oi_window_start = as_of_utc - timedelta(
                        hours=DIVERGENCE_OI_WINDOW_HOURS
                    )
                    oi_points = [
                        point for point in oi_admission.points
                        if point.event_timestamp >= oi_window_start
                        and point.event_timestamp <= as_of_utc
                    ]
                    if len(oi_points) >= 2:
                        first_point = oi_points[0]
                        last_point = oi_points[-1]
                        first_raw = (
                            first_point.open_interest_usd
                            if first_point.open_interest_usd is not None
                            else first_point.open_interest
                        )
                        last_raw = (
                            last_point.open_interest_usd
                            if last_point.open_interest_usd is not None
                            else last_point.open_interest
                        )
                        if first_raw is not None and last_raw is not None:
                            first_oi = float(first_raw)
                            last_oi = float(last_raw)
                            if first_oi > 0:
                                oi_change_24h_pct = round(
                                    (last_oi - first_oi) / first_oi * 100.0, 2
                                )
                                if (
                                    funding_pctile is not None
                                    and oi_change_24h_pct > 2.0
                                ):
                                    if funding_pctile >= 0.75:
                                        derivatives_score = min(
                                            1.0, derivatives_score + 0.15
                                        )
                                    elif funding_pctile <= 0.25:
                                        derivatives_score = max(
                                            -1.0, derivatives_score - 0.15
                                        )

            c_rows = list(
                Candle.objects.filter(
                    pair=pair,
                    timeframe='1h',
                    timestamp__gte=as_of_utc - timedelta(hours=26),
                    timestamp__lte=as_of_utc,
                )
                .order_by('timestamp')
                .values_list('close', flat=True)
            )
            if len(c_rows) >= 2 and float(c_rows[0]) > 0:
                price_change_24h_pct = round((float(c_rows[-1]) - float(c_rows[0])) / float(c_rows[0]) * 100.0, 2)

        derivatives_score = round(_clamp(derivatives_score), 3)

        # 3. Layer 3: Macro Liquidity [-1, +1]
        macro_score = 0.0
        if fundamental_snapshot.get('available'):
            stress = float(fundamental_snapshot.get('stress_score') or 50.0)
            macro_score = (50.0 - stress) / 50.0
            oil_st = str(((fundamental_snapshot.get('oil_shock') or {}).get('status')) or '').upper()
            geo_lv = str(((fundamental_snapshot.get('geo_stress') or {}).get('level')) or '').upper()
            if oil_st == 'SPIKE_UP':
                macro_score -= 0.2
            if geo_lv == 'HIGH':
                macro_score -= 0.2
            macro_score = round(_clamp(macro_score), 3)

        # Divergence Index (0..100): max disagreement across layers
        spread_nm = abs(narrative_score - macro_score)
        spread_dm = abs(derivatives_score - macro_score)
        spread_nd = abs(narrative_score - derivatives_score)
        raw_div = max(spread_nm, spread_dm, spread_nd * 0.8) / 2.0 * 100.0
        if contrarian_pressure >= 0.30 and abs(narrative_score) >= 0.35:
            raw_div = min(100.0, raw_div + 15.0)
        divergence_index = round(max(0.0, min(100.0, raw_div)), 1)

        # Pattern classification
        if (
            narrative_score >= 0.45
            and (derivatives_score >= 0.50 or (funding_pctile is not None and funding_pctile >= 0.80))
            and (macro_score <= -0.15 or contrarian_pressure >= 0.30)
        ):
            pattern_code = 'BULLISH_HYPE_CROWDED_TOP'
            explain = 'Бычий ажиотаж и перегретые лонги в деривативах на фоне слабого макро или слабых источников.'
        elif narrative_score <= -0.45 and derivatives_score <= -0.45 and macro_score > -0.35:
            pattern_code = 'PANIC_CAPITULATION_DIVERGENCE'
            explain = 'Паника в новостях и отрицательный фандинг без системного макро-обвала (риск сквиза вверх).'
        elif asset_up != 'BTC' and narrative_score >= 0.40 and macro_score <= -0.35:
            pattern_code = 'MACRO_HEADWIND_ALT_HYPE'
            explain = f'Локальный хайп по {asset_up} против встречного макро-ветра (RISK_OFF).'
        elif narrative_score >= 0.30 and derivatives_score >= 0.30 and macro_score >= 0.30:
            pattern_code = 'ALIGNED_BULL'
            explain = 'Все три слоя (Нарратив, Деривативы, Макро) согласованы вверх.'
        elif narrative_score <= -0.30 and derivatives_score <= -0.30 and macro_score <= -0.30:
            pattern_code = 'ALIGNED_BEAR'
            explain = 'Все три слоя (Нарратив, Деривативы, Макро) согласованы вниз.'
        else:
            pattern_code = 'NEUTRAL'
            explain = 'Выраженного структурного перекоса между слоями нет.'

        details = {
            'funding_pctile': funding_pctile,
            'latest_funding_pct': latest_fr_pct,
            'funding_state': funding_state,
            'funding_reasons': funding_reasons,
            'funding_diagnostics': funding_diagnostics,
            'oi_state': oi_state,
            'oi_reasons': oi_reasons,
            'oi_diagnostics': oi_diagnostics,
            'oi_change_24h_pct': oi_change_24h_pct,
            'price_change_24h_pct': price_change_24h_pct,
            'contrarian_pressure': contrarian_pressure,
            'macro_regime': regime,
            'active_clusters': list(active_clusters.values())[:5],
            'explain': explain,
        }

        if save:
            DivergenceSnapshot.objects.create(
                asset=asset_up[:16],
                computed_at=as_of_utc,
                narrative_score=narrative_score,
                derivatives_score=derivatives_score,
                macro_score=macro_score,
                divergence_index=divergence_index,
                pattern_code=pattern_code,
                details_json=details,
            )

        return {
            'asset': asset_up,
            'computed_at': as_of_utc.isoformat(),
            'narrative_score': narrative_score,
            'derivatives_score': derivatives_score,
            'macro_score': macro_score,
            'divergence_index': divergence_index,
            'pattern_code': pattern_code,
            'details': details,
        }

    @classmethod
    def recompute(cls, assets: list[str] | None = None) -> dict:
        now_utc = timezone.now()
        try:
            snap = FundamentalRegimeService.get_snapshot(as_of=now_utc)
        except Exception:
            snap = {'available': False, 'macro_regime': 'UNKNOWN', 'stress_score': 50}

        if assets is None:
            db_bases = list(
                TradingPair.objects.filter(is_active=True).values_list('base_asset', flat=True).distinct()
            )
            assets = list(dict.fromkeys(['BTC', 'ETH', 'SOL', *[str(b).upper() for b in db_bases if b]]))[:12]

        out = []
        for asset in assets:
            out.append(cls.compute_for_asset(asset, as_of=now_utc, fundamental_snapshot=snap, save=True))
        return {'assets': len(out), 'snapshots': out}
