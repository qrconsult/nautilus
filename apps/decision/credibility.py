"""Байесовский движок точности источников (Source Credibility & CROWD_FADE)."""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from apps.decision.models import AssetClaim, EventImpact, SourceCredibility
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

PRIOR_STRENGTH = 15.0
MIN_SAMPLE_FOR_WEIGHT = 5
MIN_SAMPLE_FOR_CONTRARIAN = 12
CONTRARIAN_SKILL_THRESHOLD = -12.0
HORIZONS = (24, 72, 168)
_HORIZON_FIELD = {
    24: 'ret_24h_pct',
    72: 'ret_72h_pct',
    168: 'ret_7d_pct',
}


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return timezone.now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def _compute_directional_base_rates(
    assets: set[str],
    as_of_utc: datetime,
    window_days: int = 365,
) -> dict[tuple[str, int], tuple[float, float]]:
    """
    Возвращает {(asset, horizon_hours): (bull_up_pct, bear_down_pct)} по закрытым свечам за 365 дней.
    """
    out: dict[tuple[str, int], tuple[float, float]] = {}
    start_dt = as_of_utc - timedelta(days=window_days)
    cutoff_1d = closed_candle_cutoff('1d', now=as_of_utc)

    for asset in assets:
        if asset == 'GLOBAL':
            continue
        pair = TradingPair.objects.filter(base_asset__iexact=asset).order_by('-is_active', 'id').first()
        if pair is None:
            continue
        closes = [
            float(c)
            for c in Candle.objects.filter(
                pair=pair,
                timeframe='1d',
                timestamp__gte=start_dt,
                timestamp__lte=cutoff_1d,
            )
            .order_by('timestamp')
            .values_list('close', flat=True)
            if c is not None and float(c) > 0
        ]
        if len(closes) < 10:
            # Fallback на 1h -> 24h шаг
            cutoff_1h = closed_candle_cutoff('1h', now=as_of_utc)
            h_closes = [
                float(c)
                for c in Candle.objects.filter(
                    pair=pair,
                    timeframe='1h',
                    timestamp__gte=start_dt,
                    timestamp__lte=cutoff_1h,
                )
                .order_by('timestamp')
                .values_list('close', flat=True)
                if c is not None and float(c) > 0
            ]
            for h in HORIZONS:
                step = h
                if len(h_closes) <= step:
                    out[(asset, h)] = (50.0, 50.0)
                    continue
                ups = 0
                downs = 0
                tot = 0
                for i in range(0, len(h_closes) - step, max(1, step // 2)):
                    ret = h_closes[i + step] - h_closes[i]
                    tot += 1
                    if ret > 0:
                        ups += 1
                    elif ret < 0:
                        downs += 1
                out[(asset, h)] = (
                    round(ups / tot * 100.0, 2) if tot else 50.0,
                    round(downs / tot * 100.0, 2) if tot else 50.0,
                )
            continue

        for h in HORIZONS:
            step_days = max(1, h // 24)
            if len(closes) <= step_days:
                out[(asset, h)] = (50.0, 50.0)
                continue
            ups = 0
            downs = 0
            tot = 0
            for i in range(len(closes) - step_days):
                ret = closes[i + step_days] - closes[i]
                tot += 1
                if ret > 0:
                    ups += 1
                elif ret < 0:
                    downs += 1
            out[(asset, h)] = (
                round(ups / tot * 100.0, 2) if tot else 50.0,
                round(downs / tot * 100.0, 2) if tot else 50.0,
            )
    return out


def _shrink_weight(sample_size: int, skill_lift_pp: float) -> float:
    if sample_size < MIN_SAMPLE_FOR_WEIGHT:
        return 1.0
    w_raw = 1.0 + (sample_size / (sample_size + PRIOR_STRENGTH)) * (skill_lift_pp / 25.0)
    return round(max(0.35, min(1.65, w_raw)), 4)


class SourceCredibilityService:
    """Считает точность источников относительно безусловного базового уровня (Skill/Lift)."""

    @classmethod
    def _evaluate_rows(cls, as_of: datetime | None = None) -> list[dict]:
        as_of_utc = _to_utc(as_of)
        claims = list(
            AssetClaim.objects.filter(
                stance__in=('BULLISH', 'BEARISH'),
                published_at__lte=as_of_utc,
            )
            .select_related('event')
            .order_by('published_at')
        )
        if not claims:
            return []

        event_ids = {c.event_id for c in claims}
        impacts_by_key: dict[tuple[int, str], EventImpact] = {}
        for imp in EventImpact.objects.filter(event_id__in=event_ids):
            impacts_by_key[(imp.event_id, imp.asset)] = imp

        used_assets = {('BTC' if c.asset == 'GLOBAL' else c.asset) for c in claims}
        base_rates = _compute_directional_base_rates(used_assets, as_of_utc=as_of_utc)

        # Группируем по (source_id, asset_scope, regime, horizon_hours)
        buckets: dict[tuple[str, str, str, int], dict] = {}
        source_labels: dict[str, str] = {}

        for claim in claims:
            ev = claim.event
            source_id = claim.source_id
            source_labels[source_id] = ev.source_label or source_id
            imp_asset = 'BTC' if claim.asset == 'GLOBAL' else claim.asset
            imp = impacts_by_key.get((ev.id, imp_asset))
            if imp is None:
                continue
            regime_val = imp.regime_at_event or 'NEUTRAL'
            pub_utc = _to_utc(claim.published_at)

            for h in HORIZONS:
                if pub_utc + timedelta(hours=h) > as_of_utc:
                    continue
                ret_val = getattr(imp, _HORIZON_FIELD[h], None)
                if ret_val is None or not math.isfinite(float(ret_val)):
                    continue
                ret_f = float(ret_val)
                signed_ret = ret_f if claim.stance == 'BULLISH' else -ret_f
                is_win = signed_ret > 0.0
                up_br, down_br = base_rates.get((imp_asset, h), (50.0, 50.0))
                call_br = up_br if claim.stance == 'BULLISH' else down_br

                scopes = [
                    (claim.asset, regime_val),
                    (claim.asset, 'ALL'),
                    ('ALL', regime_val),
                    ('ALL', 'ALL'),
                ]
                for a_scope, r_scope in dict.fromkeys(scopes):
                    bkey = (source_id, a_scope, r_scope, h)
                    b = buckets.setdefault(
                        bkey,
                        {'wins': 0, 'total': 0, 'base_sum': 0.0, 'ret_sum': 0.0},
                    )
                    b['total'] += 1
                    if is_win:
                        b['wins'] += 1
                    b['base_sum'] += call_br
                    b['ret_sum'] += signed_ret

        rows_out: list[dict] = []
        for (source_id, a_scope, r_scope, h), st in buckets.items():
            n = st['total']
            win_rate = round(st['wins'] / n * 100.0, 2) if n else 50.0
            base_rate = round(st['base_sum'] / n, 2) if n else 50.0
            skill_lift = round(win_rate - base_rate, 2)
            avg_ret = round(st['ret_sum'] / n, 2) if n else 0.0
            weight = _shrink_weight(n, skill_lift)
            contrarian = bool(n >= MIN_SAMPLE_FOR_CONTRARIAN and skill_lift <= CONTRARIAN_SKILL_THRESHOLD)
            rows_out.append({
                'source_id': source_id,
                'source_label': source_labels.get(source_id, source_id),
                'asset_scope': a_scope,
                'regime': r_scope,
                'horizon_hours': h,
                'sample_size': n,
                'win_rate_pct': win_rate,
                'base_rate_pct': base_rate,
                'skill_lift_pp': skill_lift,
                'avg_call_return_pct': avg_ret,
                'effective_weight': weight,
                'contrarian_flag': contrarian,
            })
        return rows_out

    @classmethod
    def recompute(cls) -> dict:
        """Пересчитывает живой срез SourceCredibility в БД."""
        now_utc = timezone.now()
        rows = cls._evaluate_rows(as_of=now_utc)
        with transaction.atomic():
            SourceCredibility.objects.all().delete()
            objs = [
                SourceCredibility(
                    source_id=r['source_id'],
                    source_label=r['source_label'][:120],
                    asset_scope=r['asset_scope'][:16],
                    regime=r['regime'][:16],
                    horizon_hours=r['horizon_hours'],
                    sample_size=r['sample_size'],
                    win_rate_pct=r['win_rate_pct'],
                    base_rate_pct=r['base_rate_pct'],
                    skill_lift_pp=r['skill_lift_pp'],
                    avg_call_return_pct=r['avg_call_return_pct'],
                    effective_weight=r['effective_weight'],
                    contrarian_flag=r['contrarian_flag'],
                    as_of_cutoff=now_utc,
                )
                for r in rows
            ]
            if objs:
                SourceCredibility.objects.bulk_create(objs)
        return {'records': len(rows)}

    @classmethod
    def compute_as_of(cls, as_of: datetime, asset_scope: str = 'ALL', horizon_hours: int = 72) -> list[dict]:
        """Исторический срез точности источников строго до as_of без изменения живых весов в БД."""
        rows = cls._evaluate_rows(as_of=as_of)
        filtered = [
            r for r in rows
            if r['horizon_hours'] == int(horizon_hours)
            and r['regime'] == 'ALL'
            and r['asset_scope'] in (asset_scope, 'ALL')
        ]
        # Оставляем приоритетно asset_scope, иначе ALL
        by_src: dict[str, dict] = {}
        for r in filtered:
            sid = r['source_id']
            if sid not in by_src or r['asset_scope'] == asset_scope:
                by_src[sid] = r
        return sorted(by_src.values(), key=lambda x: (x['effective_weight'], x['sample_size']), reverse=True)

    @classmethod
    def resolve_claim_weight(
        cls,
        source_id: str,
        asset: str,
        regime: str = 'ALL',
        horizon_hours: int = 72,
    ) -> dict:
        """Иерархия выбора байесовского веса источника с fallback на априор 1.0."""
        default = {
            'effective_weight': 1.0,
            'contrarian_flag': False,
            'sample_size': 0,
            'skill_lift_pp': 0.0,
            'win_rate_pct': 50.0,
            'base_rate_pct': 50.0,
            'status': 'INSUFFICIENT_SAMPLE',
        }
        if not source_id:
            return default

        asset_up = str(asset or 'ALL').upper()
        reg_up = str(regime or 'ALL').upper()
        h = int(horizon_hours or 72)
        rows = list(
            SourceCredibility.objects.filter(source_id=source_id, sample_size__gte=MIN_SAMPLE_FOR_WEIGHT)
        )
        if not rows:
            return default

        lookup = {(r.asset_scope, r.regime, int(r.horizon_hours)): r for r in rows}
        candidates = (
            (asset_up, reg_up, h),
            ('ALL', reg_up, h),
            (asset_up, 'ALL', 72),
            ('ALL', 'ALL', 72),
        )
        for key in candidates:
            hit = lookup.get(key)
            if hit is not None:
                return {
                    'effective_weight': float(hit.effective_weight),
                    'contrarian_flag': bool(hit.contrarian_flag),
                    'sample_size': int(hit.sample_size),
                    'skill_lift_pp': float(hit.skill_lift_pp),
                    'win_rate_pct': float(hit.win_rate_pct),
                    'base_rate_pct': float(hit.base_rate_pct),
                    'status': 'CALIBRATED',
                }
        return default
