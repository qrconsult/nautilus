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

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_supports_new_uncorrelated_strategy_modes(self, _mock):
        for mode, expected_key in (
            ('TREND_BREAKOUT', 'trend_breakout'),
            ('VOLATILITY_SQUEEZE', 'volatility_squeeze'),
            ('MEAN_REVERSION', 'mean_reversion'),
        ):
            self.gs.strategy_mode = mode
            res = evaluate_active_strategy(self.pair, self.acc, self.gs)
            self.assertEqual(res['source'], 'builtin')
            self.assertEqual(res['strategy'], expected_key)
            self.assertEqual(res['action'], 'HOLD')

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_evaluate_active_strategy_respects_explicit_timeframe_and_multitf(self, _mock):
        from apps.strategies.resolver import evaluate_active_strategy_multitf

        self.gs.strategy_mode = 'TREND_BREAKOUT'
        res_1h = evaluate_active_strategy(self.pair, self.acc, self.gs, timeframe='1h')
        self.assertEqual(res_1h['timeframe'], '1h')
        self.assertIn('(1h)', res_1h['strategy_label'])

        with patch('apps.strategies.resolver.evaluate_active_strategy') as mock_eval:
            mock_eval.side_effect = [
                {'action': 'HOLD', 'timeframe': '4h', 'reason': 'no 4h'},
                {'action': 'LONG', 'timeframe': '1h', 'reason': 'breakout 1h'},
                {'action': 'HOLD', 'timeframe': '12h', 'reason': 'no 12h'},
                {'action': 'LONG', 'timeframe': '1d', 'reason': 'breakout 1d'},
            ]
            multi = evaluate_active_strategy_multitf(self.pair, self.acc, self.gs)
        self.assertEqual(multi['action'], 'LONG')
        self.assertEqual(multi['timeframe'], '1h')
        self.assertEqual(multi['active_timeframes'], ['1h', '1d'])

        # AUTO / ALL evaluate all candidate strategies and return the first LONG/SHORT
        with patch('apps.strategies.services.TrendBreakoutStrategy.analyze', return_value={'action': 'HOLD', 'timeframe': '4h', 'reason': 'no'}), \
             patch('apps.strategies.services.MeanReversionStrategy.analyze', return_value={'action': 'SHORT', 'strategy': 'mean_reversion', 'timeframe': '4h', 'reason': 'overbought'}):
            res_all = evaluate_active_strategy(self.pair, self.acc, self.gs, timeframe='4h', strategy_mode='ALL')
        self.assertEqual(res_all['action'], 'SHORT')
        self.assertEqual(res_all['strategy'], 'mean_reversion')

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_builtin_signal_preserves_limit_entry_type(self, _mock):
        self.gs.strategy_mode = 'TREND_BREAKOUT'
        raw = {
            'action': 'LONG',
            'strategy': 'trend_breakout',
            'timeframe': '4h',
            'entry_price': 100.0,
            'stop_loss': 95.0,
            'take_profit': 110.0,
            'entry_type': 'LIMIT',
            'reason': 'limit entry',
        }
        with patch('apps.strategies.services.TrendBreakoutStrategy.analyze', return_value=raw):
            res = evaluate_active_strategy(self.pair, self.acc, self.gs, timeframe='4h')

        self.assertEqual(res['action'], 'LONG')
        self.assertEqual(res['entry_type'], 'LIMIT')

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_builtin_signal_defaults_entry_type_to_market(self, _mock):
        self.gs.strategy_mode = 'TREND_BREAKOUT'
        raw = {
            'action': 'LONG',
            'strategy': 'trend_breakout',
            'timeframe': '4h',
            'entry_price': 100.0,
            'stop_loss': 95.0,
            'take_profit': 110.0,
            'reason': 'no explicit entry type',
        }
        with patch('apps.strategies.services.TrendBreakoutStrategy.analyze', return_value=raw):
            res = evaluate_active_strategy(self.pair, self.acc, self.gs, timeframe='4h')

        self.assertEqual(res['entry_type'], 'MARKET')

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy')
    @patch('apps.strategies.studio.StrategyStudioService.evaluate_live')
    def test_studio_signal_preserves_limit_entry_type(self, mock_eval, mock_active):
        mock_active.return_value = {
            'id': 'custom_1', 'name': 'My Ensemble', 'active': True,
            'builtin': False, 'entry_type': 'LIMIT',
        }
        mock_eval.return_value = {
            'action': 'LONG', 'reason': '2/2 rules', 'entry_price': 60000,
            'stop_loss': 58500, 'entry_type': 'LIMIT',
        }

        res = evaluate_active_strategy(self.pair, self.acc, self.gs)

        self.assertEqual(res['source'], 'studio')
        self.assertEqual(res['action'], 'LONG')
        self.assertEqual(res['entry_type'], 'LIMIT')
