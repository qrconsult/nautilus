from contextlib import closing

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import TradingPair
from apps.market_data.services import CryptoCollector
from apps.market_data.study_bars import SYMBOLS, TIMEFRAMES, reconcile, require_linear


class Command(BaseCommand):
    help = ('Check account 1 Bybit BTC/ETH closed candles: 90 days of 5m/15m and all stored '
            '1h/4h history (minimum 90 days). Default: dry run. Writes commit per verified page.')

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Insert missing bars and correct OHLCV differences')

    def handle(self, *args, **options):
        apply = options['apply']
        settings = SystemGlobalSettings.objects.order_by('pk').first()
        if not settings or settings.execution_mode != 'SIGNALS':
            raise CommandError('SIGNALS mode required')
        pairs = list(TradingPair.objects.filter(
            exchange_id=1, exchange__exchange_id='bybit', exchange__is_active=True,
            is_active=True, symbol__in=SYMBOLS,
        ).order_by('symbol'))
        if len(pairs) != len(SYMBOLS):
            raise CommandError('Both active Bybit study pairs required on account 1')
        now = timezone.now()
        self.stdout.write(f"{'APPLY' if apply else 'DRY RUN'} account=1 bybit as_of={now.isoformat()}")
        public = CryptoCollector('bybit')
        with closing(public.exchange):
            for pair in pairs:
                try:
                    require_linear(public, pair)
                    for tf in TIMEFRAMES:
                        checked, missing, changed = reconcile(public, pair, tf, now, history=True, apply=apply)
                        self.stdout.write(f'{pair.symbol} {tf} checked={checked} missing={missing} changed={changed}')
                except Exception as exc:
                    raise CommandError(f'{pair.symbol}: {exc}') from exc
