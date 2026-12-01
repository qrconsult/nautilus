from datetime import timedelta

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal


class SignalVerdictModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_verdict', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=5000, is_testnet=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', is_active=True,
        )
        self.proposal = TradeProposal.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', status='PENDING',
            side='LONG', entry_price=100, stop_loss_price=95,
            take_profit_price=110, size_usd=1000,
            expires_at=timezone.now() + timedelta(hours=4),
        )

    def test_defaults_and_reverse_relation(self):
        verdict = SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account,
            decision='REJECT', confidence=0.8, risk_level='HIGH',
            reasoning='Вход против режима', provider='google',
            model_name='gemini-2.5-flash', prompt_version='v1',
            input_digest='abc', input_snapshot={'pair': 'BTC/USDT:USDT'},
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        self.assertEqual(self.proposal.ai_verdict.decision, 'REJECT')
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(verdict.raw_response, '')

    def test_second_verdict_for_same_proposal_is_rejected(self):
        SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account, decision='APPROVE',
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SignalVerdict.objects.create(
                proposal=self.proposal, account=self.account, decision='REJECT',
                pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
                timeframe='1d', side='LONG',
            )

    def test_shadow_pass_is_off_by_default(self):
        self.assertFalse(SystemGlobalSettings.get_settings().ai_verdict_enabled)
