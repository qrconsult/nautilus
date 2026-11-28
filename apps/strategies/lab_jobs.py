"""Очередь фоновых задач лаборатории: single-flight, stale-timeout и опрос статуса."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.utils import timezone

from apps.strategies.models import LabJob

logger = logging.getLogger(__name__)

KINDS = ('research_wf', 'carry_scan', 'arb_scan')
ACTIVE_STATUSES = ('QUEUED', 'RUNNING')
STALE_MINUTES = 30
_STALE_ERROR = 'Задача не обновлялась более 30 минут и признана устаревшей.'


def _hash_params(params: dict) -> str:
    payload = json.dumps(params or {}, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


class LabJobManager:
    """Постановка и выполнение задач лаборатории по образцу ``KnowledgeJobManager``."""

    @classmethod
    def serialize(cls, job: LabJob) -> dict:
        return {
            'id': str(job.id),
            'kind': job.kind,
            'status': job.status,
            'stage': job.stage,
            'progress_pct': int(job.progress_pct or 0),
            'result': job.result_json or {},
            'error_text': job.error_text or '',
            'started_at': job.started_at.isoformat() if job.started_at else None,
            'updated_at': job.updated_at.isoformat() if job.updated_at else None,
            'finished_at': job.finished_at.isoformat() if job.finished_at else None,
        }

    @classmethod
    def list_recent(cls, limit: int = 5, user_id: int | None = None) -> list[dict]:
        jobs = LabJob.objects.order_by('-started_at')
        if user_id is not None:
            jobs = jobs.filter(created_by_id=user_id)
        return [cls.serialize(job) for job in jobs[:limit]]

    @classmethod
    def enqueue_or_reuse(
        cls,
        *,
        kind: str,
        account,
        pair=None,
        params: dict,
        user_id: int | None = None,
        run_sync: bool = False,
    ) -> tuple[LabJob, bool]:
        """Вернуть активную задачу с теми же параметрами или поставить новую.

        Аккаунт обязан принадлежать ``user_id``: это авторитетная проверка для
        всех вызывающих сторон. Задачи без прогресса дольше 30 минут помечаются
        устаревшими и больше не блокируют постановку.
        """
        if kind not in KINDS:
            raise ValueError(f"Неизвестный тип задачи: {kind}")
        if user_id is None or getattr(account, 'user_id', None) != user_id:
            raise PermissionError("Аккаунт не принадлежит текущему пользователю.")
        if not isinstance(params, dict):
            raise ValueError("Параметры задачи должны быть объектом.")

        pair_id = pair.id if pair is not None else None
        params_hash = _hash_params(params)
        key = {
            'kind': kind,
            'account_id': account.id,
            'pair_id': pair_id,
            'params_hash': params_hash,
        }

        cutoff = timezone.now() - timedelta(minutes=STALE_MINUTES)
        LabJob.objects.filter(
            **key, status__in=ACTIVE_STATUSES, updated_at__lt=cutoff,
        ).update(
            status='FAILED',
            stage='stale',
            error_text=_STALE_ERROR,
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )

        active = LabJob.objects.filter(**key, status__in=ACTIVE_STATUSES).order_by('-started_at').first()
        if active is not None:
            return active, True

        job = LabJob.objects.create(
            kind=kind,
            account=account,
            pair=pair,
            params_hash=params_hash,
            params_json=params,
            status='QUEUED',
            stage='queued',
            progress_pct=0,
            created_by_id=user_id,
        )

        if run_sync:
            cls._execute_job(job.id)
            job.refresh_from_db()
            return job, False

        thread = threading.Thread(
            target=cls._execute_job_safe,
            args=(job.id,),
            name=f"nautilus-lab-{kind}-{str(job.id)[:8]}",
            daemon=True,
        )
        # Стартуем только после фиксации транзакции: иначе поток может не
        # увидеть только что созданную задачу (и заблокировать таблицу в тестах).
        transaction.on_commit(thread.start)
        return job, False

    @classmethod
    def _execute_job_safe(cls, job_id) -> None:
        try:
            cls._execute_job(job_id)
        finally:
            close_old_connections()

    @classmethod
    def _execute_job(cls, job_id) -> None:
        job = LabJob.objects.filter(id=job_id).first()
        if job is None:
            return

        LabJob.objects.filter(id=job_id).update(
            status='RUNNING',
            stage='validating',
            progress_pct=5,
            updated_at=timezone.now(),
        )
        try:
            result = cls._execute(job)
            LabJob.objects.filter(id=job_id).update(
                status='DONE',
                stage='done',
                progress_pct=100,
                result_json=result,
                error_text='',
                finished_at=timezone.now(),
                updated_at=timezone.now(),
            )
        except Exception as exc:
            logger.exception("LabJob %s failed", job_id)
            LabJob.objects.filter(id=job_id).update(
                status='FAILED',
                stage='failed',
                error_text=str(exc)[:1000],
                finished_at=timezone.now(),
                updated_at=timezone.now(),
            )

    @classmethod
    def _execute(cls, job: LabJob) -> dict:
        """Выполнить задачу по её типу."""
        if job.kind == 'carry_scan':
            return cls._execute_carry_scan(job)
        if not isinstance(job.params_json, dict):
            raise ValueError("Параметры задачи должны быть объектом.")
        return {'ok': True}

    @classmethod
    def _execute_carry_scan(cls, job: LabJob) -> dict:
        """Обновить CarrySnapshots аккаунта и вернуть короткий отчёт."""
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.carry import CarryAnalyzer

        settings = SystemGlobalSettings.get_settings()
        results = CarryAnalyzer.scan(
            job.account,
            min_net_apr_pct=float(settings.carry_min_net_apr_pct),
            save=True,
        )
        return {
            'ok': True,
            'rows': len(results),
            'actionable': sum(1 for row in results if row.get('is_actionable')),
        }
