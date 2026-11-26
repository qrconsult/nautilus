from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.resolver import evaluate_active_strategy


class StrategyResolverTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_res', password='pw')
        self.acc = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.acc, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.gs = SystemGlobalSettings.get_settings()

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy')
    @patch('apps.strategies.studio.StrategyStudioService.evaluate_live')
    def test_prefers_active_custom_studio_strategy(self, mock_eval, mock_active):
        mock_active.return_value = {'id': 'custom_1', 'name': 'My Ensemble', 'active': True, 'builtin': False}
        mock_eval.return_value = {'action': 'LONG', 'reason': '2/2 rules', 'entry_price': 60000, 'stop_loss': 58500}
        res = evaluate_active_strategy(self.pair, self.acc, self.gs)
        self.assertEqual(res['source'], 'studio')
        self.assertEqual(res['strategy_label'], 'My Ensemble')
        self.assertEqual(res['action'], 'LONG')

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_falls_back_to_builtin_when_no_studio_active(self, _mock):
        res = evaluate_active_strategy(self.pair, self.acc, self.gs)
        self.assertEqual(res['source'], 'builtin')
        self.assertIn('action', res)
