"""Сервисы выдачи битемпоральной хронологии и 3-слойной аналитики (с режимом As-Of)."""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Count, Q
from django.db.models.functions import TruncDay, TruncMonth, TruncYear

from apps.decision.credibility import SourceCredibilityService
from apps.decision.divergence import DivergenceService
from apps.decision.macro_analogs import MacroAnalogService
from apps.decision.models import (
    AssetClaim,
    CascadeEdge,
    DivergenceSnapshot,
    EventImpact,
    NarrativeCluster,
    SourceCredibility,
    TimelineEvent,
)
from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle


def parse_as_of_param(raw: str | None) -> datetime | None:
    txt = str(raw or '').strip()
    if not txt:
        return None
    try:
        iso = txt.replace('Z', '+00:00')
        if len(iso) == 10:
            d = datetime.strptime(iso, '%Y-%m-%d')
            return datetime(d.year, d.month, d.day, 23, 59, 59, 999999, tzinfo=dt_timezone.utc)
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=dt_timezone.utc)
        return dt.astimezone(dt_timezone.utc)
    except ValueError:
        return None


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def _mask_impact_as_of(imp: EventImpact, pub_utc: datetime, as_of_utc: datetime | None) -> dict:
    def _val(attr: str, hours: int) -> float | None:
        raw_v = getattr(imp, attr, None)
        if raw_v is None:
            return None
        if as_of_utc is not None and (pub_utc + timedelta(hours=hours)) > as_of_utc:
            return None
        return float(raw_v)

    mfe = float(imp.mfe_72h_pct) if imp.mfe_72h_pct is not None else None
    mae = float(imp.mae_72h_pct) if imp.mae_72h_pct is not None else None
    if as_of_utc is not None and (pub_utc + timedelta(hours=72)) > as_of_utc:
        mfe = None
        mae = None

    return {
        'asset': imp.asset,
        'is_global_proxy': bool(imp.is_global_proxy),
        'entry_price': imp.entry_price,
        'ret_4h_pct': _val('ret_4h_pct', 4),
        'ret_24h_pct': _val('ret_24h_pct', 24),
        'ret_72h_pct': _val('ret_72h_pct', 72),
        'ret_7d_pct': _val('ret_7d_pct', 168),
        'mfe_72h_pct': mfe,
        'mae_72h_pct': mae,
        'regime_at_event': imp.regime_at_event or '',
    }


def _resolve_chart_pair(asset: str) -> TradingPair | None:
    target = 'BTC' if (not asset or asset.upper() == 'GLOBAL') else asset.upper()
    return (
        TradingPair.objects.filter(base_asset__iexact=target)
        .annotate(c_cnt=Count('candles'))
        .order_by('-c_cnt', '-is_active', 'id')
        .first()
    )


def build_timeline_payload(
    *,
    granularity: str = 'month',
    year: int | None = None,
    month: int | None = None,
    day: int | None = None,
    asset: str = '',
    source_id: str = '',
    topic: str = '',
    sentiment: str = '',
    as_of: str | None = None,
    similar_to_cluster_id: int | None = None,
    limit: int = 40,
) -> dict:
    gran = granularity if granularity in ('year', 'month', 'day') else 'month'
    as_of_utc = parse_as_of_param(as_of)
    eff_limit = max(1, min(int(limit or 40), 120))
    asset_up = str(asset or '').strip().upper()

    if similar_to_cluster_id:
        ref_cluster = NarrativeCluster.objects.filter(id=similar_to_cluster_id).first()
        if ref_cluster is not None:
            topic = ref_cluster.topic
            if not sentiment and ref_cluster.direction in ('BULLISH', 'BEARISH'):
                sentiment = ref_cluster.direction

    ev_qs = TimelineEvent.objects.all()
    if as_of_utc is not None:
        ev_qs = ev_qs.filter(published_at__lte=as_of_utc)
    if source_id:
        ev_qs = ev_qs.filter(source_id=source_id)
    if topic:
        ev_qs = ev_qs.filter(topic=topic)
    if sentiment:
        ev_qs = ev_qs.filter(sentiment=sentiment.upper())
    if asset_up and asset_up != 'ALL':
        ev_qs = ev_qs.filter(
            Q(claims__asset=asset_up) | Q(cluster__primary_asset=asset_up)
        ).distinct()

    if year is not None:
        ev_qs = ev_qs.filter(published_at__year=year)
    if month is not None:
        ev_qs = ev_qs.filter(published_at__month=month)
    if day is not None:
        ev_qs = ev_qs.filter(published_at__day=day)

    # 1. SQL Buckets aggregation (Year -> Month -> Day)
    trunc_fn = {
        'year': TruncYear('published_at'),
        'month': TruncMonth('published_at'),
        'day': TruncDay('published_at'),
    }[gran]

    bucket_rows = list(
        ev_qs.annotate(bucket_dt=trunc_fn)
        .values('bucket_dt')
        .annotate(
            event_count=Count('id', distinct=True),
            cluster_count=Count('cluster_id', distinct=True),
            bullish_count=Count('id', filter=Q(sentiment='BULLISH'), distinct=True),
            bearish_count=Count('id', filter=Q(sentiment='BEARISH'), distinct=True),
        )
        .order_by('-bucket_dt')[:36]
    )

    impact_asset = 'BTC' if (not asset_up or asset_up in ('ALL', 'GLOBAL')) else asset_up
    buckets: list[dict] = []
    for row in bucket_rows:
        bdt = row['bucket_dt']
        if bdt is None:
            continue
        bdt_utc = _to_utc(bdt)
        if gran == 'year':
            b_label = str(bdt_utc.year)
            b_key = b_label
            b_qs = ev_qs.filter(published_at__year=bdt_utc.year)
        elif gran == 'month':
            b_label = bdt_utc.strftime('%Y-%m')
            b_key = b_label
            b_qs = ev_qs.filter(published_at__year=bdt_utc.year, published_at__month=bdt_utc.month)
        else:
            b_label = bdt_utc.strftime('%Y-%m-%d')
            b_key = b_label
            b_qs = ev_qs.filter(
                published_at__year=bdt_utc.year,
                published_at__month=bdt_utc.month,
                published_at__day=bdt_utc.day,
            )

        top_topic_row = b_qs.values('topic').annotate(cnt=Count('id')).order_by('-cnt').first()
        rets = []
        for ev_id, pub_at, r7 in EventImpact.objects.filter(
            event__in=b_qs, asset=impact_asset, ret_7d_pct__isnull=False
        ).values_list('event_id', 'event__published_at', 'ret_7d_pct'):
            if as_of_utc is not None and (_to_utc(pub_at) + timedelta(days=7)) > as_of_utc:
                continue
            rets.append(float(r7))

        buckets.append({
            'key': b_key,
            'label': b_label,
            'year': bdt_utc.year,
            'month': bdt_utc.month if gran in ('month', 'day') else None,
            'day': bdt_utc.day if gran == 'day' else None,
            'event_count': int(row['event_count'] or 0),
            'cluster_count': int(row['cluster_count'] or 0),
            'bullish_count': int(row['bullish_count'] or 0),
            'bearish_count': int(row['bearish_count'] or 0),
            'top_topic': top_topic_row['topic'] if top_topic_row else 'other',
            'median_ret_7d_pct': round(statistics.median(rets), 2) if rets else None,
        })

    # 2. Clusters + nested Events + Claims + Impacts
    events_page = list(
        ev_qs.select_related('cluster')
        .prefetch_related('claims', 'impacts')
        .order_by('-published_at', '-importance')[: eff_limit * 3]
    )

    clusters_map: dict[str, dict] = {}
    for ev in events_page:
        pub_utc = _to_utc(ev.published_at)
        cid_key = f"c:{ev.cluster_id}" if ev.cluster_id else f"e:{ev.id}"
        c_obj = ev.cluster
        if cid_key not in clusters_map:
            if len(clusters_map) >= eff_limit:
                continue
            clusters_map[cid_key] = {
                'cluster_id': ev.cluster_id,
                'canonical_title': c_obj.canonical_title if c_obj else ev.title,
                'topic': c_obj.topic if c_obj else ev.topic,
                'primary_asset': c_obj.primary_asset if c_obj else ((ev.assets_json or ['GLOBAL'])[0]),
                'direction': c_obj.direction if c_obj else ev.sentiment,
                'importance': int(c_obj.importance if c_obj else ev.importance),
                'event_count': int(c_obj.event_count if c_obj else 1),
                'source_count': int(c_obj.source_count if c_obj else 1),
                'first_seen_at': (c_obj.first_seen_at.isoformat() if c_obj else pub_utc.isoformat()),
                'last_seen_at': (c_obj.last_seen_at.isoformat() if c_obj else pub_utc.isoformat()),
                'summary': (c_obj.summary if c_obj else ev.summary) or '',
                'events': [],
            }

        claims_out = [
            {
                'asset': cl.asset,
                'stance': cl.stance,
                'claim_type': cl.claim_type,
                'confidence': round(float(cl.confidence), 2),
                'entry_zone_usd': cl.entry_zone_usd,
                'target_price_usd': cl.target_price_usd,
                'invalidation_price_usd': cl.invalidation_price_usd,
                'horizon_hours': cl.horizon_hours,
                'quote': cl.quote,
            }
            for cl in ev.claims.all()
        ]
        impacts_out = [
            _mask_impact_as_of(imp, pub_utc, as_of_utc)
            for imp in ev.impacts.all()
        ]

        ev_dict = {
            'id': ev.id,
            'external_key': ev.external_key,
            'source_id': ev.source_id,
            'source_kind': ev.source_kind,
            'source_label': ev.source_label,
            'url': ev.url,
            'title': ev.title,
            'summary': ev.summary,
            'published_at': pub_utc.isoformat(),
            'date_precision': ev.date_precision,
            'topic': ev.topic,
            'sentiment': ev.sentiment,
            'sentiment_score': round(float(ev.sentiment_score), 3),
            'novelty_score': round(float(ev.novelty_score), 3),
            'importance': int(ev.importance),
            'horizon_tag': ev.horizon_tag,
            'assets': ev.assets_json or [],
            'extractor_mode': ev.extractor_mode,
            'extractor_model': ev.extractor_model,
            'claims': claims_out,
            'impacts': impacts_out,
        }
        clusters_map[cid_key]['events'].append(ev_dict)

    # 2b. Full-history chart markers distributed across ALL dates (not starved by newest day)
    marker_rows = list(
        ev_qs.order_by('-importance', '-published_at').values_list(
            'id', 'cluster_id', 'published_at', 'title', 'sentiment', 'importance', 'source_label', 'topic'
        )[:2500]
    )
    is_hourly_zoom = (day is not None or gran == 'day')
    bucket_counts: dict[str, int] = {}
    markers_by_bucket: dict[str, dict] = {}
    for ev_id, cl_id, pub_at, title, sent, imp_v, src_lbl, top_v in marker_rows:
        pub_utc = _to_utc(pub_at)
        b_key = pub_utc.strftime('%Y-%m-%d %H') if is_hourly_zoom else pub_utc.strftime('%Y-%m-%d')
        bucket_counts[b_key] = bucket_counts.get(b_key, 0) + 1
        if b_key not in markers_by_bucket:
            markers_by_bucket[b_key] = {
                'event_id': ev_id,
                'cluster_key': f"c:{cl_id}" if cl_id else f"e:{ev_id}",
                'time': int(pub_utc.timestamp()),
                'published_at': pub_utc.isoformat(),
                'title': (title or '')[:90],
                'sentiment': sent,
                'importance': int(imp_v or 1),
                'source_label': src_lbl or '',
                'topic': top_v or 'other',
                '_b_key': b_key,
            }
    markers: list[dict] = []
    for b_key, m_obj in markers_by_bucket.items():
        m_obj['day_count'] = bucket_counts.get(b_key, 1)
        m_obj.pop('_b_key', None)
        markers.append(m_obj)

    # 3. Chart series strictly <= as_of (full multi-year 1d history up to 6000 bars / ~16y, or 500 1h bars when zoomed to day)
    chart_series: list[dict] = []
    chart_pair = _resolve_chart_pair(asset_up)
    if chart_pair is not None:
        tf = '1h' if is_hourly_zoom else '1d'
        c_qs = Candle.objects.filter(pair=chart_pair, timeframe=tf)
        if as_of_utc is not None:
            c_qs = c_qs.filter(timestamp__lte=as_of_utc)
        if year is not None and month is not None and day is not None:
            start_d = datetime(year, month, day, tzinfo=dt_timezone.utc) - timedelta(days=3)
            end_d = datetime(year, month, day, 23, 59, 59, tzinfo=dt_timezone.utc) + timedelta(days=7)
            if as_of_utc is not None and end_d > as_of_utc:
                end_d = as_of_utc
            c_qs = c_qs.filter(timestamp__gte=start_d, timestamp__lte=end_d)
        elif year is not None:
            start_y = datetime(year, month or 1, 1, tzinfo=dt_timezone.utc) - timedelta(days=7)
            c_qs = c_qs.filter(timestamp__gte=start_y)
        candle_cap = 500 if tf == '1h' else 6000
        rows = list(c_qs.order_by('-timestamp').values_list('timestamp', 'close')[:candle_cap])
        rows.reverse()
        chart_series = [
            {'time': int(_to_utc(ts).timestamp()), 'close': float(cl)}
            for ts, cl in rows
            if cl is not None
        ]

    # Available filter values
    all_sources = list(
        TimelineEvent.objects.values('source_id', 'source_label').distinct().order_by('source_label')[:40]
    )
    available_years = sorted(
        {dt.year for dt in TimelineEvent.objects.dates('published_at', 'year')},
        reverse=True,
    )
    pair_assets = list(TradingPair.objects.filter(is_active=True).values_list('base_asset', flat=True).distinct())
    claim_assets = list(AssetClaim.objects.values_list('asset', flat=True).distinct())
    priority = ['BTC', 'ETH', 'SOL', 'XRP', 'BNB', 'DOGE', 'ADA', 'TON', 'AVAX', 'LINK']
    merged_assets = {str(a).upper() for a in (*pair_assets, *claim_assets) if a and str(a).upper() != 'GLOBAL'}
    available_assets = [a for a in priority if a in merged_assets] + sorted(merged_assets - set(priority)) + ['GLOBAL']

    return {
        'granularity': gran,
        'as_of': as_of_utc.isoformat() if as_of_utc else None,
        'chart_asset': chart_pair.base_asset if chart_pair else impact_asset,
        'buckets': buckets,
        'clusters': list(clusters_map.values()),
        'chart_series': chart_series,
        'markers': sorted(markers, key=lambda m: m['time']),
        'available_years': available_years,
        'available_sources': all_sources,
        'available_assets': available_assets,
        'total_events': ev_qs.count(),
    }


def build_intelligence_payload(*, asset: str = 'BTC', as_of: str | None = None) -> dict:
    asset_up = str(asset or 'BTC').strip().upper()
    as_of_utc = parse_as_of_param(as_of)

    if as_of_utc is not None:
        cred_rows = SourceCredibilityService.compute_as_of(as_of_utc, asset_scope=asset_up, horizon_hours=72)
        div_row = DivergenceService.compute_for_asset(asset_up, as_of=as_of_utc, save=False)
        div_list = [div_row]
        cascade_mode = 'unavailable_historical'
        cascade_edges: list[dict] = []
        scenario_cone = MacroAnalogService.build_scenario_cone(asset_up, as_of=as_of_utc, multi_factor=True)
    else:
        cred_qs = SourceCredibility.objects.filter(regime='ALL', horizon_hours=72).order_by(
            '-effective_weight', '-sample_size'
        )
        seen_src: dict[str, dict] = {}
        for c in cred_qs:
            if c.asset_scope not in (asset_up, 'ALL'):
                continue
            if c.source_id not in seen_src or c.asset_scope == asset_up:
                seen_src[c.source_id] = {
                    'source_id': c.source_id,
                    'source_label': c.source_label,
                    'asset_scope': c.asset_scope,
                    'horizon_hours': c.horizon_hours,
                    'sample_size': c.sample_size,
                    'win_rate_pct': c.win_rate_pct,
                    'base_rate_pct': c.base_rate_pct,
                    'skill_lift_pp': c.skill_lift_pp,
                    'avg_call_return_pct': c.avg_call_return_pct,
                    'effective_weight': c.effective_weight,
                    'contrarian_flag': c.contrarian_flag,
                }
        cred_rows = sorted(seen_src.values(), key=lambda x: (x['effective_weight'], x['sample_size']), reverse=True)

        latest_snaps: dict[str, dict] = {}
        for d in DivergenceSnapshot.objects.order_by('-computed_at')[:60]:
            if d.asset not in latest_snaps:
                latest_snaps[d.asset] = {
                    'asset': d.asset,
                    'computed_at': d.computed_at.isoformat(),
                    'narrative_score': d.narrative_score,
                    'derivatives_score': d.derivatives_score,
                    'macro_score': d.macro_score,
                    'divergence_index': d.divergence_index,
                    'pattern_code': d.pattern_code,
                    'details': d.details_json or {},
                }
        div_list = list(latest_snaps.values())
        cascade_mode = 'live'
        cascade_edges = [
            {
                'leader_key': e.leader_key,
                'follower_asset': e.follower_asset,
                'lag_hours': e.lag_hours,
                'sample_size': e.sample_size,
                'beta_coef': e.beta_coef,
                'hit_rate_pct': e.hit_rate_pct,
                'median_follower_move_pct': e.median_follower_move_pct,
            }
            for e in CascadeEdge.objects.order_by('leader_key', 'follower_asset', 'lag_hours')[:80]
        ]
        scenario_cone = MacroAnalogService.build_scenario_cone(asset_up, multi_factor=True)

    return {
        'asset': asset_up,
        'as_of': as_of_utc.isoformat() if as_of_utc else None,
        'credibility': cred_rows,
        'divergences': div_list,
        'cascade_mode': cascade_mode,
        'cascade_edges': cascade_edges,
        'scenario_cone': scenario_cone,
    }
