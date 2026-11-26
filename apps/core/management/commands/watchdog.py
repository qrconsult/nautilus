import sys
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.core.models import SystemHeartbeat


class Command(BaseCommand):
    help = "Проверить, что фоновый планировщик жив (для cron/systemd/Task Scheduler)"

    def add_arguments(self, parser):
        parser.add_argument('--name', default='market_data_scheduler')
        parser.add_argument('--max-age-minutes', type=int, default=15)

    def handle(self, *args, **options):
        hb = SystemHeartbeat.objects.filter(name=options['name']).first()
        if not hb:
            self.stderr.write(self.style.ERROR(
                f"Watchdog: heartbeat '{options['name']}' не найден. Планировщик не запускался."
            ))
            sys.exit(1)
        age = timezone.now() - hb.last_seen
        limit = timedelta(minutes=options['max_age_minutes'])
        if age > limit:
            self.stderr.write(self.style.ERROR(
                f"Watchdog: '{hb.name}' молчит {age.total_seconds()/60:.1f} мин "
                f"(лимит {options['max_age_minutes']} мин). Последний раз: {hb.last_seen}. "
                f"Данные: {hb.details}"
            ))
            sys.exit(1)
        self.stdout.write(self.style.SUCCESS(
            f"Watchdog OK: '{hb.name}' обновлён {age.total_seconds():.0f} сек назад. {hb.details}"
        ))
