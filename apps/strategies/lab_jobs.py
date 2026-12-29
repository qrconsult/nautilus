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

KINDS = ('research_wf', 'carry_scan', 'arb_scan', 'scheduler_once')
ACTIVE_STATUSES = ('QUEUED', 'RUNNING')
STALE_MINUTES = 30
_STALE_ERROR = 'Задача не обновлялась более 30 минут и признана устаревшей.'


def _open_scheduler_once_lease_session():
    """Open/acquire the one-shot LabJob guard session (patchable test seam)."""
    from scheduler_safety.integration.channels import SchedulerChannel
    from scheduler_safety.integration.runtime import open_channel_session

    session = open_channel_session(SchedulerChannel.LABJOB_SCHEDULER_ONCE)
    session.acquire()
    return session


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
        user_id: int,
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
        if not isinstance(job.params_json, dict):
            raise ValueError("Параметры задачи должны быть объектом.")
        if job.kind == 'carry_scan':
            return cls._execute_carry_scan(job)
        if job.kind == 'research_wf':
            return cls._execute_research_wf(job)
        if job.kind == 'arb_scan':
            return cls._execute_arb_scan(job)
        if job.kind == 'scheduler_once':
            return cls._execute_scheduler_once(job)
        return {'ok': True}

    @staticmethod
    def _arb_list_param(value, default, limit: int) -> list[str]:
        """Нормализовать список бирж/тикеров из параметров задачи."""
        if value is None:
            items = list(default)
        elif isinstance(value, str):
            items = [part.strip() for part in value.split(',')]
        elif isinstance(value, (list, tuple)):
            items = [str(part).strip() for part in value]
        else:
            items = list(default)
        return [item for item in items if item][:limit]

    @staticmethod
    def _int_param(params: dict, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(params.get(key) or default)
        except (TypeError, ValueError):
            value = default
        return max(lo, min(hi, value))

    @classmethod
    def _execute_research_wf(cls, job: LabJob) -> dict:
        """Один walk-forward: одна пара и один зафиксированный рецепт."""
        from apps.exchanges.models import TradingPair
        from apps.strategies.backtest import BacktestEngine

        params = job.params_json if isinstance(job.params_json, dict) else {}
        symbol = str(params.get('symbol') or '').strip()
        if not symbol:
            # Старые задачи без символа не имеют объекта исследования;
            # сохраняем исторический ответ, чтобы не ломать уже созданные задачи.
            return {'ok': True}

        # Источник истины — аккаунт задачи и символ из params: ``job.pair``
        # может отсутствовать (Studio ставит задачи с pair=None).
        pair = TradingPair.objects.filter(exchange=job.account, symbol=symbol).first()
        if (pair is None and job.pair_id and job.pair is not None
                and job.pair.symbol == symbol):
            pair = job.pair
        if pair is None:
            raise ValueError(
                f"Пара {symbol} не найдена для аккаунта {job.account_id}."
            )

        strategy = str(params.get('strategy') or '').strip() or 'moderate_trend'
        grid = None
        if strategy == 'studio_rules':
            from apps.strategies.studio import (
                StrategyStudioService, config_hash as recipe_hash,
            )

            config_id = str(params.get('config_id') or '').strip()
            expected_hash = str(params.get('config_hash') or '').strip()
            config = next(
                (item for item in StrategyStudioService.list_strategies()
                 if str(item.get('id') or '') == config_id),
                None,
            )
            if config is None:
                raise ValueError(f"Конфигурация Studio {config_id!r} не найдена.")
            if not expected_hash or recipe_hash(config) != expected_hash:
                raise ValueError(
                    "Хэш рецепта Studio не совпадает с хэшом задачи: "
                    "результат нельзя привязать к запущенной конфигурации."
                )
            # Не даём движку подменить рецепт активной конфигурацией, которая
            # могла измениться после постановки задачи.
            grid = [config]

        kwargs = {
            'strategy': strategy,
            'timeframe': str(params.get('timeframe') or '1h'),
            'train_days': cls._int_param(params, 'train_days', 90, 14, 365),
            'test_days': cls._int_param(params, 'test_days', 30, 7, 180),
            'step_days': cls._int_param(params, 'step_days', 30, 7, 180),
        }
        if grid is not None:
            kwargs['grid'] = grid

        result = BacktestEngine.run_walk_forward(pair, **kwargs)
        from apps.strategies.dsr import effective_dsr

        dsr = effective_dsr(result)
        summary = {
            'ok': True,
            'backtest_result_id': result.id,
            'status': result.status,
            'oos_net_return_pct': float(result.oos_net_return_pct or 0),
            'deflated_sharpe': float(dsr) if dsr is not None else None,
            'oos_trades': int(result.oos_trades or 0),
            'approved_for_live': bool(result.approved_for_live),
            'strategy': strategy,
            'symbol': symbol,
        }
        failure = getattr(result, 'failure_reason', '') or ''
        if isinstance(failure, str) and failure:
            summary['failure_reason'] = failure
        return summary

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

    @classmethod
    def _execute_arb_scan(cls, job: LabJob) -> dict:
        """Один публичный скан арбитража с сохранением результата в ArbScan.

        ``scan()`` остаётся чистым расчётом: пороги приходят из глобальных
        настроек, а запись в БД делается только здесь — в исполнители фоновой
        задачи. Так страница и API читают уже зафиксированный снимок.
        """
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.arbitrage import (
            DEFAULT_ARB_EXCHANGES,
            DEFAULT_ARB_SYMBOLS,
            CrossExchangeArbitrageScanner,
            validate_arb_symbol,
            validate_arb_symbols,
        )
        from apps.strategies.models import ArbScan

        params = job.params_json if isinstance(job.params_json, dict) else {}
        exchanges = cls._arb_list_param(params.get('exchanges'), DEFAULT_ARB_EXCHANGES, 8)
        symbols = cls._arb_list_param(params.get('symbols'), DEFAULT_ARB_SYMBOLS, 15)
        # Defense in depth: validate job params before scanner invocation (H-04).
        try:
            symbols = validate_arb_symbols(symbols)
        except ValueError as exc:
            raise ValueError(f"Invalid symbols in job params: {exc}")
        try:
            notional = float(params.get('notional_usd') or 1000.0)
        except (TypeError, ValueError):
            notional = 1000.0

        settings = SystemGlobalSettings.get_settings()
        result = CrossExchangeArbitrageScanner.scan(
            exchanges=exchanges,
            symbols=symbols,
            notional_usd=notional,
            settings=settings,
        )
        if not isinstance(result, dict):
            raise ValueError("Сканер арбитража вернул некорректный результат.")

        payload = dict(result)
        # Defense in depth: validate scanner result symbol fields before persisting (H-04).
        try:
            result_symbols = payload.get('symbols')
            if isinstance(result_symbols, (list, tuple)):
                validate_arb_symbols(result_symbols)
            for opp in (payload.get('price_opportunities') or []):
                if isinstance(opp, dict) and opp.get('symbol'):
                    validate_arb_symbol(str(opp['symbol']))
            for opp in (payload.get('funding_opportunities') or []):
                if isinstance(opp, dict) and opp.get('symbol'):
                    validate_arb_symbol(str(opp['symbol']))
        except ValueError as exc:
            raise ValueError(f"Invalid symbol in scanner result: {exc}")
        raw_errors = payload.get('exchange_errors')
        errors = dict(raw_errors) if isinstance(raw_errors, dict) else {}
        payload['exchange_errors'] = errors
        try:
            quotes_count = int(payload.get('quotes_count') or 0)
        except (TypeError, ValueError):
            quotes_count = 0

        row = ArbScan.objects.create(
            payload_json=payload,
            quotes_count=max(0, quotes_count),
            exchange_errors=errors,
        )
        prices = payload.get('price_opportunities') or []
        funds = payload.get('funding_opportunities') or []
        if not isinstance(prices, (list, tuple)):
            prices = []
        if not isinstance(funds, (list, tuple)):
            funds = []
        actionable = sum(
            1 for item in (*prices, *funds)
            if isinstance(item, dict) and item.get('actionable')
        )
        return {
            'ok': True,
            'scan_id': row.id,
            'quotes_count': max(0, quotes_count),
            'price_rows': len(prices),
            'funding_rows': len(funds),
            'actionable': actionable,
            'exchange_errors': errors,
            'scanned_at': payload.get('scanned_at'),
        }

    @classmethod
    def _execute_scheduler_once(cls, job: LabJob) -> dict:
        """Один цикл планировщика; внешний воркер имеет приоритет.

        The one-shot cycle runs under the shared SchedulerGuard/lease as the
        LABJOB_SCHEDULER_ONCE channel and releases it in ``finally``.
        """
        from apps.core.models import SystemHeartbeat
        from apps.core.runtime_manager import RuntimeServiceManager
        from apps.market_data.tasks import run_market_data_scheduler
        from scheduler_safety.integration.channels import SchedulerChannel
        from scheduler_safety.integration.context import (
            LeaseAbortedError,
            active_lease_scope,
            require_lease_checkpoint,
        )
        from scheduler_safety.types import ReasonCode

        # Проверка в API не гарантирует, что воркер не появился между
        # постановкой задачи и её выполнением: перепроверяем перед запуском.
        if RuntimeServiceManager.external_scheduler_active():
            raise RuntimeError(
                "Внешний планировщик активен: разовый цикл не запущен."
            )

        session = _open_scheduler_once_lease_session()
        try:
            with active_lease_scope(
                session,
                SchedulerChannel.LABJOB_SCHEDULER_ONCE.value,
                event_sink=getattr(session, 'event_sink', None),
            ):
                if not session.verify_cycle():
                    handle = getattr(session, 'handle', None)
                    reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
                    raise LeaseAbortedError(reason, 'labjob_scheduler_once')
                updated_count = run_market_data_scheduler()
                require_lease_checkpoint('labjob_before_verdicts')
                # До чтения heartbeat: длительность теневого прохода не должна попадать
                # в счётчики цикла. Проход защищён изнутри и вызывающий код не роняет.
                from apps.market_data.management.commands.run_scheduler import run_verdicts

                run_verdicts()
                if not session.verify_cycle():
                    handle = getattr(session, 'handle', None)
                    reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
                    raise LeaseAbortedError(reason, 'labjob_scheduler_once_end')
        finally:
            release = getattr(session, 'release', None)
            if callable(release):
                release()
        heartbeat = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
        details = heartbeat.details if heartbeat and isinstance(heartbeat.details, dict) else {}

        try:
            fallback_updated = int(updated_count or 0)
        except (TypeError, ValueError):
            fallback_updated = 0

        def _counter(key: str, default: int = 0) -> int:
            try:
                return int(details.get(key, default) or default)
            except (TypeError, ValueError):
                return default

        return {
            'ok': True,
            'updated': _counter('pairs_updated', fallback_updated),
            'signals': _counter('signals_found'),
            'carry_opened': _counter('carry_opened'),
        }
