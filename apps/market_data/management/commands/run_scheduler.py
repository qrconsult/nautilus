import logging

from django.core.management.base import BaseCommand
import time
from apscheduler.schedulers.blocking import BlockingScheduler
from apps.market_data.tasks import run_market_data_scheduler

logger = logging.getLogger(__name__)


def backfill_funding():
    """Обновить расчётную историю funding по активным парам."""
    from apps.exchanges.models import TradingPair
    from apps.market_data.services import CryptoCollector

    updated = 0
    for pair in TradingPair.objects.filter(is_active=True).select_related('exchange'):
        try:
            collector = CryptoCollector(pair.exchange.exchange_id, pair.exchange)
            updated += collector.backfill_funding_for_pair(pair, days=30)
        except Exception as exc:
            logger.warning("Funding backfill failed for %s: %s", pair.symbol, exc)
    return updated


def sync_rss():
    """Обновить RSS-источники базы знаний."""
    from apps.decision.sources import KnowledgeSourcesService

    return KnowledgeSourcesService.sync_all(kinds=('rss',), limit=15)


def run_full_cycle():
    """Один полный цикл: данные, funding и RSS."""
    count = run_market_data_scheduler()
    backfill_funding()
    sync_rss()
    return count


class Command(BaseCommand):
    help = "Запуск фонового планировщика сбора данных и детекции сигналов"

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='выполнить один цикл и выйти')

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS("Запуск квантового автопилота (APScheduler)..."))

        # Выполняем один прогон сразу при старте
        self.stdout.write("Выполняю первичный опрос рынка...")
        try:
            count = run_full_cycle()
            self.stdout.write(self.style.SUCCESS(f"Первичный опрос завершен. Обновлено пар: {count}"))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Ошибка первичного опроса: {e}"))

        if options.get('once'):
            self.stdout.write(self.style.SUCCESS("Однократный цикл завершён."))
            return

        # Настройка планировщика: запуск каждые 5 минут
        scheduler = BlockingScheduler()
        scheduler.add_job(
            run_full_cycle,
            'interval',
            minutes=5,
            id='market_data_collector',
            replace_existing=True
        )

        try:
            self.stdout.write(self.style.SUCCESS("Планировщик активен. Опрос каждые 5 минут. Нажмите CTRL+C для остановки."))
            scheduler.start()
        except (KeyboardInterrupt, SystemExit):
            self.stdout.write(self.style.WARNING("Планировщик остановлен."))
