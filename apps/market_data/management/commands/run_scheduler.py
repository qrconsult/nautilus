import logging
import os
import time

from django.core.management.base import BaseCommand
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
    from apps.exchanges.models import TradingPair
    from apps.market_data.services import CryptoCollector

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
    """Один цикл: данные, RSS, funding и ротация пар по расписанию."""
    global _LAST_FUNDING_BACKFILL_TS, _LAST_RSS_SYNC_TS, _LAST_ROTATION_TS

    if force_secondary:
        _LAST_FUNDING_BACKFILL_TS = None
        _LAST_RSS_SYNC_TS = None
        _LAST_ROTATION_TS = None

    count = run_market_data_scheduler(include_study=include_study)
    now_mono = time.monotonic()

    # Теневой проход идёт сразу после сбора данных и до RSS: сбор первичен,
    # вердикт вторичен и не должен задерживать обновление знаний.
    run_verdicts()

    if _LAST_RSS_SYNC_TS is None or (now_mono - _LAST_RSS_SYNC_TS) >= RSS_SYNC_INTERVAL_SEC:
        sync_rss()
        _LAST_RSS_SYNC_TS = now_mono

    if (
        _LAST_FUNDING_BACKFILL_TS is None
        or (now_mono - _LAST_FUNDING_BACKFILL_TS) >= FUNDING_BACKFILL_INTERVAL_SEC
    ):
        backfill_funding()
        _LAST_FUNDING_BACKFILL_TS = now_mono

    maybe_rotate_pairs()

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
    close_old_connections()
    try:
        job(**kwargs)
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

    def handle(self, *args, **options):
        launched_from_web = os.environ.get('NAUTILUS_SCHEDULER_SOURCE') == 'worker'
        os.environ.setdefault('NAUTILUS_SCHEDULER_SOURCE', 'worker')
        if launched_from_web:
            # Записать настоящий PID: на Windows загрузчик .venv/Scripts/python.exe
            # порождает дочерний процесс, и PID из Popen не совпадает с heartbeat.
            from apps.core.scheduler_worker import register_worker_pid

            register_worker_pid()
        self.stdout.write(self.style.SUCCESS("Запуск квантового автопилота (APScheduler)..."))

        if options.get('once'):
            run_full_cycle(force_secondary=True)
            self.stdout.write(self.style.SUCCESS("Однократный цикл завершён."))
            return

        scheduler = BlockingScheduler()
        add_observers(scheduler)
        scheduler.add_job(scheduled_job, 'interval', args=[run_full_cycle], kwargs={'include_study': False},
                          minutes=5, id='market_data_collector', replace_existing=True,
                          next_run_time=timezone.now(), coalesce=True, max_instances=1, misfire_grace_time=30)

        try:
            self.stdout.write(self.style.SUCCESS("Планировщик активен. Опрос каждые 5 минут. Нажмите CTRL+C для остановки."))
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            self.stdout.write(self.style.WARNING("Планировщик остановлен."))
