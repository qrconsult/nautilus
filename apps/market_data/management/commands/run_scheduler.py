import logging
import os
import threading
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone
from apscheduler.schedulers.blocking import BlockingScheduler
from apps.market_data.tasks import run_market_data_scheduler

logger = logging.getLogger(__name__)

FUNDING_BACKFILL_INTERVAL_SEC = 3600.0
RSS_SYNC_INTERVAL_SEC = 900.0
PAIR_ROTATION_INTERVAL_SEC = 86400.0
_LAST_FUNDING_BACKFILL_TS: float | None = None
_LAST_RSS_SYNC_TS: float | None = None
_LAST_ROTATION_TS: float | None = None


def backfill_funding():
    """Обновить расчётную историю funding по активным деривативным парам.

    Спотовые пары пропускаются: у спота нет funding, и запрос истории
    гарантированно падает ('only support linear and inverse market'),
    давая по два бесполезных обращения к бирже на каждую пару.
    Пары, которых нет в каталоге биржи, тоже пропускаются — истории по ним нет.
    """
    from django.conf import settings
    from apps.exchanges.models import TradingPair
    from apps.market_data.services import CryptoCollector

    use_funding_contract = bool(
        getattr(settings, 'MDF_FUNDING_WRITER_INTEGRATION_ENABLED', False)
    )
    eval_time = timezone.now() if use_funding_contract else None
    updated = 0
    collectors: dict[int, CryptoCollector] = {}
    for pair in TradingPair.objects.filter(is_active=True).select_related('exchange'):
        if pair.exchange is None:
            continue
        if ':' not in pair.symbol:
            continue
        collector = collectors.get(pair.exchange_id)
        if collector is None:
            collector = CryptoCollector(pair.exchange.exchange_id, pair.exchange)
            collectors[pair.exchange_id] = collector
        try:
            if collector.get_market(pair.symbol) is None:
                continue
            if use_funding_contract:
                updated += collector.backfill_funding_for_pair(
                    pair, days=30,
                    evaluation_time=eval_time,
                    collection_timestamp=timezone.now(),
                )
            else:
                updated += collector.backfill_funding_for_pair(pair, days=30)
        except Exception as exc:
            logger.warning("Funding backfill failed for %s: %s", pair.symbol, exc)
    return updated


def sync_rss():
    """Обновить RSS-источники базы знаний и прогнать событийный конвейер."""
    from apps.decision.pipeline import run_knowledge_post_sync_pipeline
    from apps.decision.sources import KnowledgeSourcesService

    res = KnowledgeSourcesService.sync_all(kinds=('rss',), limit=15)
    try:
        run_knowledge_post_sync_pipeline(source_kinds=('rss', 'geo', 'macro'))
    except Exception as exc:
        logger.warning("Post-RSS knowledge pipeline failed: %s", exc)
    return res


def maybe_rotate_pairs(force: bool = False) -> int:
    """Раз в сутки пересчитать рейтинг пар и обновить активный набор."""
    global _LAST_ROTATION_TS
    from apps.exchanges.models import ExchangeAccount
    from apps.strategies.pair_rotation import PairRotationService

    now_mono = time.monotonic()
    if (
        not force
        and _LAST_ROTATION_TS is not None
        and (now_mono - _LAST_ROTATION_TS) < PAIR_ROTATION_INTERVAL_SEC
    ):
        return 0

    updated = 0
    for account in ExchangeAccount.objects.filter(is_active=True):
        try:
            PairRotationService.rank(account)
            updated += 1
        except Exception as exc:
            logger.warning("Pair rotation failed for %s: %s", account.name, exc)
    _LAST_ROTATION_TS = now_mono
    return updated


def run_verdicts():
    """Теневой проход ИИ по карточкам сигналов. Сбой не роняет цикл."""
    try:
        # Импорт внутри try: ошибка импорта не должна уносить sync_rss,
        # backfill_funding и ротацию пар каждый цикл.
        from apps.decision.verdicts import SignalVerdictService

        result = SignalVerdictService.run()
    except Exception as exc:
        logger.warning("AI verdict pass failed: %s", exc)
        return {}

    if not result.get('enabled'):
        return result
    if result.get('evaluated') or result.get('expired'):
        logger.info("AI verdicts: %s", result)
    # Молчаливо пустой проход — тоже событие: чаще всего это исчерпанный бюджет
    # или отсутствие ключа. Без строки в логе проход выглядит как «работает».
    if result.get('skipped_not_configured'):
        logger.warning("AI verdicts: провайдер не настроен, проход пропущен")
    if result.get('skipped_budget'):
        logger.warning("AI verdicts: budget exhausted, queue is not empty: %s", result)
    return result


def run_full_cycle(force_secondary: bool = False, *, include_study=True):
    """Один цикл: данные, RSS, funding и ротация пар по расписанию.

    ``force_secondary`` сбрасывает только внутренние throttling-таймеры; он не
    даёт права работать без активного lease: проверки ниже выполняются при
    любом значении флага.
    """
    global _LAST_FUNDING_BACKFILL_TS, _LAST_RSS_SYNC_TS, _LAST_ROTATION_TS
    from scheduler_safety.integration.context import (
        LeaseAbortedError,
        require_lease_checkpoint,
    )

    require_lease_checkpoint('cycle_start')

    if force_secondary:
        _LAST_FUNDING_BACKFILL_TS = None
        _LAST_RSS_SYNC_TS = None
        _LAST_ROTATION_TS = None

    require_lease_checkpoint('market_data_cycle')
    count = run_market_data_scheduler(include_study=include_study)
    now_mono = time.monotonic()

    # Теневой проход идёт сразу после сбора данных и до RSS: сбор первичен,
    # вердикт вторичен и не должен задерживать обновление знаний.
    require_lease_checkpoint('verdicts')
    run_verdicts()

    if _LAST_RSS_SYNC_TS is None or (now_mono - _LAST_RSS_SYNC_TS) >= RSS_SYNC_INTERVAL_SEC:
        require_lease_checkpoint('rss')
        sync_rss()
        _LAST_RSS_SYNC_TS = now_mono

    if (
        _LAST_FUNDING_BACKFILL_TS is None
        or (now_mono - _LAST_FUNDING_BACKFILL_TS) >= FUNDING_BACKFILL_INTERVAL_SEC
    ):
        require_lease_checkpoint('funding')
        backfill_funding()
        _LAST_FUNDING_BACKFILL_TS = now_mono

    require_lease_checkpoint('rotation')
    maybe_rotate_pairs()

    try:
        require_lease_checkpoint('onchain_start')
        from scheduler_safety.integration.context import get_active_lease

        lease = get_active_lease()
        if (
            lease is not None
            and lease.guard is not None
            and lease.handle is not None
        ):
            from apps.market_data.onchain_dca import refresh_onchain_snapshot

            refresh_onchain_snapshot(
                force=False,
                lease_refresh=lease.onchain_refresh(),
            )
        else:
            from apps.market_data.onchain_dca import load_cached_onchain_snapshot

            load_cached_onchain_snapshot(trigger_async_refresh=True)
    except LeaseAbortedError:
        raise
    except Exception as exc:
        logger.debug("On-chain DCA cache refresh skipped: %s", exc)

    return count


def run_study():
    from apps.accounts.models import SystemGlobalSettings
    from apps.exchanges.models import ExchangeAccount, TradingPair
    from apps.market_data.services import CryptoCollector
    from apps.market_data.study import collect_study, SYMBOLS
    account = ExchangeAccount.objects.filter(pk=1, exchange_id='bybit', is_active=True).first()
    settings = SystemGlobalSettings.objects.order_by('pk').first()
    if account and settings and settings.execution_mode == 'SIGNALS':
        pairs = TradingPair.objects.filter(exchange=account, symbol__in=SYMBOLS, is_active=True)
        collect_study(account, pairs, settings, CryptoCollector)


def scheduled_job(job, **kwargs):
    from scheduler_safety.integration.context import require_lease_checkpoint

    close_old_connections()
    try:
        require_lease_checkpoint('job_start')
        result = job(**kwargs)
        require_lease_checkpoint('job_end')
        return result
    finally:
        close_old_connections()


def add_observers(scheduler, *, immediate=True):
    from apps.market_data.move_tracker import run_moves
    options = {'next_run_time': timezone.now()} if immediate else {}
    for name, job, minutes in [('market_moves', run_moves, 1), ('btc_eth_study', run_study, 5)]:
        scheduler.add_job(scheduled_job, 'interval', args=[job], minutes=minutes, id=name,
                          replace_existing=True, coalesce=True, max_instances=1,
                          misfire_grace_time=30, **options)


class Command(BaseCommand):
    help = "Запуск фонового планировщика сбора данных и детекции сигналов"

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='выполнить один цикл и выйти')

    def _open_guarded_session(self, *, once: bool, channel_env: str):
        from scheduler_safety.guard import StartRejected
        from scheduler_safety.integration.channels import SchedulerChannel
        from scheduler_safety.integration.runtime import (
            open_channel_session,
            redeem_managed_worker_session,
        )
        from scheduler_safety.types import ReasonCode

        if once:
            if channel_env == 'ui_spawn_worker':
                raise StartRejected(ReasonCode.CHANNEL_DISABLED)
            channel = SchedulerChannel.CLI_ONCE
            runtime = open_channel_session(channel)
            runtime.acquire()
            return runtime, channel
        if channel_env == 'ui_spawn_worker':
            channel = SchedulerChannel.UI_SPAWN_WORKER
            return redeem_managed_worker_session(), channel
        if channel_env == 'start_dev':
            channel = SchedulerChannel.START_DEV
        else:
            channel = SchedulerChannel.CLI_RUN_SCHEDULER
        runtime = open_channel_session(channel)
        runtime.acquire()
        return runtime, channel

    def handle(self, *args, **options):
        from scheduler_safety.guard import StartRejected
        from scheduler_safety.integration.context import (
            LeaseAbortedError,
            active_lease_scope,
        )
        from scheduler_safety.lease import FencingMismatch, LeaseProbeFailed
        from scheduler_safety.types import ReasonCode

        once = bool(options.get('once'))
        launched_from_web = os.environ.get('NAUTILUS_SCHEDULER_SOURCE') == 'worker'
        os.environ.setdefault('NAUTILUS_SCHEDULER_SOURCE', 'worker')
        channel_env = str(os.environ.get('NAUTILUS_SCHEDULER_CHANNEL') or '').strip().lower()
        session = None
        try:
            session, channel = self._open_guarded_session(once=once, channel_env=channel_env)
        except (StartRejected, LeaseAbortedError) as exc:
            reason = getattr(exc, 'reason_code', ReasonCode.START_REJECTED)
            reason_value = reason.value if hasattr(reason, 'value') else str(reason)
            raise CommandError(
                f"Запуск планировщика отклонён системой безопасности ({reason_value})."
            ) from exc

        self.stdout.write(self.style.SUCCESS("Запуск квантового автопилота (APScheduler)..."))
        try:
            if launched_from_web or channel.value == 'ui_spawn_worker':
                # Записать настоящий PID: на Windows загрузчик .venv/Scripts/python.exe
                # порождает дочерний процесс, и PID из Popen не совпадает с heartbeat.
                from apps.core.scheduler_worker import register_worker_pid

                identity = getattr(getattr(session, 'handle', None), 'identity', None)
                register_worker_pid(identity=identity)
            with active_lease_scope(
                session,
                channel.value,
                process_global=not once,
                event_sink=getattr(session, 'event_sink', None),
            ) as lease:
                if once:
                    self._run_once(session)
                    return
                self._run_loop(session, lease)
        except (LeaseAbortedError, StartRejected, FencingMismatch, LeaseProbeFailed) as exc:
            reason = getattr(exc, 'reason_code', ReasonCode.LEASE_LOST)
            reason_value = reason.value if hasattr(reason, 'value') else str(reason)
            raise CommandError(
                f"Цикл планировщика прерван: lease/guard отказ ({reason_value})."
            ) from exc
        finally:
            release = getattr(session, 'release', None)
            if callable(release):
                try:
                    release()
                except Exception as exc:  # pragma: no cover - release is best effort
                    logger.warning("Scheduler lease release failed: %s", exc)

    def _require_valid_lease(self, session) -> None:
        from scheduler_safety.integration.context import LeaseAbortedError
        from scheduler_safety.types import ReasonCode

        if not session.verify_cycle():
            handle = getattr(session, 'handle', None)
            reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
            raise LeaseAbortedError(reason, 'entrypoint')

    def _run_once(self, session) -> None:
        self._require_valid_lease(session)
        run_full_cycle(force_secondary=True)
        self._require_valid_lease(session)
        self.stdout.write(self.style.SUCCESS("Однократный цикл завершён."))

    def _run_loop(self, session, lease) -> None:
        from scheduler_safety.integration.context import LeaseAbortedError
        from scheduler_safety.types import ReasonCode

        scheduler = BlockingScheduler()
        add_observers(scheduler)
        scheduler.add_job(scheduled_job, 'interval', args=[run_full_cycle], kwargs={'include_study': False},
                          minutes=5, id='market_data_collector', replace_existing=True,
                          next_run_time=timezone.now(), coalesce=True, max_instances=1, misfire_grace_time=30)
        lease_lost = threading.Event()
        stop_monitor = threading.Event()

        def _handle_failed() -> bool:
            handle = getattr(session, 'handle', None)
            return bool(
                handle is not None and (
                    handle.lease_lost or handle.lease_suspected or handle.released
                )
            )

        if _handle_failed():
            handle = getattr(session, 'handle', None)
            reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
            raise LeaseAbortedError(reason, 'loop_preflight')

        def _monitor():
            while not stop_monitor.is_set():
                if _handle_failed():
                    lease_lost.set()
                    if scheduler.running:
                        try:
                            scheduler.shutdown(wait=False)
                        except Exception:
                            pass
                        return
                stop_monitor.wait(0.5)

        monitor = threading.Thread(
            target=_monitor, name='scheduler-lease-monitor', daemon=True,
        )
        monitor.start()
        try:
            self.stdout.write(self.style.SUCCESS("Планировщик активен. Опрос каждые 5 минут. Нажмите CTRL+C для остановки."))
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            self.stdout.write(self.style.WARNING("Планировщик остановлен."))
        finally:
            stop_monitor.set()
            try:
                if scheduler.running:
                    scheduler.shutdown(wait=False)
            except Exception:
                pass
        if lease_lost.is_set():
            handle = getattr(session, 'handle', None)
            reason = getattr(handle, 'lost_reason', None) or ReasonCode.LEASE_LOST
            reason_value = reason.value if hasattr(reason, 'value') else str(reason)
            raise LeaseAbortedError(reason, 'loop')
