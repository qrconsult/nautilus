from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.execution.models import ReconciliationEvent
from apps.execution.services import ExecutionEngine


class Command(BaseCommand):
    help = (
        "Сверяет LIVE-позиции с биржей: позиции, защитные стопы и личные филлы. "
        "Не открывает и не закрывает позиции по рыночной цене."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--account', type=int, required=True,
            help='ID ExchangeAccount для сверки',
        )

    def handle(self, *args, **options):
        try:
            account = ExchangeAccount.objects.get(pk=options['account'])
        except ExchangeAccount.DoesNotExist:
            raise CommandError(f"Аккаунт #{options['account']} не найден.")
        if not account.api_key or not account.api_secret:
            raise CommandError(
                f"У аккаунта '{account.name}' нет API-ключей; LIVE-reconciliation невозможен."
            )

        last_id = (
            ReconciliationEvent.objects.filter(account=account)
            .order_by('-id').values_list('id', flat=True).first()
        ) or 0
        self.stdout.write(
            f"Сверка {account.name} ({account.exchange_id}), "
            f"testnet={account.is_testnet}..."
        )
        ExecutionEngine.sync_live_balance(account)
        updates = ExecutionEngine.reconcile_live_positions(account, {})

        from apps.strategies.carry_execution import CarryEngine
        carry_report = CarryEngine.reconcile_live_positions(account)

        if updates:
            for update in updates:
                self.stdout.write(f"  - {update}")
        elif not carry_report['verified'] and not carry_report['unhedged'] and not carry_report['errors']:
            self.stdout.write("  Изменений нет.")

        if carry_report['verified'] or carry_report['unhedged'] or carry_report['skipped'] or carry_report['errors']:
            self.stdout.write(
                f"  [CARRY LIVE] verified={carry_report['verified']}, "
                f"unhedged={len(carry_report['unhedged'])}, "
                f"skipped={len(carry_report['skipped'])}, "
                f"errors={len(carry_report['errors'])}"
            )
            for msg in carry_report['unhedged'] + carry_report['errors']:
                self.stderr.write(self.style.ERROR(f"  - {msg}"))

        for event in ReconciliationEvent.objects.filter(
            account=account, id__gt=last_id,
        ).order_by('id'):
            self.stdout.write(
                f"  [{event.severity}] {event.kind} {event.symbol}: {event.message}"
            )
