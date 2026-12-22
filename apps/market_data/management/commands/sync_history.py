import logging

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.services import CryptoCollector

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Загрузить реальную историю свечей, funding и OI для research/бэктеста"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int, help="ID существующего биржевого аккаунта")
        parser.add_argument('--exchange', default='bybit', help="CCXT exchange id (если нет account-id)")
        parser.add_argument('--symbol', action='append', dest='symbols',
                            help="Символ, можно повторять: --symbol BTC/USDT:USDT")
        parser.add_argument('--timeframe', default='1h', choices=['5m', '15m', '1h', '4h', '1d'])
        parser.add_argument('--days', type=int, default=365)
        parser.add_argument('--skip-oi', action='store_true', help="Не запрашивать историю OI")

    def _resolve_account(self, account_id, exchange_id):
        if account_id:
            account = ExchangeAccount.objects.filter(id=account_id).first()
            if not account:
                raise CommandError(f"Аккаунт id={account_id} не найден")
            return account

        account = (
            ExchangeAccount.objects
            .filter(exchange_id=exchange_id, is_active=True)
            .order_by('id')
            .first()
        )
        if account:
            return account

        # Keyless research-аккаунт: публичная история mainnet, без права торговли.
        owner = User.objects.filter(is_superuser=True).order_by('id').first()
        account = ExchangeAccount.objects.create(
            user=owner,
            name=f"Research {exchange_id.upper()}",
            exchange_id=exchange_id,
            is_testnet=False,
            is_active=True,
            balance_usdt=0,
        )
        self.stdout.write(self.style.WARNING(
            f"Создан keyless research-аккаунт '{account.name}' (id={account.id})."
        ))
        return account

    def handle(self, *args, **options):
        account = self._resolve_account(options.get('account_id'), options['exchange'])
        symbols = options.get('symbols') or []
        if not symbols:
            symbols = list(
                TradingPair.objects.filter(exchange=account, is_active=True)
                .values_list('symbol', flat=True)
            )
        if not symbols:
            symbols = ['BTC/USDT:USDT', 'ETH/USDT:USDT']

        collector = CryptoCollector(account.exchange_id, account)
        self.stdout.write(
            f"Синхронизация {account.exchange_id.upper()} / {account.name}: "
            f"{len(symbols)} символов, {options['days']} дней, {options['timeframe']}."
        )
        total = {'candles': 0, 'funding': 0, 'oi': 0}
        for symbol in symbols:
            try:
                result = collector.sync_history(
                    symbol, timeframe=options['timeframe'], days=options['days'],
                    account=account, skip_oi=options['skip_oi'],
                )
                for key in total:
                    total[key] += result[key]
                self.stdout.write(
                    f"  {symbol}: candles={result['candles']}, "
                    f"funding={result['funding']}, oi={result['oi']}"
                )
            except Exception as e:
                self.stderr.write(self.style.ERROR(f"  {symbol}: {e}"))

        self.stdout.write(self.style.SUCCESS(
            f"Готово: candles={total['candles']}, funding={total['funding']}, oi={total['oi']}. "
            f"Дальше: run_backtest --account-id {account.id} --symbol ..."
        ))
