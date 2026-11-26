from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.health import ExchangeHealth
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric


class ExchangeHealthTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='health-user', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Health', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
            api_key='key', api_secret='secret',
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )

    def test_summary_reports_ok_for_fresh_testnet_data(self):
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(), funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1'), open_interest_usd=Decimal('1000'),
            mark_price=Decimal('100'),
        )
        summary = ExchangeHealth.summary(self.account)
        self.assertEqual(summary['status'], 'OK')
        self.assertEqual(summary['active_pairs'], 1)
        self.assertLess(summary['data_age_minutes'], 5)

    def test_summary_flags_missing_data(self):
        summary = ExchangeHealth.summary(self.account)
        self.assertEqual(summary['status'], 'ERROR')
        self.assertTrue(any(c['label'] == 'Данные' and c['status'] == 'ERROR' for c in summary['checks']))

    def test_check_api_is_read_only_and_handles_missing_keys(self):
        self.account.api_key = ''
        self.account.api_secret = ''
        self.account.save()
        with patch('apps.market_data.services.CryptoCollector.fetch_markets',
                   return_value=[{'symbol': 'BTC/USDT:USDT'}]):
            result = ExchangeHealth.check_api(self.account)
        self.assertTrue(result['ok'])
        self.assertEqual(result['public'], 'OK')
        self.assertEqual(result['private'], 'SKIP')
