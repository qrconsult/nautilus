from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import FundingHistory
from apps.market_data.services import CryptoCollector


class FundingBackfillTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('funding_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )

    def test_backfill_funding_creates_history_rows(self):
        now = timezone.now()
        rows = [
            {
                'timestamp': int((now - timezone.timedelta(hours=8 * i)).timestamp() * 1000),
                'fundingRate': 0.0001,
            }
            for i in range(60)
        ]
        collector = CryptoCollector('bybit', self.account)
        with patch.object(CryptoCollector, 'fetch_funding_history', return_value=rows):
            n = collector.backfill_funding_for_pair(self.pair, days=30)
        self.assertGreaterEqual(n, 60)
        self.assertTrue(FundingHistory.objects.filter(pair=self.pair).exists())
        self.assertEqual(FundingHistory.objects.filter(pair=self.pair).count(), n)
