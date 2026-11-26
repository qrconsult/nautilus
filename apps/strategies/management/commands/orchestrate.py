from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.orchestrator import Orchestrator


class Command(BaseCommand):
    help = (
        "Show the YOLO/Hybrid/Expert allocation decision. This command is "
        "read-only with respect to orders; it only records the decision."
    )

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--exchange', default='bybit')
        parser.add_argument('--symbol', action='append', dest='symbols')
        parser.add_argument('--mode', choices=['EXPERT', 'HYBRID', 'YOLO'])
        parser.add_argument('--trade-mode', choices=['PAPER', 'LIVE'], default='PAPER')
        parser.add_argument('--no-save', action='store_true')

    def handle(self, *args, **options):
        settings = SystemGlobalSettings.get_settings()
        mode = options.get('mode') or settings.execution_mode or 'EXPERT'

        if options.get('account_id'):
            account = ExchangeAccount.objects.filter(id=options['account_id']).first()
        else:
            account = (
                ExchangeAccount.objects
                .filter(exchange_id=options['exchange'], is_active=True)
                .order_by('id')
                .first()
            )
        if not account:
            raise CommandError(
                "No exchange account found. Add an account or pass --account-id."
            )

        pairs = TradingPair.objects.filter(exchange=account, is_active=True)
        if options.get('symbols'):
            pairs = pairs.filter(symbol__in=options['symbols'])
        pairs = pairs.order_by('symbol')
        if not pairs.exists():
            self.stdout.write("No active pairs for this account.")
            return

        self.stdout.write(
            f"Orchestrator [{account.exchange_id.upper()} / {account.name}] "
            f"mode={mode} trade_mode={options['trade_mode']} "
            f"cash_buffer={settings.yolo_cash_buffer_pct}% "
            f"max_gross={settings.yolo_max_gross_pct}%"
        )
        self.stdout.write(
            f"{'PAIR':<20} {'REGIME':<12} {'ALLOC%':>7} {'CASH%':>7} "
            f"{'DIRECTIONAL':<16} {'CARRY':<16} {'MM':<12}"
        )

        for pair in pairs:
            decision = Orchestrator.evaluate(
                account, pair,
                mode=mode,
                trade_mode=options['trade_mode'],
                persist=not options['no_save'],
            )
            paths = {p['path']: p for p in decision['paths']}
            self.stdout.write(
                f"{pair.symbol:<20} {decision['regime']:<12} "
                f"{decision['allocated_pct']:>7.2f} {decision['cash_pct']:>7.2f} "
                f"{paths['DIRECTIONAL']['status']:<16} "
                f"{paths['CARRY']['status']:<16} "
                f"{paths['MARKET_MAKING']['status']:<12}"
            )
            for reason in decision['reasons']:
                self.stdout.write(f"  - {reason}")

        self.stdout.write(
            "Note: the scheduler splits the DIRECTIONAL path budget across "
            "RiskSettings.max_open_positions before sizing. The ALLOC% column "
            "is the path budget, not the per-order size."
        )
        if options['no_save']:
            self.stdout.write(self.style.WARNING(
                "Read-only run: decision was not persisted. No orders were sent."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                "Decision recorded. No orders were sent by this command."
            ))
