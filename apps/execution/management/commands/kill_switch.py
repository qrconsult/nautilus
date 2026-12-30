from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.risk.services import RiskManager


class Command(BaseCommand):
    help = (
        "Аварийная остановка аккаунта без веб-интерфейса: закрывает PAPER-позиции "
        "локально, LIVE-позиции — reduce-only market ордерами на бирже, "
        "отменяет активные ордера и закрывает PAPER carry-пары."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--account', type=int, required=True,
            help='ID ExchangeAccount для аварийной остановки',
        )
        parser.add_argument(
            '--confirm', action='store_true',
            help='Подтвердить выполнение. Без флага команда ничего не делает.',
        )
        parser.add_argument(
            '--resume', action='store_true',
            help='Снять флаг kill_switch_active и разрешить торговлю (требует --confirm).',
        )

    def handle(self, *args, **options):
        if not options['confirm']:
            raise CommandError(
                'Kill switch не выполнен: добавьте --confirm. '
                'Команда закрывает позиции и отменяет ордера.'
            )
        try:
            account = ExchangeAccount.objects.get(pk=options['account'])
        except ExchangeAccount.DoesNotExist:
            raise CommandError(f"Аккаунт #{options['account']} не найден.")

        if options['resume']:
            account.kill_switch_active = False
            account.save(update_fields=['kill_switch_active'])
            self.stdout.write(
                f"KILL SWITCH снят для {account.name} ({account.exchange_id}); "
                "торговля и обработка в планировщике снова разрешены."
            )
            return

        self.stdout.write(
            f"KILL SWITCH: {account.name} ({account.exchange_id}), "
            f"testnet={account.is_testnet}"
        )
        result = RiskManager.execute_kill_switch(account)
        self.stdout.write(
            f"Закрыто позиций: {result['closed_positions']}, "
            f"carry-пар: {result['closed_carry_positions']}, "
            f"отменено ордеров: {result['cancelled_orders']}."
        )
        if result['errors']:
            for error in result['errors']:
                self.stderr.write(f"  ОШИБКА: {error}")
            raise CommandError(
                f"Kill switch завершён с ошибками ({len(result['errors'])}). "
                f"Проверьте биржу вручную."
            )
