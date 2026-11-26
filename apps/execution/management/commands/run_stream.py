import asyncio

from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.execution.streaming import StreamUnavailable, run_streams


class Command(BaseCommand):
    help = (
        "Realtime CCXT Pro streams: public tickers for PAPER stops and/or "
        "private order updates for exchange-side stop fills."
    )

    def add_arguments(self, parser):
        parser.add_argument('--account', type=int, required=True, help='ExchangeAccount id')
        parser.add_argument(
            '--mode', choices=['price', 'user', 'both'], default='both',
            help='price = public tickers; user = private orders; both = run both',
        )
        parser.add_argument(
            '--symbols', default='',
            help='Comma-separated symbols. Default: open positions, else active pairs.',
        )
        parser.add_argument(
            '--duration', type=float, default=0,
            help='Stop after N seconds (0 = run forever). Useful for smoke tests.',
        )
        parser.add_argument(
            '--min-interval', type=float, default=1.0,
            help='Minimum seconds between DB updates for one symbol (default 1.0).',
        )
        parser.add_argument(
            '--reconnect-delay', type=float, default=5.0,
            help='Seconds before reconnecting after a stream error.',
        )

    def handle(self, *args, **options):
        account = ExchangeAccount.objects.filter(pk=options['account']).first()
        if account is None:
            raise CommandError(f"Аккаунт id={options['account']} не найден.")
        if not account.is_active:
            raise CommandError(f"Аккаунт '{account.name}' выключен (is_active=False).")

        symbols = [s.strip() for s in options['symbols'].split(',') if s.strip()]
        mode = options['mode']

        self.stdout.write(self.style.SUCCESS(
            f"Realtime stream: account={account.name} ({account.exchange_id}), "
            f"mode={mode}, symbols={symbols or 'auto'}"
        ))
        self.stdout.write(
            f"Heartbeat: price_stream:{account.id} / user_stream:{account.id}. "
            f"Ctrl+C для остановки."
        )

        try:
            asyncio.run(run_streams(
                account,
                mode=mode,
                symbols=symbols or None,
                min_interval=max(0.0, options['min_interval']),
                duration=max(0.0, options['duration']),
                reconnect_delay=max(0.5, options['reconnect_delay']),
            ))
        except StreamUnavailable as exc:
            raise CommandError(str(exc))
        except KeyboardInterrupt:
            self.stdout.write(self.style.WARNING("Realtime stream остановлен."))
