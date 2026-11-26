from django.core.management.base import BaseCommand
import time
from apscheduler.schedulers.blocking import BlockingScheduler
from apps.market_data.tasks import run_market_data_scheduler


class Command(BaseCommand):
    help = "Запуск фонового планировщика сбора данных и детекции сигналов"

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS("🚀 Запуск квантового автопилота (APScheduler)..."))

        # Выполняем один прогон сразу при старте
        self.stdout.write("Выполняю первичный опрос рынка...")
        try:
            count = run_market_data_scheduler()
            self.stdout.write(self.style.SUCCESS(f"Первичный опрос завершен. Обновлено пар: {count}"))
        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Ошибка первичного опроса: {e}"))

        # Настройка планировщика: запуск каждые 5 минут
        scheduler = BlockingScheduler()
        scheduler.add_job(
            run_market_data_scheduler,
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
