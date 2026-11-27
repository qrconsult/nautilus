"""Движок 3-слойных структурных дивергенций: Нарратив ↔ Деривативы ↔ Макро-ликвидность."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from apps.decision.credibility import SourceCredibilityService
from apps.decision.fundamentals import FundamentalRegimeService
from apps.decision.models import DivergenceSnapshot, NarrativeCluster, TimelineEvent
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, DerivativesMetric, FundingHistory, OpenInterestHistory

logger = logging.getLogger(__name__)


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

        if pair is not None:
            fr_rows = [
                float(r)
                for r in FundingHistory.objects.filter(
                    pair=pair,
                    timestamp__gte=as_of_utc - timedelta(days=30),
                    timestamp__lte=as_of_utc,
                )
                .order_by('timestamp')
                .values_list('rate', flat=True)
            ]
            if fr_rows:
                cur_fr = fr_rows[-1]
                latest_fr_pct = round(cur_fr * 100.0, 4)
                less_or_eq = sum(1 for v in fr_rows if v <= cur_fr)
                funding_pctile = round(less_or_eq / len(fr_rows), 3)
                derivatives_score = (funding_pctile - 0.5) * 2.0
            else:
                dm = DerivativesMetric.objects.filter(pair=pair, timestamp__lte=as_of_utc).order_by('-timestamp').first()
                if dm and dm.funding_rate is not None:
                    cur_fr = float(dm.funding_rate)
                    latest_fr_pct = round(cur_fr * 100.0, 4)
                    derivatives_score = _clamp(cur_fr / 0.0005)
                    funding_pctile = round((derivatives_score + 1.0) / 2.0, 3)

            oi_rows = list(
                OpenInterestHistory.objects.filter(
                    pair=pair,
                    timestamp__gte=as_of_utc - timedelta(hours=36),
                    timestamp__lte=as_of_utc,
                )
                .order_by('timestamp')
                .values_list('timestamp', 'open_interest_usd', 'open_interest')
            )
            if len(oi_rows) >= 2:
                first_oi = float(oi_rows[0][1] or oi_rows[0][2] or 0)
                last_oi = float(oi_rows[-1][1] or oi_rows[-1][2] or 0)
                if first_oi > 0:
                    oi_change_24h_pct = round((last_oi - first_oi) / first_oi * 100.0, 2)
                    if (funding_pctile or 0.5) >= 0.75 and oi_change_24h_pct > 2.0:
                        derivatives_score = min(1.0, derivatives_score + 0.15)
                    elif (funding_pctile or 0.5) <= 0.25 and oi_change_24h_pct > 2.0:
                        derivatives_score = max(-1.0, derivatives_score - 0.15)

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
