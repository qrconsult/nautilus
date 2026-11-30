from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.strategies.pair_rotation import PairRotationService


class Command(BaseCommand):
    help = 'Пересчитать рейтинг пар и ротировать лучшие по walk-forward'

    def add_arguments(self, parser):
        parser.add_argument('--account-id', required=True, type=int)

    def handle(self, *args, **options):
        account = ExchangeAccount.objects.filter(id=options['account_id']).first()
        if account is None:
            raise CommandError('Биржевой аккаунт не найден.')
        result = PairRotationService.rank(account)
        self.stdout.write(self.style.SUCCESS(
            f"Оценено {len(result['ranked'])} пар, выбрано {len(result['selected'])}, "
            f"отключено {len(result['deactivated'])}."
        ))
