import json
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import TradingPair
from apps.execution.signal_validation import ManualEngine
from apps.strategies.btc_eth_study import daily_context, study


class Command(BaseCommand):
    help = 'Отчёт по BTC/ETH без записи результатов и изменения WATCHLIST. Для допуска нужен validate_signal.'

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int, default=1)

    def handle(self, *args, **options):
        results = []
        for base in ('BTC', 'ETH'):
            pair = TradingPair.objects.filter(
                exchange_id=options['account_id'], exchange__exchange_id='bybit',
                symbol=f'{base}/USDT:USDT',
            ).first()
            if pair is None:
                raise CommandError(f'Нет пары {base} на выбранном счёте Bybit')
            try:
                bars, _ = ManualEngine.load_data(pair, '1d')
                context = daily_context(bars)
                for tf in ('1h', '4h'):
                    for strategy in ('triple_supertrend', 'trend_breakout'):
                        result, _ = study(pair, strategy, tf, context)
                        times = list(pair.funding_history.filter(
                            timestamp__gte=result['start'] - timedelta(hours=8),
                            timestamp__lte=result['end'],
                        ).order_by('timestamp').values_list('timestamp', flat=True))
                        if (not times or times[0] > result['start'] or
                                times[-1] < result['end'] - timedelta(hours=8) or
                                any(b-a != timedelta(hours=8) for a, b in zip(times, times[1:]))):
                            raise CommandError(f'Неполная история funding: {pair.symbol} {tf}')
                        results.append(result)
            except ValueError as exc:
                raise CommandError(f'{pair.symbol}: {exc}') from exc
        self.stdout.write(json.dumps(results, default=str, ensure_ascii=False, indent=2))
