from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import TradingPair
from apps.execution.signal_validation import validate_signal
from apps.strategies.gate import ResearchGate


class Command(BaseCommand):
    help = 'Проверить ручной план на локальных свечах без изменения допуска LIVE.'

    def add_arguments(self, parser):
        parser.add_argument('pair_id', type=int)
        parser.add_argument('strategy', choices=(*ResearchGate.ALL_STRATEGIES, 'studio_rules'))
        parser.add_argument('timeframe', choices=('15m', '1h', '4h', '12h', '1d'))

    def handle(self, **options):
        pair = TradingPair.objects.filter(pk=options['pair_id']).first()
        if pair is None:
            raise CommandError('Пара не найдена.')
        result = validate_signal(pair, options['strategy'], options['timeframe'])
        self.stdout.write(f'SignalValidation #{result.pk} {pair.symbol} {result.strategy} {result.timeframe}: '
                          f'{result.status} folds={result.folds} trades={result.oos_trades} '
                          f'net={result.oos_net_return_pct}% {result.failure_reason}')
