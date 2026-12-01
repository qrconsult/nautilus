import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.decision.historical_stats import HistoricalStatsService
from apps.decision.models import SignalVerdict
from apps.decision.verdicts import SignalVerdictService
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal
from apps.market_data.models import Candle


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


class VerdictInputTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_verdict_input', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=5000, is_testnet=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

        # 240 закрытых часовых свечей до отсечки с постоянной ценой 150.
        # Якорь уведён на 340 часов в прошлое, чтобы «отравленные» свечи легли
        # между created_at и текущим моментом: иначе отсечка по текущему времени
        # отсекала бы их сама, и тест не различал бы подмену now на настенные часы.
        anchor = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=340)
        self.last_ts = anchor + timedelta(hours=239)
        for i in range(240):
            self._add_candle(150, anchor + timedelta(hours=i))

        # Карточка создана через час после последней свечи: её отсечка — ровно last_ts.
        self.cutoff = self.last_ts + timedelta(hours=1)
        self.proposal = self._proposal()

        # Свечи после отсечки не должны попасть в снимок.
        for i in range(20):
            self._add_candle(9999, self.cutoff + timedelta(hours=1 + i))

    def _proposal(self, pair=None, take_profit=110, strategy='triple_supertrend', timeframe='1h'):
        created_at = getattr(self, 'cutoff', timezone.now())
        proposal = TradeProposal.objects.create(
            account=self.account,
            pair=pair or self.pair,
            mode='MANUAL',
            status='PENDING',
            side='LONG',
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=take_profit,
            size_usd=1000,
            signal={
                'strategy': strategy,
                'timeframe': timeframe,
                'signal_at': created_at.isoformat(),
            },
            expires_at=timezone.now() + timedelta(hours=4),
        )
        # auto_now_add перетирает переданное значение, поэтому ставим вручную.
        TradeProposal.objects.filter(pk=proposal.pk).update(created_at=created_at)
        proposal.refresh_from_db()
        return proposal

    def _add_candle(self, close, timestamp):
        return Candle.objects.create(
            pair=self.pair,
            timeframe='1h',
            timestamp=timestamp,
            open=close,
            high=close * 1.01,
            low=close * 0.99,
            close=close,
            volume=1,
        )

    def test_input_uses_signal_moment_not_now(self):
        # свечи 1h: до отсечки закрытие ровно 150, после — 9999
        # карточка создана через час после последней «чистой» свечи,
        # а «отравленные» лежат между created_at и текущим моментом
        snapshot = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snapshot['indicators']['close'], 150.0)

    def test_digest_is_stable_for_same_snapshot(self):
        snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            SignalVerdictService.input_digest(snap),
            SignalVerdictService.input_digest(json.loads(json.dumps(snap))),
        )

    def test_input_survives_missing_take_profit_and_no_candles(self):
        bare_pair = TradingPair.objects.create(
            exchange=self.account, symbol='NEW/USDT:USDT',
            base_asset='NEW', quote_asset='USDT', is_active=True,
        )
        proposal = self._proposal(pair=bare_pair, take_profit=None)
        snap = SignalVerdictService.build_input(proposal)  # свечей по паре нет вообще
        self.assertIsNone(snap['take_profit'])
        self.assertIsNone(snap['rr_ratio'])
        self.assertEqual(snap['indicators']['bars'], 0)

    def test_input_survives_base_rates_failure(self):
        # сбой вспомогательного сервиса не роняет вход: базовые ставки становятся заглушкой
        with patch.object(
            HistoricalStatsService, 'compute_setup_base_rates', side_effect=RuntimeError('нет истории'),
        ):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            snap['base_rates'],
            {'available': False, 'sample_size': 0, 'summary_line': ''},
        )
        self.assertEqual(snap['indicators']['close'], 150.0)

    def test_input_survives_indicator_failure(self):
        # то же для снимка индикаторов: пустой снимок вместо падения прохода
        with patch('apps.decision.verdicts.indicator_snapshot', side_effect=RuntimeError('битые свечи')):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snap['indicators']['bars'], 0)
        self.assertIsNone(snap['indicators']['close'])
        self.assertEqual(snap['side'], 'LONG')

    def test_short_rr_ratio_flips_the_denominator(self):
        # SHORT: (entry - tp) / (stop - entry) = (100 - 90) / (105 - 100) = 2.0
        # Берём карточку из setUp: на пару допускается только одна PENDING-карточка.
        short = self.proposal
        short.side = 'SHORT'
        short.take_profit_price = 90
        short.stop_loss_price = 105
        short.save()
        snap = SignalVerdictService.build_input(short)
        self.assertAlmostEqual(snap['rr_ratio'], 2.0, places=6)
