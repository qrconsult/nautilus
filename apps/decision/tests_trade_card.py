from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.decision.trade_card import build_trade_decision_card
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.risk.services import RiskManager


class TradeCardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_card', password='pw')
        self.acc = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.acc, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        self.policy = RiskManager.get_active_policy()
        self.policy.max_risk_per_trade_pct = Decimal('1.0')
        self.policy.save()

    def test_long_signal_produces_complete_plan_and_position_size(self):
        sig = {
            'action': 'LONG',
            'strategy_label': 'Triple SuperTrend',
            'entry_price': 60000,
            'stop_loss': 58800,
            'reason': '3/3 bull',
        }
        card = build_trade_decision_card(
            self.pair, self.acc, self.policy, sig,
            {'verdict': 'APPROVE', 'label': 'Одобрено'},
            {'mark_price': 60000, 'has_candles': True},
        )
        self.assertEqual(card['verdict'], 'LONG')
        self.assertAlmostEqual(card['plan']['risk_usd'], 50.0, places=2)
        self.assertAlmostEqual(card['plan']['stop_pct'], 2.0, places=2)
        self.assertAlmostEqual(card['plan']['size_usd'], 2500.0, places=2)
        self.assertAlmostEqual(card['plan']['tp2'], 62400.0, places=2)

    def test_veto_blocks_entry_verdict(self):
        sig = {
            'action': 'LONG',
            'strategy_label': 'Triple SuperTrend',
            'entry_price': 60000,
            'stop_loss': 58800,
            'reason': '3/3 bull',
        }
        card = build_trade_decision_card(
            self.pair, self.acc, self.policy, sig,
            {'verdict': 'VETO', 'label': 'Вето', 'reasons': ['Медвежий консенсус']},
            {'mark_price': 60000, 'has_candles': True},
        )
        self.assertEqual(card['verdict'], 'WAIT')
        self.assertIn('Вето', card['verdict_label'])

    def test_empty_snapshot_returns_safe_wait_card(self):
        card = build_trade_decision_card(
            self.pair, self.acc, self.policy,
            {'action': 'HOLD', 'reason': 'Нет свечей'}, None, {'mark_price': None},
        )
        self.assertEqual(card['verdict'], 'WAIT')
        self.assertIsNone(card['plan']['entry'])
