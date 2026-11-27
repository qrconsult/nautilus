"""Кластеризация повторяющихся рыночных сюжетов и расчёт decay-веса новизны."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.decision.models import NarrativeCluster, TimelineEvent

_TOKEN_RE = re.compile(r'[a-zа-яё0-9]{3,}', re.IGNORECASE)
_STOPWORDS = frozenset({
    'для', 'или', 'при', 'под', 'над', 'что', 'как', 'это', 'все', 'всё', 'уже',
    'еще', 'ещё', 'без', 'про', 'после', 'через', 'рынок', 'рынка', 'рынке',
    'крипто', 'crypto', 'the', 'and', 'for', 'with', 'from', 'that', 'this',
    'into', 'about', 'after', 'over', 'amid', 'news', 'video', 'обзор',
})


def _normalized_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall((text or '').lower()):
        if raw in _STOPWORDS:
            continue
        # Лёгкая нормализация окончаний для RU/EN токенов
        stem = raw[:6] if len(raw) > 6 else raw
        tokens.add(stem)
    return tokens


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    union = len(a | b)
    return inter / union if union else 0.0


def _dominant_direction(sentiments: list[str]) -> str:
    bull = sum(1 for s in sentiments if s == 'BULLISH')
    bear = sum(1 for s in sentiments if s == 'BEARISH')
    if bull > 0 and bear > 0 and abs(bull - bear) <= max(1, (bull + bear) // 4):
        return 'MIXED'
    if bull > bear:
        return 'BULLISH'
    if bear > bull:
        return 'BEARISH'
    return 'NEUTRAL'


def _primary_asset_for_event(ev: TimelineEvent) -> str:
    assets = [str(a).upper() for a in (ev.assets_json or []) if a]
    for a in assets:
        if a != 'GLOBAL':
            return a[:16]
    return 'GLOBAL'


class NarrativeClusteringService:
    """Группирует TimelineEvent в NarrativeCluster и присваивает novelty_score = 1/sqrt(rank)."""

    WINDOW_BEFORE = timedelta(hours=36)
    WINDOW_AFTER = timedelta(hours=12)
    JACCARD_THRESHOLD = 0.38

    @classmethod
    def cluster_recent(cls, lookback_days: int = 45, limit: int = 600) -> dict:
        cutoff = timezone.now() - timedelta(days=max(1, int(lookback_days or 45)))
        pending = list(
            TimelineEvent.objects.filter(cluster__isnull=True, published_at__gte=cutoff)
            .order_by('published_at', 'id')[:limit]
        )
        if not pending:
            return {'clustered': 0, 'clusters_touched': 0}

        min_pub = pending[0].published_at - cls.WINDOW_BEFORE
        max_pub = pending[-1].published_at + cls.WINDOW_AFTER
        existing_clusters = list(
            NarrativeCluster.objects.filter(
                last_seen_at__gte=min_pub,
                first_seen_at__lte=max_pub,
            ).prefetch_related('events')
        )

        # Предвычисляем токены и метаданные для активных кластеров
        cluster_meta: list[dict] = []
        for c in existing_clusters:
            c_events = list(c.events.all())
            c_assets = set()
            c_urls = set()
            c_tokens = _normalized_tokens(f"{c.canonical_title} {c.summary}")
            for ce in c_events:
                c_assets.update(str(a).upper() for a in (ce.assets_json or []))
                if ce.url:
                    c_urls.add(ce.url.strip())
                c_tokens |= _normalized_tokens(ce.title)
            if not c_assets:
                c_assets.add(c.primary_asset.upper())
            cluster_meta.append({
                'cluster': c,
                'assets': c_assets,
                'urls': c_urls,
                'tokens': c_tokens,
            })

        touched_ids: set[int] = set()
        clustered_count = 0

        with transaction.atomic():
            for ev in pending:
                ev_assets = {str(a).upper() for a in (ev.assets_json or []) if a} or {'GLOBAL'}
                ev_tokens = _normalized_tokens(f"{ev.title} {ev.summary}")
                ev_url = (ev.url or '').strip()

                best_entry = None
                best_sim = 0.0

                for entry in cluster_meta:
                    c = entry['cluster']
                    if c.topic != ev.topic:
                        continue
                    if ev.published_at < (c.first_seen_at - cls.WINDOW_BEFORE):
                        continue
                    if ev.published_at > (c.last_seen_at + cls.WINDOW_AFTER):
                        continue
                    if not (ev_assets & entry['assets']) and c.primary_asset not in ev_assets:
                        continue

                    if ev_url and ev_url in entry['urls']:
                        best_entry = entry
                        best_sim = 1.0
                        break
                    sim = _jaccard(ev_tokens, entry['tokens'])
                    if sim >= cls.JACCARD_THRESHOLD and sim > best_sim:
                        best_sim = sim
                        best_entry = entry

                if best_entry is None:
                    prim = _primary_asset_for_event(ev)
                    key_raw = f"{ev.topic}:{prim}:{ev.published_at.date().isoformat()}:{ev.external_key}"
                    c_key = hashlib.sha256(key_raw.encode('utf-8')).hexdigest()[:40]
                    cluster = NarrativeCluster.objects.create(
                        cluster_key=c_key,
                        canonical_title=ev.title[:300],
                        topic=ev.topic,
                        primary_asset=prim,
                        direction=ev.sentiment,
                        importance=ev.importance,
                        event_count=1,
                        source_count=1,
                        first_seen_at=ev.published_at,
                        last_seen_at=ev.published_at,
                        summary=(ev.summary or ev.title)[:1000],
                    )
                    best_entry = {
                        'cluster': cluster,
                        'assets': set(ev_assets),
                        'urls': {ev_url} if ev_url else set(),
                        'tokens': set(ev_tokens),
                    }
                    cluster_meta.append(best_entry)
                else:
                    cluster = best_entry['cluster']
                    best_entry['assets'] |= ev_assets
                    if ev_url:
                        best_entry['urls'].add(ev_url)
                    best_entry['tokens'] |= ev_tokens

                ev.cluster = cluster
                ev.save(update_fields=['cluster'])
                touched_ids.add(cluster.id)
                clustered_count += 1

            for cid in touched_ids:
                cls.refresh_cluster_metrics(cid)

        return {'clustered': clustered_count, 'clusters_touched': len(touched_ids)}

    @classmethod
    def refresh_cluster_metrics(cls, cluster_id: int) -> None:
        cluster = NarrativeCluster.objects.filter(id=cluster_id).first()
        if cluster is None:
            return
        events = list(cluster.events.order_by('published_at', 'id'))
        if not events:
            return
        for rank, ev in enumerate(events, start=1):
            nov = round(1.0 / math.sqrt(rank), 4)
            if abs((ev.novelty_score or 0.0) - nov) > 1e-4:
                ev.novelty_score = nov
                ev.save(update_fields=['novelty_score'])

        cluster.event_count = len(events)
        cluster.source_count = len({ev.source_id for ev in events if ev.source_id}) or 1
        cluster.first_seen_at = events[0].published_at
        cluster.last_seen_at = events[-1].published_at
        cluster.direction = _dominant_direction([ev.sentiment for ev in events])
        cluster.importance = max(int(ev.importance or 1) for ev in events)
        if not cluster.canonical_title:
            cluster.canonical_title = events[0].title[:300]
        if not cluster.summary:
            cluster.summary = (events[0].summary or events[0].title)[:1000]
        cluster.save(
            update_fields=[
                'event_count',
                'source_count',
                'first_seen_at',
                'last_seen_at',
                'direction',
                'importance',
                'canonical_title',
                'summary',
            ]
        )
