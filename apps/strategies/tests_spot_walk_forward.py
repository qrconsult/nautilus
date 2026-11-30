"""Walk-forward по спотовым парам без истории фандинга."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.strategies.backtest import BacktestEngine


class SpotWalkForwardTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='spot_wf', password='secret')
        account = ExchangeAccount.objects.create(
            user=user, name='Bybit spot', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        self.swap = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT:USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        start = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(days=400)
        rows = []
        price = 100.0
        for i in range(2400):
            price += 0.4 if i % 9 < 6 else -0.2
            ts = start + timedelta(hours=4 * i)
            values = dict(
                timeframe='4h', timestamp=ts,
                open=Decimal(f'{price:.4f}'), high=Decimal(f'{price + 1:.4f}'),
                low=Decimal(f'{price - 1:.4f}'), close=Decimal(f'{price + 0.1:.4f}'),
                volume=Decimal('100.00'),
            )
            rows.append(Candle(pair=self.pair, **values))
            rows.append(Candle(pair=self.swap, **values))
        Candle.objects.bulk_create(rows, batch_size=500)

    def test_spot_without_funding_is_not_insufficient(self):
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='moderate_trend', timeframe='4h',
            train_days=45, test_days=14, step_days=14,
        )
        self.assertNotEqual(result.status, 'INSUFFICIENT', result.failure_reason)
        self.assertNotIn('Нет истории funding', result.failure_reason)

    def test_swap_without_funding_stays_insufficient(self):
        result = BacktestEngine.run_walk_forward(
            self.swap, strategy='moderate_trend', timeframe='4h',
            train_days=45, test_days=14, step_days=14,
        )
        self.assertEqual(result.status, 'INSUFFICIENT')
        self.assertIn('Нет истории funding', result.failure_reason)
