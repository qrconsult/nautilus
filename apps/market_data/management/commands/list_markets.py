from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.market_data.services import CryptoCollector


class Command(BaseCommand):
    help = "Показать реально торгуемые символы биржи (CCXT load_markets), без TradingView"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--exchange', default='bybit')
        parser.add_argument('--quote', default='USDT')
        parser.add_argument('--type', dest='market_type', default='swap', choices=['swap', 'spot'])
        parser.add_argument('--search', default='')
        parser.add_argument('--limit', type=int, default=50)

    def handle(self, *args, **options):
        if options.get('account_id'):
            account = ExchangeAccount.objects.filter(id=options['account_id'], is_active=True).first()
        else:
            account = ExchangeAccount.objects.filter(
                exchange_id=options['exchange'], is_active=True,
            ).order_by('id').first()
        if not account:
            raise CommandError("Аккаунт не найден. Создайте биржевой аккаунт или укажите --exchange.")

        collector = CryptoCollector(account.exchange_id, account)
        try:
            markets = collector.fetch_markets(
                quote=options['quote'], market_type=options['market_type'],
                search=options['search'], limit=options['limit'],
            )
        except Exception as e:
            raise CommandError(f"Не удалось загрузить каталог рынков: {e}")

        self.stdout.write(
            f"{account.exchange_id.upper()} / {account.name}: "
            f"{len(markets)} символов (quote={options['quote']}, type={options['market_type']})"
        )
        for market in markets:
            min_notional = market['min_notional']
            self.stdout.write(
                f"  {market['symbol']:<24} base={market['base']:<8} "
                f"min_notional={min_notional if min_notional is not None else '—'}"
            )
