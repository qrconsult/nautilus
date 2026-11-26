import json

from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.strategies.performance import build_report, totals


class Command(BaseCommand):
    help = (
        "Показывает честную статистику закрытых сделок по путям: net PnL, "
        "комиссии, funding, win rate и closed-trade drawdown. Не является "
        "доказательством будущей доходности."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--account', type=int, required=True,
            help='ID ExchangeAccount',
        )
        parser.add_argument(
            '--days', type=int, default=30,
            help='Окно в днях; 0 — вся история (default: 30)',
        )
        parser.add_argument(
            '--mode', choices=('PAPER', 'LIVE'), default='PAPER',
            help='Режим исполнения (default: PAPER)',
        )
        parser.add_argument(
            '--json', action='store_true',
            help='Вывести JSON вместо таблицы',
        )

    def handle(self, *args, **options):
        try:
            account = ExchangeAccount.objects.get(pk=options['account'])
        except ExchangeAccount.DoesNotExist:
            raise CommandError(f"Аккаунт #{options['account']} не найден.")

        days = options['days']
        if days < 0:
            raise CommandError('--days не может быть отрицательным.')
        mode = options['mode']

        report = build_report(account, days=days, mode=mode)
        total = totals(report)

        if options['json']:
            payload = {
                'account_id': account.id,
                'account': account.name,
                'mode': mode,
                'days': days or None,
                'paths': [stats.as_dict() for stats in report],
                'total': total.as_dict(),
            }
            self.stdout.write(json.dumps(payload, ensure_ascii=False, default=str, indent=2))
            return

        window = f"последние {days} дн." if days else "вся история"
        self.stdout.write(f"{account.name} [{mode}], {window}")
        self.stdout.write(
            f"{'Path':<16} {'Trades':>6} {'Wins':>5} {'Win%':>6} "
            f"{'Net PnL':>10} {'Fees':>8} {'Funding':>9} {'MaxDD':>9} {'Open':>5}"
        )
        for stats in report + [total]:
            profit_factor = (
                f"{stats.profit_factor:.2f}" if stats.profit_factor is not None else "n/a"
            )
            self.stdout.write(
                f"{stats.path:<16} {stats.trades:>6} {stats.wins:>5} "
                f"{stats.win_rate_pct:>6.1f} {stats.net_pnl:>+10.2f} "
                f"{stats.fees:>8.2f} {stats.funding:>+9.2f} "
                f"{stats.max_drawdown_usd:>9.2f} {stats.open_trades:>5} "
                f"PF={profit_factor}"
            )
        self.stdout.write(
            "Net PnL уже включает комиссии и funding. MaxDD — только по "
            "закрытым сделкам, без нереализованного PnL."
        )
