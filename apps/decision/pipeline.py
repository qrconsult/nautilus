"""Фоновый менеджер задач базы знаний и единый постобработчик после синхронизации."""

from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

from apps.decision.clustering import NarrativeClusteringService
from apps.decision.event_extractor import EventExtractionService, LLMExtractorClient
from apps.decision.event_impact import EventImpactService
from apps.decision.models import KnowledgeSyncJob
from apps.decision.sources import KnowledgeSourcesService
from apps.decision.vector_store import index_rag_documents

logger = logging.getLogger(__name__)


def _humanize_llm_error(text: str) -> str:
    """Переводит типовые ответы провайдера в понятное пользователю объяснение."""
    raw = str(text or '')
    low = raw.lower()
    if 'free usage limit' in low or 'usage limit reached' in low:
        return (
            'исчерпан лимит бесплатной модели. Выберите другую модель в настройках '
            'ИИ-советника или подключите платного провайдера.'
        )
    if ('insufficient' in low and 'balance' in low) or 'not enough' in low:
        return 'на счёте провайдера недостаточно средств для этой модели.'
    if 'unknown model' in low or 'not supported' in low or 'not configured' in low:
        return 'выбранная модель недоступна у провайдера. Проверьте название модели в настройках советника.'
    if 'timed out' in low or 'timeout' in low:
        return 'провайдер не ответил вовремя. Попробуйте повторить позже.'
    if 'unauthorized' in low or '401' in low or 'invalid api key' in low:
        return 'провайдер отклонил ключ доступа. Проверьте ключ в настройках советника.'
    return raw[:300]


def run_knowledge_post_sync_pipeline(
    *,
    source_kinds: tuple[str, ...] | None = None,
    use_llm: bool | None = None,
    upgrade_to_llm: bool = False,
    batch_size: int = 30,
    include_wave2: bool = True,
    skip_rag_index: bool = False,
    progress_cb=None,
    since=None,
    until=None,
    external_keys: list[str] | None = None,
    source_ids: list[str] | None = None,
    newest_first: bool = False,
) -> dict:
    """Единый идемпотентный хвостовой конвейер: RAG -> Extract -> Cluster -> Impact -> Wave 2."""
    rag_res: dict = {}
    if not skip_rag_index:
        if progress_cb:
            progress_cb('indexing_rag', 55, 0, 0)
        rag_res = index_rag_documents() or {}

    if progress_cb:
        progress_cb('extracting_events', 68, 0, 0)

    _last_pct = {'value': 68}

    def _extract_progress(done: int, total: int) -> None:
        """Живой прогресс извлечения: 68% → 79% по мере обработки событий."""
        if not progress_cb:
            return
        total = max(1, int(total or 1))
        pct = 68 + int(11 * min(done, total) / total)
        # Пишем в базу только при смене процента, чтобы не создавать лишних
        # блокировок SQLite на каждом событии.
        if pct == _last_pct['value']:
            return
        _last_pct['value'] = pct
        progress_cb('extracting_events', pct, done, total)

    extract_res = EventExtractionService.extract_pending(
        source_kinds=source_kinds,
        use_llm=use_llm,
        upgrade_to_llm=upgrade_to_llm,
        batch_size=batch_size,
        since=since,
        until=until,
        external_keys=external_keys,
        source_ids=source_ids,
        newest_first=newest_first,
        progress_cb=_extract_progress,
    )

    if progress_cb:
        progress_cb('clustering', 80, 0, 0)
    cluster_res = NarrativeClusteringService.cluster_recent()

    if progress_cb:
        progress_cb('scoring_impacts', 88, 0, 0)
    impact_res = EventImpactService.backfill_pending()

    wave2_res: dict = {}
    if include_wave2:
        try:
            from apps.decision.credibility import SourceCredibilityService
            wave2_res['credibility'] = SourceCredibilityService.recompute()
        except Exception as exc:
            logger.warning("Wave2 credibility recompute skipped/failed: %s", exc)
        try:
            from apps.decision.divergence import DivergenceService
            wave2_res['divergence'] = DivergenceService.recompute()
        except Exception as exc:
            logger.warning("Wave2 divergence recompute skipped/failed: %s", exc)
        try:
            from apps.decision.cascade import CascadeService
            wave2_res['cascade'] = CascadeService.recompute_if_stale()
        except Exception as exc:
            logger.warning("Wave2 cascade recompute skipped/failed: %s", exc)

    if progress_cb:
        progress_cb('done', 100, 0, 0)

    return {
        'rag': rag_res,
        'extraction': extract_res,
        'clustering': cluster_res,
        'impacts': impact_res,
        'wave2': wave2_res,
    }


def _jobs_conflict(active: KnowledgeSyncJob, kind: str, source_id: str) -> bool:
    if active.kind == kind and (active.source_id or '') == (source_id or ''):
        return True
    if 'all' in (active.kind, kind):
        return True
    yt_kinds = ('youtube', 'youtube_backfill')
    if active.kind in yt_kinds and kind in yt_kinds:
        if not active.source_id or not source_id or active.source_id == source_id:
            return True
    if active.kind in yt_kinds and not active.source_id and source_id.startswith('yt_'):
        return True
    if kind in yt_kinds and not source_id and (active.source_id or '').startswith('yt_'):
        return True
    if active.kind == 'rss' and not active.source_id and source_id.startswith('rss_'):
        return True
    if kind == 'rss' and not source_id and (active.source_id or '').startswith('rss_'):
        return True
    return False


class KnowledgeJobManager:
    """Single-flight постановка фоновых задач синхронизации и переразбора знаний."""

    STALE_AFTER_MINUTES = 30

    @classmethod
    def reap_stale(cls, user_id: int | None = None) -> int:
        """Пометить брошенные задачи как FAILED и вернуть их количество.

        Задача, чей поток умер вместе с процессом, остаётся в статусе RUNNING
        навсегда: страница продолжает опрашивать её каждые пару секунд и
        показывает «выполняется». Поэтому чистим при постановке новой задачи.
        GET-запросы статуса больше не вызывают reap_stale.

        `user_id` ограничивает чистку задачами конкретного пользователя.
        `None` означает доверенного вызывающего (глобальная чистка),
        например фоновый воркер или staff.
        """
        qs = KnowledgeSyncJob.objects.filter(status__in=('QUEUED', 'RUNNING'))
        if user_id is not None:
            qs = qs.filter(created_by_id=user_id)
        cutoff = timezone.now() - timedelta(minutes=cls.STALE_AFTER_MINUTES)
        stale_ids = [
            job.id
            for job in qs
            if (job.updated_at or job.started_at or cutoff) < cutoff
        ]
        if not stale_ids:
            return 0
        return KnowledgeSyncJob.objects.filter(id__in=stale_ids).update(
            status='FAILED',
            stage='stale',
            error_text='Задача признана брошенной: нет прогресса более 30 минут.',
            finished_at=timezone.now(),
        )

    @classmethod
    def serialize_job(cls, job: KnowledgeSyncJob) -> dict:
        return {
            'id': str(job.id),
            'kind': job.kind,
            'source_id': job.source_id or '',
            'status': job.status,
            'stage': job.stage,
            'progress_pct': int(job.progress_pct or 0),
            'processed_items': int(job.processed_items or 0),
            'total_items': int(job.total_items or 0),
            'summary': job.summary_json or {},
            'error_text': job.error_text or '',
            'started_at': job.started_at.isoformat() if job.started_at else None,
            'updated_at': job.updated_at.isoformat() if job.updated_at else None,
            'finished_at': job.finished_at.isoformat() if job.finished_at else None,
            'extractor': LLMExtractorClient.status_summary(),
        }

    @classmethod
    def list_recent(cls, limit: int = 5, user_id: int | None = None) -> list[dict]:
        qs = KnowledgeSyncJob.objects.order_by('-started_at')
        if user_id is not None:
            qs = qs.filter(created_by_id=user_id)
        return [
            cls.serialize_job(j)
            for j in qs[:limit]
        ]

    @classmethod
    def enqueue_or_reuse(
        cls,
        *,
        kind: str,
        source_id: str = '',
        user_id: int | None = None,
        sync: bool = False,
        days: int | None = None,
        limit: int | None = None,
        batch_size: int = 30,
        event_keys: list[str] | None = None,
        video_ids: list[str] | None = None,
    ) -> tuple[KnowledgeSyncJob, bool]:
        cls.reap_stale(user_id=user_id)
        active_qs = KnowledgeSyncJob.objects.filter(
            status__in=('QUEUED', 'RUNNING'),
        )
        if user_id is not None:
            # Пользователь видит только свои активные задачи: не reap'ит
            # и не переиспользует чужие активные jobs.
            active_qs = active_qs.filter(created_by_id=user_id)
        fresh_jobs = list(active_qs.order_by('-started_at'))

        for active in fresh_jobs:
            if _jobs_conflict(active, kind, source_id):
                return active, True

        job = KnowledgeSyncJob.objects.create(
            kind=kind,
            source_id=source_id[:64],
            status='QUEUED',
            stage='queued',
            progress_pct=0,
            created_by_id=user_id,
        )

        if sync:
            cls._execute_job(job.id, days=days, limit=limit, batch_size=batch_size,
                             event_keys=event_keys, video_ids=video_ids)
            job.refresh_from_db()
            return job, False

        t = threading.Thread(
            target=cls._execute_job_safe,
            args=(job.id,),
            kwargs={'days': days, 'limit': limit, 'batch_size': batch_size,
                    'event_keys': event_keys, 'video_ids': video_ids},
            name=f"nautilus-kn-{kind}-{str(job.id)[:8]}",
            daemon=True,
        )
        t.start()
        return job, False

    @classmethod
    def _execute_job_safe(cls, job_id, **kwargs) -> None:
        try:
            cls._execute_job(job_id, **kwargs)
        finally:
            close_old_connections()

    @classmethod
    def _execute_job(
        cls,
        job_id,
        *,
        days: int | None = None,
        limit: int | None = None,
        batch_size: int = 30,
        event_keys: list[str] | None = None,
        video_ids: list[str] | None = None,
    ) -> None:
        job = KnowledgeSyncJob.objects.filter(id=job_id).first()
        if job is None:
            return

        def _update(stage: str, pct: int, processed: int = 0, total: int = 0) -> None:
            KnowledgeSyncJob.objects.filter(id=job_id).update(
                stage=stage,
                progress_pct=max(0, min(100, int(pct))),
                processed_items=max(0, int(processed)),
                total_items=max(0, int(total)),
                updated_at=timezone.now(),
            )

        KnowledgeSyncJob.objects.filter(id=job_id).update(
            status='RUNNING',
            stage='starting',
            progress_pct=5,
            updated_at=timezone.now(),
        )

        try:
            sync_res: dict = {'synced': [], 'errors': []}
            if job.kind == 'extract_llm':
                _update('extracting_events', 25, 0, batch_size)
                # Ensure config is valid
                LLMExtractorClient.resolve_runtime_config(force_llm=True)
                src_ids = [job.source_id] if job.source_id else None
                since_dt = (
                    timezone.now() - timedelta(days=int(days))
                    if days and int(days) > 0 else None
                )
                pipe_res = run_knowledge_post_sync_pipeline(
                    source_kinds=('youtube', 'rss'),
                    use_llm=True,
                    upgrade_to_llm=True,
                    batch_size=batch_size,
                    progress_cb=_update,
                    since=since_dt,
                    external_keys=event_keys or None,
                    source_ids=src_ids,
                    newest_first=True,
                )
                # Если LLM не смог обработать ни одного события (например, исчерпан
                # лимит модели), задача не должна выглядеть успешной.
                ext_res = (pipe_res or {}).get('extraction') or {}
                if not ext_res.get('llm_used') and ext_res.get('errors'):
                    first_err = str(ext_res.get('fatal_llm_error') or ext_res['errors'][0])
                    # Ключ события в тексте ошибки не нужен пользователю.
                    if ':' in first_err:
                        head, _, tail = first_err.partition(':')
                        if head.startswith(('yt', 'rss', 'geo', 'macro')):
                            first_err = tail.strip() or first_err
                    raise RuntimeError(
                        'LLM-переразбор не выполнен: ' + _humanize_llm_error(first_err)
                    )
            elif job.kind == 'fundamentals':
                from apps.decision.clustering import NarrativeClusteringService
                from apps.decision.event_extractor import EventExtractionService
                from apps.decision.event_impact import EventImpactService
                from apps.decision.vector_store import index_rag_documents
                from apps.market_data.fundamentals_ingestion import FundamentalIngestionService

                _update('fetching_fundamentals', 15, 0, 4)
                raw_sync = FundamentalIngestionService.sync_all(backfill_days=30, include_daily=True)
                _update('indexing_rag', 55, 1, 4)
                rag_res = index_rag_documents()
                try:
                    _update('extracting_events', 75, 2, 4)
                    EventExtractionService.extract_pending(source_kinds=('geo', 'macro'), use_llm=False)
                    _update('clustering', 85, 3, 4)
                    NarrativeClusteringService.cluster_recent()
                    _update('scoring_impacts', 92, 4, 4)
                    EventImpactService.backfill_pending(limit=60)
                except Exception:
                    pass
                try:
                    from apps.execution.mvp_views import clear_knowledge_analog_cache

                    clear_knowledge_analog_cache()
                except Exception:
                    pass
                total_cnt = int((raw_sync or {}).get('total_count', 0) or 0)
                errs_dict = (raw_sync or {}).get('errors') or {}
                pipe_res = {
                    'sync': {'total_count': total_cnt, 'errors': errs_dict},
                    'rag_index': rag_res,
                }
                sync_res = {'synced': [], 'errors': list(errs_dict.values())}
            else:
                if job.source_id:
                    is_yt = job.kind in ('youtube', 'youtube_backfill') or job.source_id.startswith('yt_')
                    _update('fetching_youtube' if is_yt else 'fetching_rss', 15, 0, 1)
                    mode = 'backfill' if job.kind == 'youtube_backfill' else 'incremental'
                    res_one = KnowledgeSourcesService.sync_one(
                        job.source_id,
                        limit=limit or (150 if mode == 'backfill' else 25),
                        mode=mode,
                        days=days or (730 if mode == 'backfill' else 90),
                        progress_cb=lambda _ln, cnt: _update(
                            'fetching_youtube' if is_yt else 'fetching_rss',
                            min(50, 15 + cnt * 2),
                            cnt,
                            limit or (150 if mode == 'backfill' else 25),
                        ),
                        video_ids=video_ids,
                    )
                    sync_res = {'synced': [res_one], 'errors': []}
                else:
                    if job.kind == 'rss':
                        _update('fetching_rss', 15, 0, 8)
                        sync_res = KnowledgeSourcesService.sync_all(
                            kinds=('rss',),
                            limit=limit or 15,
                            # Прогресс во время долгой синхронизации: без него задача
                            # выглядит брошенной и её снимет reaper.
                            progress_cb=lambda _ln, cnt: _update(
                                'fetching_rss', min(50, 15 + cnt * 4), cnt, 8,
                            ),
                        )
                    elif job.kind == 'youtube':
                        _update('fetching_youtube', 15, 0, 2)
                        sync_res = KnowledgeSourcesService.sync_all(
                            kinds=('youtube',),
                            limit=limit or 25,
                            days=days or 90,
                            mode='incremental',
                            progress_cb=lambda _ln, cnt: _update(
                                'fetching_youtube', min(50, 15 + cnt * 15), cnt, 2,
                            ),
                        )
                    elif job.kind == 'youtube_backfill':
                        _update('fetching_youtube', 15, 0, 2)
                        sync_res = KnowledgeSourcesService.sync_all(
                            kinds=('youtube',),
                            limit=limit or 150,
                            days=days or 730,
                            mode='backfill',
                            progress_cb=lambda _ln, cnt: _update(
                                'fetching_youtube', min(50, 15 + cnt * 15), cnt, 2,
                            ),
                        )
                    else:  # all
                        _update('fetching_rss', 15, 0, 10)
                        rss_res = KnowledgeSourcesService.sync_all(
                            kinds=('rss',),
                            limit=limit or 15,
                            progress_cb=lambda _ln, cnt: _update(
                                'fetching_rss', min(35, 15 + cnt * 2), cnt, 10,
                            ),
                        )
                        _update('fetching_youtube', 35, len(rss_res.get('synced') or []), 10)
                        yt_res = KnowledgeSourcesService.sync_all(
                            kinds=('youtube',),
                            limit=limit or 25,
                            days=days or 90,
                            mode='incremental',
                            progress_cb=lambda _ln, cnt: _update(
                                'fetching_youtube', min(50, 35 + cnt * 7), cnt, 10,
                            ),
                        )
                        sync_res = {
                            'synced': [*(rss_res.get('synced') or []), *(yt_res.get('synced') or [])],
                            'errors': [*(rss_res.get('errors') or []), *(yt_res.get('errors') or [])],
                        }

                pipe_res = run_knowledge_post_sync_pipeline(
                    source_kinds=('youtube', 'rss', 'geo', 'macro'),
                    progress_cb=_update,
                )

            summary = {
                'synced': sync_res.get('synced') or [],
                'errors': sync_res.get('errors') or [],
                **pipe_res,
            }
            done_count = len(summary['synced'])
            if job.kind == 'fundamentals':
                done_count = int(((summary.get('sync') or {}).get('total_count')) or 0)
            KnowledgeSyncJob.objects.filter(id=job_id).update(
                status='DONE',
                stage='done',
                progress_pct=100,
                processed_items=done_count,
                total_items=done_count,
                summary_json=summary,
                error_text='',
                finished_at=timezone.now(),
                updated_at=timezone.now(),
            )
        except Exception as exc:
            logger.exception("KnowledgeSyncJob %s failed", job_id)
            KnowledgeSyncJob.objects.filter(id=job_id).update(
                status='FAILED',
                stage='failed',
                error_text=str(exc)[:1000],
                finished_at=timezone.now(),
                updated_at=timezone.now(),
            )
