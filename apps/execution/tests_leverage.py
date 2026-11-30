"""Рекомендация плеча: спот 1x, фьючерс по риск-бюджету."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.risk.models import RiskSettings


class LeverageTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='leverage', password='secret')
        account = ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        self.spot = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT', base_asset='BTC', quote_asset='USDT',
        )
        self.swap = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        RiskSettings.objects.create(
            name='Policy', is_active=True,
            max_risk_per_trade_pct=Decimal('1.0'), max_leverage=3,
            max_position_pct=Decimal('50.0'),
        )
        self.settings = SystemGlobalSettings.get_settings()

    def test_spot_is_always_one(self):
        from apps.execution.leverage import LeverageService

        result = LeverageService.recommend(self.spot, stop_pct=0.5)
        self.assertEqual(result['leverage'], 1)
        self.assertIn('спот', result['reason'].lower())

    def test_fixed_mode_uses_configured_leverage_capped_by_policy(self):
        from apps.execution.leverage import LeverageService

        self.settings.futures_leverage_mode = 'FIXED'
        self.settings.futures_leverage = 2
        self.settings.save(update_fields=['futures_leverage_mode', 'futures_leverage'])

        result = LeverageService.recommend(self.swap, stop_pct=1.0)
        self.assertEqual(result['leverage'], 2)

    @patch('apps.market_data.tasks.ResearchGate.evaluate')
    def test_proposal_stores_recommended_leverage(self, mock_gate):
        from apps.market_data.tasks import _create_manual_signal_proposal

        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        self.settings.futures_leverage_mode = 'FIXED'
        self.settings.futures_leverage = 2
        self.settings.save(update_fields=['futures_leverage_mode', 'futures_leverage'])

        signal = {
            'action': 'LONG', 'strategy': 'triple_supertrend', 'timeframe': '4h',
            'entry_price': 100.0, 'stop_loss': 99.5, 'take_profit': 101.0,
            'reason': 'test',
        }
        proposal, _, _ = _create_manual_signal_proposal(
            self.swap.exchange, self.swap, signal,
        )

        self.assertEqual(proposal.signal['recommended_leverage'], 2)
        self.assertIn('FIXED', proposal.signal['leverage_reason'])

    def test_open_position_uses_and_clamps_leverage(self):
        from apps.execution.services import ExecutionEngine

        pos = ExecutionEngine.open_position(
            account=self.swap.exchange, pair=self.swap, side='LONG',
            size_usd=Decimal('100.00'), entry_price=Decimal('100.00'),
            stop_loss_price=Decimal('99.50'), mode='MANUAL', leverage=2,
        )
        self.assertEqual(pos.leverage, 2)

        capped = ExecutionEngine.open_position(
            account=self.swap.exchange, pair=self.swap, side='LONG',
            size_usd=Decimal('100.00'), entry_price=Decimal('100.00'),
            stop_loss_price=Decimal('99.50'), mode='MANUAL', leverage=99,
        )
        self.assertEqual(capped.leverage, 3)

    def test_annotation_shows_recommended_leverage(self):
        from apps.execution.models import TradeProposal
        from apps.execution.views import _annotate_proposal
        from django.utils import timezone
        from datetime import timedelta

        proposal = TradeProposal.objects.create(
            account=self.swap.exchange, pair=self.swap, mode='MANUAL', side='LONG',
            size_usd=Decimal('100.00'), entry_price=Decimal('100.00'),
            stop_loss_price=Decimal('99.50'), take_profit_price=Decimal('101.00'),
            signal={
                'strategy': 'triple_supertrend', 'timeframe': '4h',
                'recommended_leverage': 2, 'leverage_reason': 'FIXED: задано 2x',
            },
            expires_at=timezone.now() + timedelta(hours=4),
        )
        annotated = _annotate_proposal(proposal, account=self.swap.exchange)
        self.assertIn('Плечо: 2x', annotated['leverage_hint'])

    def test_auto_mode_uses_risk_over_stop_distance(self):
        from apps.execution.leverage import LeverageService

        self.settings.futures_leverage_mode = 'AUTO'
        self.settings.save(update_fields=['futures_leverage_mode'])

        # риск 1% / стоп 0,5% = 2x
        result = LeverageService.recommend(self.swap, stop_pct=0.5)
        self.assertEqual(result['leverage'], 2)
        # риск 1% / стоп 2% = 0,5x → минимум 1x
        result = LeverageService.recommend(self.swap, stop_pct=2.0)
        self.assertEqual(result['leverage'], 1)
