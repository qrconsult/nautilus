from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.market_data.pair_universe import PairUniverseService


class Command(BaseCommand):
    help = 'Синхронизировать каталог пар Bybit (спот + фьючерсы) с биржей'

    def add_arguments(self, parser):
        parser.add_argument('--account-id', required=True, type=int)

    def handle(self, *args, **options):
        account = ExchangeAccount.objects.filter(id=options['account_id']).first()
        if account is None:
            raise CommandError('Биржевой аккаунт не найден.')
        result = PairUniverseService.sync(account)
        self.stdout.write(self.style.SUCCESS(
            f"Каталог {account.exchange_id}: создано {result['created']}, "
            f"обновлено {result['updated']}, пропущено {result['skipped']}."
        ))
