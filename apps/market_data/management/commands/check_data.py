import sys

from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.quality import DataQualityChecker


class Command(BaseCommand):
    help = "Проверить качество биржевых данных перед торговлей (fail-closed)"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--symbol', action='append', dest='symbols')
        parser.add_argument('--timeframe', default='1h', choices=['5m', '15m', '1h', '4h', '1d'])

    def handle(self, *args, **options):
        qs = ExchangeAccount.objects.filter(is_active=True)
        if options.get('account_id'):
            account = qs.filter(id=options['account_id']).first()
            if not account:
                raise CommandError("Аккаунт не найден")
            qs = qs.filter(id=account.id)

        errors = 0
        for account in qs.order_by('id'):
            pairs = TradingPair.objects.filter(exchange=account, is_active=True)
            if options.get('symbols'):
                pairs = pairs.filter(symbol__in=options['symbols'])
            for pair in pairs.order_by('symbol'):
                result = DataQualityChecker.check_pair(pair, options['timeframe'])
                style = self.style.SUCCESS if result['ok'] else self.style.ERROR
                self.stdout.write(style(
                    f"[{account.exchange_id.upper()}] {pair.symbol}: "
                    f"{'OK' if result['ok'] else 'BLOCK'} score={result['score']} "
                    f"bars={result['metrics']['bars']} age={result['metrics']['age_minutes']}m"
                ))
                for issue in result['issues']:
                    line = f"  {issue['severity']}: {issue['message']}"
                    if issue['severity'] == 'ERROR':
                        errors += 1
                        self.stderr.write(self.style.ERROR(line))
                    else:
                        self.stderr.write(self.style.WARNING(line))
        if errors:
            sys.exit(1)
