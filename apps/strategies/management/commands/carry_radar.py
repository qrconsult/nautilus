from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount
from apps.strategies.carry import CarryAnalyzer


class Command(BaseCommand):
    help = "Carry Radar: net APR funding после комиссий и деления капитала"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--exchange', default='bybit')
        parser.add_argument('--symbol', action='append', dest='symbols')
        parser.add_argument('--min-net-apr', type=float, default=None)
        parser.add_argument('--capital-split', type=float, default=50.0)
        parser.add_argument('--days', type=int, default=30)
        parser.add_argument('--no-save', action='store_true')

    def handle(self, *args, **options):
        if options.get('account_id'):
            account = ExchangeAccount.objects.filter(id=options['account_id']).first()
        else:
            account = ExchangeAccount.objects.filter(
                exchange_id=options['exchange'], is_active=True,
            ).order_by('id').first()
        if not account:
            raise CommandError("Аккаунт не найден. Укажите --account-id или создайте аккаунт биржи.")

        settings = SystemGlobalSettings.get_settings()
        min_net = options['min_net_apr']
        if min_net is None:
            min_net = float(settings.carry_min_net_apr_pct)

        results = CarryAnalyzer.scan(
            account, symbols=options.get('symbols'),
            min_net_apr_pct=min_net,
            capital_split_pct=options['capital_split'],
            days=options['days'], save=not options['no_save'],
        )
        if not results:
            self.stdout.write("Нет активных пар для сканирования.")
            return

        self.stdout.write(
            f"Carry Radar [{account.exchange_id.upper()} / {account.name}] "
            f"порог net APR {min_net:.2f}%, split {options['capital_split']:.0f}% в perp"
        )
        self.stdout.write(
            f"{'PAIR':<18} {'FR%':>9} {'30d APR%':>10} {'NET APR%':>10} {'DAYS':>6} {'ACT':>5}  NOTE"
        )
        for r in results:
            if 'error' in r:
                self.stdout.write(f"{r['pair']:<18} ERROR: {r['error']}")
                continue
            self.stdout.write(
                f"{r['pair']:<18} {r['funding_rate']*100:>9.4f} "
                f"{r['funding_30d_apr_pct']:>10.2f} {r['net_apr_pct']:>10.2f} "
                f"{r['sample_days']:>6.1f} {str(r['is_actionable']):>5}  {r['note']}"
            )
        actionable = [r for r in results if r.get('is_actionable')]
        self.stdout.write(self.style.SUCCESS(
            f"Actionable: {len(actionable)} из {len(results)}. "
            f"Помните: исполнение carry (spot+perp) пока не реализовано — это только аналитика."
        ))
