import re
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.core.models import SystemHeartbeat
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine
from apps.execution.streaming import RealtimeMonitor
from apps.market_data.models import Candle, DerivativesMetric
from apps.market_data.tasks import run_market_data_scheduler
from apps.risk.models import RiskSettings
from apps.strategies.models import RadarSnapshot, SignalPlanLink, SignalValidation
from apps.strategies.services import (
    MeanReversionStrategy,
    TrendBreakoutStrategy,
    TripleSuperTrendStrategy,
    VolatilitySqueezeStrategy,
)
from apps.strategies.snapshots import RadarSnapshotService
from scheduler_safety.tests.isolation_guard import (
    reset_scheduler_env,
    restore_scheduler_env,
    snapshot_scheduler_env,
)


def validated_signal(pair, strategy, params):
    from apps.strategies.dsr import TRIALS_MULTIPLICITY
    from apps.strategies.gate import ResearchGate
    from apps.strategies.models import SignalValidation
    params = dict(params, max_hold_bars=24)
    SignalValidation.objects.create(
        pair=pair, strategy=strategy, timeframe='4h', engine_version=ResearchGate.ENGINE_VERSION,
        data_end=timezone.now(), status='PASSED', oos_trades=100, oos_net_return_pct=5,
        deflated_sharpe_trials=TRIALS_MULTIPLICITY, deflated_sharpe_multiplicity=0.99,
        params=params, folds=1, fold_results=[{'params': params}],
    )
    return {'strategy': strategy, 'timeframe': '4h', 'params': params,
            'signal_at': (timezone.now() - timedelta(hours=4)).isoformat()}


class SignalCoPilotTests(TestCase):
    def setUp(self):
        # Django test runner loads the local .env (lease mode/enrollment),
        # unlike pytest conftest. Reset scheduler env for these signal-logic
        # tests so direct scheduler calls use the sanctioned test-only opt-out.
        self._scheduler_env = snapshot_scheduler_env()
        reset_scheduler_env(allow_unguarded=True)
        self.addCleanup(restore_scheduler_env, self._scheduler_env)
        self.user = User.objects.create_user(username="trader", password="secret")
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Signals",
            exchange_id="bybit",
            balance_usdt=Decimal("2000.00"),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        RiskSettings.objects.create(
            name="Default",
            is_active=True,
            max_risk_per_trade_pct=Decimal("1.0"),
            max_position_pct=Decimal("50.0"),
            max_leverage=3,
            max_open_positions=5,
            max_daily_drawdown_pct=Decimal("10.0"),
        )

    def _seed_4h_uptrend_with_fresh_flip(self, count: int = 240):
        """
        Создаёт 240 закрытых 4h свечей выше EMA200 с небольшим откатом и резким пробоем вверх
        на последней свече, чтобы TripleSuperTrendStrategy зафиксировал свежий разворот 3/3.
        """
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        now = now.replace(hour=(now.hour // 4) * 4)
        end_ts = now - timedelta(hours=8)  # гарантированно закрытая 4h свеча
        start_ts = end_ts - timedelta(hours=4 * (count - 1))

        candles = []
        price = 50000.0
        for idx in range(count):
            ts = start_ts + timedelta(hours=4 * idx)
            if idx < count - 20:
                # Стабильный рост для прогрева EMA200 далеко ниже цены
                price = 50000.0 + idx * 140.0
                hi, lo = price + 220.0, price - 220.0
            elif idx < count - 1:
                # Управляемый откат вниз (переворачивает линии SuperTrend в -1, но остаётся выше EMA200)
                drop_step = idx - (count - 20)
                price = 80800.0 - drop_step * 260.0
                hi, lo = price + 150.0, price - 150.0
            else:
                # Резкий импульс вверх на последней свече -> 3/3 SuperTrend вверх
                price = 84500.0
                hi, lo = 84800.0, 81000.0
            candles.append(Candle(
                pair=self.pair,
                timeframe="4h",
                timestamp=ts,
                event_timestamp=ts,
                collection_timestamp=ts,
                source_exchange="bybit",
                status="OK",
                schema_ingestion_version="candle-contract-v1",
                open=Decimal(f"{price - 50:.2f}"),
                high=Decimal(f"{hi:.2f}"),
                low=Decimal(f"{lo:.2f}"),
                close=Decimal(f"{price:.2f}"),
                volume=Decimal("1000.0"),
            ))
        Candle.objects.bulk_create(candles)
        now_dm = timezone.now()
        DerivativesMetric.objects.create(
            pair=self.pair,
            timestamp=now_dm,
            event_timestamp=now_dm,
            collection_timestamp=now_dm,
            source_exchange="bybit",
            status="OK",
            schema_ingestion_version="deriv-snapshot-contract-v1",
            spot_status="OK",
            mark_status="OK",
            funding_status="OK",
            oi_status="OK",
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("5000.0"),
            open_interest_usd=Decimal("500000000"),
            mark_price=Decimal("84500.00"),
            spot_price=Decimal("84500.00"),
        )

    def test_triple_supertrend_insufficient_data_returns_hold(self):
        sig = TripleSuperTrendStrategy().analyze(self.pair.symbol, account=self.account)
        self.assertEqual(sig['action'], 'HOLD')
        self.assertEqual(sig['strategy'], 'triple_supertrend')

    def test_triple_supertrend_generates_long_with_trailing_ladder(self):
        self._seed_4h_uptrend_with_fresh_flip()
        sig = TripleSuperTrendStrategy().analyze(self.pair.symbol, account=self.account)
        self.assertEqual(sig['action'], 'LONG', msg=f"Ожидался LONG, получено: {sig}")
        self.assertEqual(sig['timeframe'], '4h')
        self.assertEqual(sig['step_r'], 1.0)
        self.assertGreater(len(sig['trailing_ladder']), 0)
        self.assertEqual(sig['trailing_ladder'][0]['label'], 'БУ (0R)')
        self.assertLess(sig['stop_loss'], sig['entry_price'])

    @patch("apps.decision.telegram.TelegramNotifier.send_position_alert")
    def test_manual_position_stepped_trailing_and_stop_hit_without_api_keys(self, mock_tg):
        # API-ключи пустые, приватный шлюз вызываться не должен
        with patch("apps.execution.services.ExchangeGateway") as mock_gw:
            pos = ExecutionEngine.open_position(
                account=self.account,
                pair=self.pair,
                side="LONG",
                size_usd=Decimal("300.00"),
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("95.00"),
                mode="MANUAL",
                trailing_step_r=Decimal("1.0"),
                strategy_name="triple_supertrend",
            )
            mock_gw.assert_not_called()

        self.assertEqual(pos.mode, "MANUAL")
        self.assertEqual(pos.initial_stop_price, Decimal("95.00"))
        self.assertEqual(pos.trailing_step_r, Decimal("1.00"))

        # +1.0R (105.00) -> перенос стопа в БУ (100.00) + Telegram TRAILING_STEP
        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal("105.00")}, modes={"MANUAL"},
        )
        pos.refresh_from_db()
        self.assertEqual(pos.stop_loss_price, Decimal("100.00"))
        self.assertEqual(mock_tg.call_count, 1)
        self.assertEqual(mock_tg.call_args.args[1], "TRAILING_STEP")

        # +2.0R (110.00) -> перенос стопа в +1R (105.00) + Telegram TRAILING_STEP
        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal("110.00")}, modes={"MANUAL"},
        )
        pos.refresh_from_db()
        self.assertEqual(pos.stop_loss_price, Decimal("105.00"))
        self.assertEqual(mock_tg.call_count, 2)

        # Касание стопа 105.00 -> локальное закрытие без проскальзывания + Telegram STOP_HIT
        ExecutionEngine.update_positions_trailing(
            self.account, {self.pair.symbol: Decimal("105.00")}, modes={"MANUAL"},
        )
        pos.refresh_from_db()
        self.assertEqual(pos.status, "CLOSED")
        self.assertEqual(pos.current_price, Decimal("105.00"))
        self.assertEqual(mock_tg.call_count, 3)
        self.assertEqual(mock_tg.call_args.args[1], "STOP_HIT")

    @patch("apps.decision.telegram.TelegramNotifier.send_position_alert")
    def test_realtime_monitor_tracks_manual_positions_on_public_ticks(self, mock_tg):
        pos = ExecutionEngine.open_position(
            account=self.account,
            pair=self.pair,
            side="LONG",
            size_usd=Decimal("300.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("96.00"),
            mode="MANUAL",
            trailing_step_r=Decimal("1.0"),
        )
        RealtimeMonitor.handle_ticker(
            self.account, {"symbol": self.pair.symbol, "last": "104.50"},
        )  # > +1R
        pos.refresh_from_db()
        self.assertEqual(pos.stop_loss_price, Decimal("100.00"))
        mock_tg.assert_called_once()

    def test_close_manual_position_rejects_non_manual(self):
        pos = ExecutionEngine.open_position(
            account=self.account,
            pair=self.pair,
            side="LONG",
            size_usd=Decimal("300.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            mode="PAPER",
        )
        with self.assertRaises(ValueError):
            ExecutionEngine.close_manual_position(pos, exit_price=Decimal("102.00"))

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_scheduler_in_signals_mode_creates_manual_proposal_never_auto_opens(
        self, mock_collector_cls, mock_tg, mock_gate,
    ):
        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save()

        self._seed_4h_uptrend_with_fresh_flip()
        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0

        run_market_data_scheduler()

        self.assertEqual(Position.objects.count(), 0)
        proposals = TradeProposal.objects.filter(account=self.account, pair=self.pair, status="PENDING")
        self.assertEqual(proposals.count(), 1)
        prop = proposals.first()
        self.assertEqual(prop.mode, "MANUAL")
        self.assertEqual(prop.side, "LONG")
        self.assertGreater(prop.size_usd, Decimal("0"))
        self.assertEqual(prop.signal.get("strategy"), "triple_supertrend")
        self.assertEqual(prop.signal.get("step_r"), 1.0)
        mock_tg.assert_called_once()

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.evaluate_active_strategy")
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_studio_active_signal_uses_studio_rules_gate(
        self, mock_collector_cls, mock_eval_strategy, mock_tg, mock_gate,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "STUDIO_ACTIVE"
        gs.save()

        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_eval_strategy.return_value = {
            'pair': self.pair.symbol,
            'action': 'LONG',
            'strategy': 'preset_triple_st',
            'strategy_label': 'Triple SuperTrend',
            'source': 'studio',
            'timeframe': '4h',
            'entry_price': 100.0,
            'stop_loss': 95.0,
            'take_profit': 110.0,
            'stop_pct': 5.0,
            'step_r': 1.0,
            'reason': 'test studio signal',
        }
        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')

        run_market_data_scheduler()

        self.assertEqual(mock_gate.call_args.kwargs.get('strategy'), 'studio_rules')
        self.assertEqual(TradeProposal.objects.count(), 1)

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_research_gate_blocks_signal_card_creation(
        self, mock_collector_cls, mock_tg, mock_gate,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save()

        self._seed_4h_uptrend_with_fresh_flip()
        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_gate.return_value = SimpleNamespace(
            allowed=False, reason="Нет ни одного бэктеста для этой пары.",
        )

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.count(), 0)
        mock_tg.assert_not_called()

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_research_only_account_creates_card_without_gate(
        self, mock_collector_cls, mock_tg, mock_gate,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save()
        self.account.research_only = True
        self.account.save(update_fields=["research_only"])

        self._seed_4h_uptrend_with_fresh_flip()
        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_gate.return_value = SimpleNamespace(
            allowed=False, reason="Нет ни одного бэктеста для этой пары.",
        )

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.count(), 1)
        mock_gate.assert_not_called()

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_non_research_account_still_goes_through_gate(
        self, mock_collector_cls, mock_gate,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save()
        self.account.research_only = False
        self.account.save(update_fields=["research_only"])

        self._seed_4h_uptrend_with_fresh_flip()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = (
            DerivativesMetric.objects.filter(pair=self.pair).first()
        )
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_gate.return_value = SimpleNamespace(
            allowed=False, reason="Нет ни одного бэктеста для этой пары.",
        )

        run_market_data_scheduler()

        self.assertEqual(TradeProposal.objects.count(), 0)
        mock_gate.assert_called()

    @patch("apps.market_data.tasks.Orchestrator.evaluate")
    @patch("apps.market_data.tasks.LLMSanityChecker.evaluate_signal")
    @patch("apps.market_data.tasks.evaluate_active_strategy")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_research_only_account_is_forced_to_paper_in_autopilot(
        self, mock_collector_cls, mock_tg, mock_eval, mock_llm, mock_orch,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "HYBRID"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.allow_live_trading = True
        gs.save()
        self.account.research_only = True
        self.account.save(update_fields=["research_only"])
        profile = UserTradingProfile.objects.get(user=self.user)
        profile.trading_mode = "LIVE"
        profile.is_autopilot_enabled = True
        profile.save(update_fields=["trading_mode", "is_autopilot_enabled"])

        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = (
            DerivativesMetric.objects.filter(pair=self.pair).first()
        )
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_orch.return_value = {
            "paths": [{
                "path": "DIRECTIONAL", "status": "READY", "allocation_pct": 25.0,
                "reason": "тест",
            }],
            "allocated_pct": 25.0, "cash_pct": 75.0, "regime": "TREND",
        }
        mock_eval.return_value = {
            "action": "LONG", "strategy": "triple_supertrend", "timeframe": "4h",
            "entry_price": 50000.0, "stop_loss": 49000.0, "take_profit": 52000.0,
            "reason": "тест", "signal_at": "2026-12-01T00:00:00+00:00",
        }
        mock_llm.return_value = SimpleNamespace(is_approved=True, available=True)

        run_market_data_scheduler()

        proposal = TradeProposal.objects.filter(account=self.account).first()
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.mode, "PAPER")

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.market_data.tasks.Orchestrator.evaluate")
    @patch("apps.market_data.tasks.LLMSanityChecker.evaluate_signal")
    @patch("apps.market_data.tasks.evaluate_active_strategy")
    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_regular_account_keeps_live_mode_in_autopilot(
        self, mock_collector_cls, mock_tg, mock_eval, mock_llm, mock_orch, mock_gate,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "HYBRID"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.allow_live_trading = True
        gs.save()
        self.account.research_only = False
        self.account.save(update_fields=["research_only"])
        profile = UserTradingProfile.objects.get(user=self.user)
        profile.trading_mode = "LIVE"
        profile.is_autopilot_enabled = True
        profile.save(update_fields=["trading_mode", "is_autopilot_enabled"])

        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = (
            DerivativesMetric.objects.filter(pair=self.pair).first()
        )
        mock_collector.fetch_and_save_candles.return_value = 0
        mock_orch.return_value = {
            "paths": [{
                "path": "DIRECTIONAL", "status": "READY", "allocation_pct": 25.0,
                "reason": "тест",
            }],
            "allocated_pct": 25.0, "cash_pct": 75.0, "regime": "TREND",
        }
        mock_eval.return_value = {
            "action": "LONG", "strategy": "triple_supertrend", "timeframe": "4h",
            "entry_price": 50000.0, "stop_loss": 49000.0, "take_profit": 52000.0,
            "reason": "тест", "signal_at": "2026-12-01T00:00:00+00:00",
        }
        mock_llm.return_value = SimpleNamespace(is_approved=True, available=True)
        mock_gate.return_value = SimpleNamespace(allowed=True, reason="бэктест пройден")

        run_market_data_scheduler()

        proposal = TradeProposal.objects.filter(account=self.account).first()
        self.assertIsNotNone(proposal)
        self.assertEqual(proposal.mode, "LIVE")

    def test_signals_desk_shows_working_set_block(self):
        from apps.strategies.models import SignalPlanLink

        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Рабочий набор")
        rows = resp.context["plan_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], self.pair.symbol)
        self.assertEqual(rows[0]["timeframe"], "1d")
        self.assertFalse(rows[0]["gate_allowed"])
        self.assertIn("бэктест", rows[0]["gate_reason"].lower())

    def test_signals_desk_warns_when_working_set_mode_is_off(self):
        # Блок набора не должен обещать «торгуются только эти связки», пока
        # режим WATCHLIST не включён: при AUTO система оценивает весь рынок,
        # и карточки по связкам плана не создаются.
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.models import SignalPlanLink

        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'AUTO'
        gs.save(update_fields=['strategy_mode'])
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Режим набора не включён")
        self.assertNotContains(resp, "Торгуются только эти связки")

    def test_signals_desk_confirms_working_set_when_mode_is_on(self):
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.models import SignalPlanLink

        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'WATCHLIST'
        gs.save(update_fields=['strategy_mode'])
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Торгуются только эти связки")
        self.assertNotContains(resp, "Режим набора не включён")

    def test_signals_desk_counts_live_trades_per_link(self):
        from apps.strategies.models import SignalPlanLink

        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        base = dict(
            account=self.account, pair=self.pair, side='LONG',
            size_usd=Decimal('100'), entry_price=Decimal('100'),
            stop_loss_price=Decimal('95'), expires_at=timezone.now(),
            status='EXPIRED',
            signal={'strategy': 'trend_breakout', 'timeframe': '1d'},
        )
        # Две сделки в плюс, одна в минус — это и есть живые сделки.
        TradeProposal.objects.create(
            **base, outcome_status='TP_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('20'), outcome_r=2.0,
        )
        TradeProposal.objects.create(
            **base, outcome_status='TRAILING_PROFIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('10'), outcome_r=1.0,
        )
        TradeProposal.objects.create(
            **base, outcome_status='SL_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('-10'), outcome_r=-1.0,
        )
        # Дубль карточки, отказ риска и ошибка исполнения — не сделки.
        TradeProposal.objects.create(
            **base, outcome_status='SL_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('-10'), outcome_r=-1.0,
            outcome_failure_reason='DUPLICATE',
        )
        TradeProposal.objects.create(
            **base, outcome_status='NOT_FILLED', outcome_is_final=True,
            outcome_failure_reason='INVALID_RISK',
        )
        TradeProposal.objects.create(
            **base, outcome_status='NOT_FILLED', outcome_is_final=True,
            outcome_failure_reason='EXEC_ERROR',
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        row = resp.context["plan_rows"][0]
        self.assertEqual(row["live_trades"], 3)
        self.assertEqual(row["live_wins"], 2)
        self.assertEqual(row["live_losses"], 1)
        self.assertEqual(row["live_profit_factor"], 3.0)
        self.assertEqual(row["progress_30_pct"], 10)
        self.assertEqual(row["progress_100_pct"], 3)
        self.assertContains(resp, "Живых сделок")

    def test_signals_desk_warns_when_worker_runs_stale_code(self):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={
                'last_seen': timezone.now(),
                'details': {
                    'state': 'ok', 'source': 'worker', 'pid': 4242,
                    'git_commit': 'deadbeef1234', 'workdir': 'D:\\other\\copy',
                },
            },
        )
        self.client.force_login(self.user)

        with patch('apps.core.scheduler_worker.pid_alive', return_value=True):
            resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(resp.context["process_stale"])
        self.assertContains(resp, "старой версии кода")
        self.assertContains(resp, "deadbeef1234")

    def test_signals_desk_hides_stale_banner_when_process_is_not_running(self):
        # Процесс остановлен, в базе осталась последняя запись с прежним
        # коммитом. Экран не должен говорить «работает на старой версии».
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={
                'last_seen': timezone.now() - timedelta(minutes=40),
                'details': {
                    'state': 'running', 'source': 'worker', 'pid': 4242,
                    'git_commit': 'deadbeef1234', 'workdir': 'D:\\other\\copy',
                },
            },
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context["process_stale"])
        self.assertNotContains(resp, "старой версии кода")

    def test_signals_desk_plan_rows_empty_without_links(self):
        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["plan_rows"], [])
        self.assertIsNone(resp.context["plan_other_account"])
        reason = resp.context["passed_empty_reason"]
        self.assertIsNotNone(reason)
        self.assertEqual(reason["code"], "no_plan_links")
        self.assertIn("не включена ни одна связка", reason["detail"])
        self.assertEqual(reason["action_url"], f"/signals/?account_id={self.account.id}&tab=observed")
        self.assertContains(resp, 'data-reason-code="no_plan_links"')
        self.assertContains(resp, "tab=observed")

    def test_signals_desk_points_to_account_that_holds_the_plan(self):
        from apps.strategies.models import SignalPlanLink

        research = ExchangeAccount.objects.create(
            user=self.user,
            name="Research Binance",
            exchange_id="binance",
            balance_usdt=Decimal("0.00"),
            is_testnet=False,
            research_only=True,
            is_active=True,
        )
        research_pair = TradingPair.objects.create(
            exchange=research,
            symbol="ETH/USDT:USDT",
            base_asset="ETH",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        SignalPlanLink.objects.create(
            pair=research_pair, strategy="trend_breakout", timeframe="1d",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["plan_rows"], [])
        self.assertEqual(resp.context["plan_other_account"], research)
        self.assertEqual(resp.context["passed_empty_reason"]["code"], "no_plan_links")
        self.assertIn(research.name, resp.context["passed_empty_reason"]["detail"])
        self.assertIn(f"account_id={research.id}", resp.context["passed_empty_reason"]["action_url"])
        self.assertIn("tab=passed", resp.context["passed_empty_reason"]["action_url"])
        self.assertContains(resp, "Рабочий набор настроен на счёте")
        self.assertContains(resp, f"?account_id={research.id}")

    def test_signals_desk_passed_empty_reason_no_validation(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy="trend_breakout", timeframe="1d",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=passed")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["passed"], [])
        reason = resp.context["passed_empty_reason"]
        self.assertEqual(reason["code"], "no_validation")
        self.assertIn("walk-forward", reason["detail"])
        self.assertIn("SignalValidation", reason["detail"])
        self.assertContains(resp, 'data-reason-code="no_validation"')
        self.assertContains(resp, f"/research/?account_id={self.account.id}")

    def test_signals_desk_passed_empty_reason_validation_failed(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy="trend_breakout", timeframe="1d",
        )
        SignalValidation.objects.create(
            pair=self.pair,
            strategy="trend_breakout",
            timeframe="1d",
            engine_version="wf-v1",
            data_end=timezone.now(),
            status="FAILED",
            failure_reason="OOS отрицательный",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=passed")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["passed"], [])
        reason = resp.context["passed_empty_reason"]
        self.assertEqual(reason["code"], "validation_failed")
        self.assertIn("OOS отрицательный", reason["detail"])
        self.assertIn("PASSED 0 из 1", reason["detail"])
        self.assertContains(resp, 'data-reason-code="validation_failed"')

    def test_signals_desk_passed_empty_reason_gate_rejected(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy="trend_breakout", timeframe="1d",
        )
        SignalValidation.objects.create(
            pair=self.pair,
            strategy="trend_breakout",
            timeframe="1d",
            engine_version="wf-v1",
            data_end=timezone.now(),
            status="PASSED",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=passed")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["passed"], [])
        reason = resp.context["passed_empty_reason"]
        self.assertEqual(reason["code"], "gate_rejected")
        self.assertIn("Research Gate", reason["detail"])
        self.assertContains(resp, 'data-reason-code="gate_rejected"')

    def test_passed_empty_reason_is_none_when_passed_exists(self):
        from apps.execution.views import _signals_passed_empty_reason

        reason = _signals_passed_empty_reason(
            self.account, [], None, {"passed": [{"obj": object()}]}, [],
        )

        self.assertIsNone(reason)

    def test_signals_breakdown_contract_and_overlap(self):
        from apps.execution.views import _signals_breakdown
        from types import SimpleNamespace

        pending_1 = SimpleNamespace(pk=101)
        pending_2 = SimpleNamespace(pk=102)
        pending_3 = SimpleNamespace(pk=103)
        passed_1 = SimpleNamespace(pk=104)
        groups = {
            "passed": [{"obj": passed_1}],
            "observed": [
                {"obj": pending_2},
                {"obj": None},
                {"obj": None},
            ],
        }

        breakdown = _signals_breakdown(
            [pending_1, pending_2, pending_3], groups,
        )

        self.assertEqual(breakdown["pending_total"], 3)
        self.assertEqual(breakdown["passed_total"], 1)
        self.assertEqual(breakdown["observed_cards_total"], 1)
        self.assertEqual(breakdown["radar_ideas_total"], 2)
        self.assertEqual(breakdown["observed_total"], 3)
        self.assertEqual(
            breakdown["observed_total"],
            breakdown["observed_cards_total"] + breakdown["radar_ideas_total"],
        )
        self.assertEqual(breakdown["pending_observed_overlap"], 1)
        self.assertEqual(breakdown["pending_passed_overlap"], 0)

    def test_signals_page_separates_categories_and_overlap(self):
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("100.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            signal={"strategy": "trend_breakout", "timeframe": "4h", "params": {}},
            expires_at=timezone.now() + timedelta(hours=4),
            status="PENDING",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=observed")

        self.assertEqual(resp.status_code, 200)
        breakdown = resp.context["signal_breakdown"]
        self.assertEqual(breakdown["pending_total"], 1)
        self.assertEqual(breakdown["passed_total"], 0)
        self.assertEqual(breakdown["observed_cards_total"], 1)
        self.assertEqual(breakdown["pending_observed_overlap"], 1)
        self.assertEqual(
            breakdown["observed_total"],
            breakdown["observed_cards_total"] + breakdown["radar_ideas_total"],
        )
        self.assertContains(resp, 'id="signalBreakdown"')
        self.assertContains(resp, 'data-pending-total="1"')
        self.assertContains(resp, 'data-observed-cards-total="1"')
        self.assertContains(resp, 'data-pending-observed-overlap="1"')
        self.assertContains(resp, 'id="radarIdeasSection"')
        self.assertContains(resp, "Total Observed")
        self.assertContains(resp, "независимые категории")

    def test_signals_kpi_uses_radar_action_label_and_semantics(self):
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "LONG/SHORT радара")
        self.assertNotContains(resp, "Готовых входов")
        self.assertContains(resp, "действие радара, не Passed")
        self.assertContains(resp, "не карточки, прошедшие проверку Research Gate")
        self.assertIn("signals", resp.context["radar_counts"])
        self.assertIn("total", resp.context["radar_counts"])

    def test_signals_counter_reports_cards_radar_and_total_observed(self):
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("100.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            signal={"strategy": "trend_breakout", "timeframe": "4h", "params": {}},
            expires_at=timezone.now() + timedelta(hours=4),
            status="PENDING",
        )
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=observed")

        self.assertEqual(resp.status_code, 200)
        breakdown = resp.context["signal_breakdown"]
        html = resp.content.decode("utf-8")
        self.assertIn('id="activeSignalsCountBadge"', html)
        self.assertIn('data-tab="observed"', html)
        self.assertIn('data-cards-total="1"', html)
        self.assertIn(f'data-radar-ideas-total="{breakdown["radar_ideas_total"]}"', html)
        self.assertIn(f'data-observed-total="{breakdown["observed_total"]}"', html)
        self.assertIn("Карточки: 1 из 1", html)
        self.assertIn("Radar Ideas:", html)
        self.assertIn("Total Observed:", html)
        self.assertIn("Pending и Observed cards пересекаются", html)
        self.assertNotIn("Показано 1 из 1", html)

    def test_signals_counter_empty_list_has_no_misleading_badge(self):
        self.client.force_login(self.user)

        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=passed")

        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('id="signalBreakdown"', html)
        self.assertNotIn('id="activeSignalsCountBadge"', html)
        self.assertNotIn("Показано 0 из 0", html)
        self.assertIn('id="passedEmptyReason"', html)

    def _create_radar_snapshot(self, symbol, mode, tf_reason="TF_REASON_MARKER"):
        pair = TradingPair.objects.create(
            exchange=self.account,
            symbol=symbol,
            base_asset=symbol.split("/")[0],
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        RadarSnapshot.objects.create(
            account=self.account,
            pair=pair,
            strategy_mode=mode,
            action="HOLD",
            timeframe="1d",
            computed_at=timezone.now(),
            scan_payload={
                "action": "HOLD",
                "strategy": "trend_breakout",
                "strategy_label": "Trend Breakout",
                "timeframe": "1d",
                "reason": "test hold",
                "tf_matrix": [
                    {
                        "tf_display": "1h",
                        "action": "HOLD",
                        "strategy_label": "Trend Breakout",
                        "reason": tf_reason,
                    },
                ],
            },
        )
        return pair

    @patch("apps.execution.views.LIVE_SCANS_PAGE_SIZE", new=2)
    def test_signals_live_scans_server_pagination_preserves_rows_and_totals(self):
        mode = (SystemGlobalSettings.get_settings().strategy_mode or "AUTO").upper()
        pairs = [self.pair]
        pairs.append(self._create_radar_snapshot("AAA/USDT:USDT", mode))
        pairs.append(self._create_radar_snapshot("ZZZ/USDT:USDT", mode))
        self.client.force_login(self.user)

        resp1 = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy={mode}&radar_tf=ALL&tab=observed"
        )
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.context["live_scans_total"], 3)
        self.assertEqual(resp1.context["live_scans_pages"], 2)
        self.assertEqual(resp1.context["live_scans_page"], 1)
        self.assertEqual(len(resp1.context["live_scans"]), 2)
        self.assertEqual(resp1.context["radar_counts"]["total"], 3)
        html1 = resp1.content.decode("utf-8")
        self.assertIn("Строки радара: 2 из 3", html1)
        self.assertIn("страница 1 из 2", html1)
        self.assertIn("lr_page=2", html1)

        resp2 = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy={mode}&radar_tf=ALL&tab=observed&lr_page=2"
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.context["live_scans_page"], 2)
        self.assertEqual(len(resp2.context["live_scans"]), 1)
        all_pair_ids = [
            r["pair"].id for r in resp1.context["live_scans"] + resp2.context["live_scans"]
        ]
        self.assertEqual(sorted(all_pair_ids), sorted(p.id for p in pairs))
        self.assertEqual(len(all_pair_ids), len(set(all_pair_ids)))

        clamped = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy={mode}&radar_tf=ALL&lr_page=999"
        )
        self.assertEqual(clamped.context["live_scans_page"], 2)
        invalid = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy={mode}&radar_tf=ALL&lr_page=bad"
        )
        self.assertEqual(invalid.context["live_scans_page"], 1)
        passed = self.client.get(
            f"/signals/?account_id={self.account.id}&tab=passed&radar_strategy={mode}"
            "&radar_tf=ALL&side_filter=LONG"
        )
        self.assertEqual(passed.status_code, 200)
        self.assertEqual(passed.context["live_scans_total"], 3)
        self.assertEqual(len(passed.context["live_scans"]), 2)
        self.assertContains(passed, "страница 1 из 2")
        self.assertContains(passed, "side_filter=LONG")

    def test_signals_scan_details_are_lazy_loaded_and_access_scoped(self):
        mode = (SystemGlobalSettings.get_settings().strategy_mode or "AUTO").upper()
        self._create_radar_snapshot("LAZY/USDT:USDT", mode, tf_reason="LAZY_DETAIL_MARKER")
        self.client.force_login(self.user)

        page = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy={mode}&radar_tf=ALL&tab=observed"
        )
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("Подробно по ТФ (1h–24h)", html)
        self.assertIn("data-scan-details-url", html)
        self.assertNotIn("LAZY_DETAIL_MARKER", html)

        fragment = self.client.get(
            f"/signals/?fragment=scan-details&account_id={self.account.id}&pair_id={self.pair.id}"
            f"&radar_strategy={mode}&radar_tf=ALL&strategy=trend_breakout&timeframe=1d"
        )
        self.assertEqual(fragment.status_code, 200)
        # self.pair has no snapshot in this test; the disposable pair does.
        lazy_pair = TradingPair.objects.get(exchange=self.account, symbol="LAZY/USDT:USDT")
        fragment = self.client.get(
            f"/signals/?fragment=scan-details&account_id={self.account.id}&pair_id={lazy_pair.id}"
            f"&radar_strategy={mode}&radar_tf=ALL&strategy=trend_breakout&timeframe=1d"
        )
        self.assertEqual(fragment.status_code, 200)
        self.assertIn("LAZY_DETAIL_MARKER", fragment.content.decode("utf-8"))

        foreign = User.objects.create_user(username="foreign", password="pw")
        self.client.force_login(foreign)
        denied = self.client.get(
            f"/signals/?fragment=scan-details&account_id={self.account.id}&pair_id={lazy_pair.id}"
            f"&radar_strategy={mode}&radar_tf=ALL"
        )
        self.assertEqual(denied.status_code, 404)

    def _create_archived_proposal(self, status, outcome_status, pnl, hours_ago):
        now = timezone.now()
        return TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("100.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            status=status,
            signal={"strategy": "triple_supertrend", "timeframe": "4h"},
            expires_at=now - timedelta(hours=hours_ago),
            decided_at=now - timedelta(hours=hours_ago),
            outcome_status=outcome_status,
            outcome_mode="SIMULATED",
            outcome_is_final=outcome_status in (
                "TP_HIT", "SL_HIT", "BREAKEVEN", "TRAILING_PROFIT",
                "TIME_EXIT_WIN", "TIME_EXIT_LOSS",
            ),
            outcome_pnl_usd=pnl,
        )

    @patch("apps.execution.views.ARCHIVE_PAGE_SIZE", new=2)
    def test_archive_server_pagination_filters_and_full_stats(self):
        created = [
            self._create_archived_proposal("CONFIRMED", "TP_HIT", Decimal("10"), 1),
            self._create_archived_proposal("EXPIRED", "SL_HIT", Decimal("-5"), 2),
            self._create_archived_proposal("REJECTED", "NO_DATA", None, 3),
            self._create_archived_proposal("EXPIRED", "BREAKEVEN", Decimal("0"), 4),
            self._create_archived_proposal("FAILED", "TP_HIT", Decimal("2"), 5),
        ]
        self.client.force_login(self.user)

        page1 = self.client.get(
            f"/signals/?account_id={self.account.id}&tab=observed"
            "&radar_tf=1h&radar_strategy=AUTO&side_filter=LONG&archive_page=1"
        )
        self.assertEqual(page1.status_code, 200)
        self.assertEqual(page1.context["archive_stats"]["total_archived"], 5)
        self.assertEqual(page1.context["archive_filtered_total"], 5)
        self.assertEqual(page1.context["archive_pages"], 3)
        self.assertEqual(page1.context["archive_page"], 1)
        self.assertEqual(len(page1.context["archived_proposals"]), 2)
        html1 = page1.content.decode("utf-8")
        self.assertIn("Показано 1–2 из 5", html1)
        self.assertIn("Страница 1 из 3", html1)
        self.assertIn("archive_page=2", html1)
        self.assertIn("side_filter=LONG", html1)

        page2 = self.client.get(
            f"/signals/?account_id={self.account.id}&tab=observed"
            "&radar_tf=1h&radar_strategy=AUTO&side_filter=LONG&archive_page=2"
        )
        self.assertEqual(page2.context["archive_stats"]["total_archived"], 5)
        self.assertEqual(page2.context["archive_page"], 2)
        self.assertEqual(len(page2.context["archived_proposals"]), 2)
        page3 = self.client.get(
            f"/signals/?account_id={self.account.id}&archive_page=3"
        )
        self.assertEqual(page3.context["archive_page"], 3)
        self.assertEqual(len(page3.context["archived_proposals"]), 1)
        all_ids = [
            row["obj"].id
            for resp in (page1, page2, page3)
            for row in resp.context["archived_proposals"]
        ]
        self.assertEqual(sorted(all_ids), sorted(prop.id for prop in created))
        self.assertEqual(len(all_ids), len(set(all_ids)))

        clamped = self.client.get(
            f"/signals/?account_id={self.account.id}&archive_page=999"
        )
        self.assertEqual(clamped.context["archive_page"], 3)
        invalid = self.client.get(
            f"/signals/?account_id={self.account.id}&archive_page=bad"
        )
        self.assertEqual(invalid.context["archive_page"], 1)

        for filter_key, expected_total in (
            ("win", 2), ("loss", 1), ("taken", 1), ("missed", 4),
        ):
            resp = self.client.get(
                f"/signals/?account_id={self.account.id}&tab=observed"
                f"&archive_filter={filter_key}&archive_page=1"
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context["archive_filter"], filter_key)
            self.assertEqual(resp.context["archive_filtered_total"], expected_total)
            self.assertEqual(resp.context["archive_stats"]["total_archived"], 5)
            self.assertIn('id="archiveFilterTabs"', resp.content.decode("utf-8"))

        missed2 = self.client.get(
            f"/signals/?account_id={self.account.id}&tab=observed"
            "&archive_filter=missed&archive_page=2"
        )
        self.assertEqual(missed2.context["archive_filtered_total"], 4)
        self.assertEqual(missed2.context["archive_page"], 2)
        self.assertEqual(len(missed2.context["archived_proposals"]), 2)

    @patch("apps.execution.views.ARCHIVE_PAGE_SIZE", new=2)
    def test_archive_empty_filter_page_keeps_archive_stats_and_filters(self):
        self._create_archived_proposal("EXPIRED", "SL_HIT", Decimal("-5"), 1)
        self.client.force_login(self.user)

        resp = self.client.get(
            f"/signals/?account_id={self.account.id}&archive_filter=win"
        )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["archive_stats"]["total_archived"], 1)
        self.assertEqual(resp.context["archive_filtered_total"], 0)
        self.assertEqual(resp.context["archived_proposals"], [])
        html = resp.content.decode("utf-8")
        self.assertIn('id="archiveFilterTabs"', html)
        self.assertIn("В этой категории архивных сигналов пока нет.", html)
        self.assertIn("archive_filter=all", html)
        self.assertIn("Показано 0 из 0", html)

    def test_signals_desk_view_full_manual_workflow(self):
        # Start as NON-STAFF to verify H-02: non-staff cannot change global risk
        self.client.force_login(self.user)

        # 1. GET /signals/
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Пульт Сигналов")

        # 2. Non-staff balance-only update succeeds
        original_risk = RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct
        resp = self.client.post("/signals/", {
            "action": "update_manual_deposit",
            "account_id": self.account.id,
            "balance_usdt": "3000.00",
        })
        self.assertEqual(resp.status_code, 302)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, Decimal("3000.00"))
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, original_risk,
        )

        # 2b. Non-staff combined balance+risk update → PermissionError, atomic rollback
        resp = self.client.post("/signals/", {
            "action": "update_manual_deposit",
            "account_id": self.account.id,
            "balance_usdt": "9999.99",
            "max_risk_per_trade_pct": "5.0",
        })
        self.assertEqual(resp.status_code, 302)
        self.account.refresh_from_db()
        # Balance must NOT change (atomic rollback on PermissionError)
        self.assertEqual(self.account.balance_usdt, Decimal("3000.00"))
        self.assertEqual(
            RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, original_risk,
        )

        # Now become staff for the rest of the workflow
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        # 3. Включение режима SIGNALS сохраняет валидную MODERATE_TREND без затирания
        resp = self.client.post("/signals/", {
            "action": "enable_signals_mode",
            "account_id": self.account.id,
        })
        self.assertEqual(resp.status_code, 302)
        gs = SystemGlobalSettings.get_settings()
        self.assertEqual(gs.execution_mode, "SIGNALS")
        self.assertEqual(gs.strategy_mode, "MODERATE_TREND")

        # 3b. Явное переключение на TRIPLE_SUPERTREND через set_strategy_mode
        resp = self.client.post("/signals/", {
            "action": "set_strategy_mode",
            "account_id": self.account.id,
            "scan_strategy": "TRIPLE_SUPERTREND",
        })
        self.assertEqual(resp.status_code, 302)
        gs.refresh_from_db()
        self.assertEqual(gs.strategy_mode, "TRIPLE_SUPERTREND")

        # 4. Staff обновление ручного депозита и риска
        resp = self.client.post("/signals/", {
            "action": "update_manual_deposit",
            "account_id": self.account.id,
            "balance_usdt": "3500.50",
            "max_risk_per_trade_pct": "1.5",
        })
        self.assertEqual(resp.status_code, 302)
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance_usdt, Decimal("3500.50"))
        self.assertEqual(RiskSettings.objects.get(is_active=True).max_risk_per_trade_pct, Decimal("1.50"))

        # 4. Взятие сигнала с фактической ценой входа пользователя
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("700.00"),
            entry_price=Decimal("90000.00"),
            stop_loss_price=Decimal("88200.00"),
            reason="Test 4h signal",
            take_profit_price=Decimal('99000'),
            signal=validated_signal(self.pair, 'triple_supertrend', TripleSuperTrendStrategy().params),
            expires_at=timezone.now() + timedelta(hours=4),
        )
        resp = self.client.post("/signals/", {
            "action": "take_signal",
            "account_id": self.account.id,
            "proposal_id": prop.id,
            "actual_entry_price": "90100.00",
        })
        self.assertEqual(resp.status_code, 302)
        prop.refresh_from_db()
        self.assertEqual(prop.status, "CONFIRMED")
        pos = Position.objects.get(account=self.account, mode="MANUAL", status="OPEN")
        self.assertEqual(prop.position, pos)
        self.assertEqual(pos.entry_price, Decimal("90100.00"))
        self.assertEqual(pos.trailing_step_r, Decimal("1.00"))
        self.assertEqual(pos.strategy_name, "triple_supertrend")

        # 5. Закрытие ручной позиции по фактической цене выхода
        resp = self.client.post("/signals/", {
            "action": "close_manual",
            "account_id": self.account.id,
            "position_id": pos.id,
            "actual_exit_price": "92000.00",
        })
        self.assertEqual(resp.status_code, 302)
        pos.refresh_from_db()
        self.assertEqual(pos.status, "CLOSED")
        self.assertGreater(pos.realized_pnl, Decimal("0"))

        # 6. Пропуск сигнала
        prop2 = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("500.00"),
            entry_price=Decimal("90000.00"),
            stop_loss_price=Decimal("91800.00"),
            expires_at=timezone.now() + timedelta(hours=4),
        )
        resp = self.client.post("/signals/", {
            "action": "skip_signal",
            "account_id": self.account.id,
            "proposal_id": prop2.id,
        })
        self.assertEqual(resp.status_code, 302)
        prop2.refresh_from_db()
        self.assertEqual(prop2.status, "REJECTED")

        # 7. Добавление собственной ручной сделки с авто-расчётом объёма по риску
        resp = self.client.post("/signals/", {
            "action": "create_manual_position",
            "account_id": self.account.id,
            "symbol": self.pair.symbol,
            "side": "LONG",
            "entry_price": "90000",
            "stop_loss": "87300",
            "size_usd": "",
            "trailing_step_r": "1.0",
        })
        self.assertEqual(resp.status_code, 302)
        custom_pos = Position.objects.get(account=self.account, mode="MANUAL", status="OPEN")
        self.assertEqual(custom_pos.strategy_name, "manual_custom")
        self.assertEqual(custom_pos.trailing_step_r, Decimal("1.00"))

    def _seed_trend_breakout_4h(self, count: int = 230):
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        now = now.replace(hour=(now.hour // 4) * 4)
        end_ts = now - timedelta(hours=8)
        start_ts = end_ts - timedelta(hours=4 * (count - 1))
        candles = []
        for idx in range(count):
            ts = start_ts + timedelta(hours=4 * idx)
            if idx < count - 25:
                price = 40000.0 + idx * 120.0
                hi, lo = price + 220.0, price - 220.0
            elif idx < count - 1:
                # 24-bar sideways channel around 64500..65200 above EMA200
                price = 64800.0 + ((idx % 4) - 1.5) * 150.0
                hi, lo = price + 350.0, price - 350.0
            else:
                # Breakout above 20-bar high on the latest closed 4h bar
                price = 66800.0
                hi, lo = 67000.0, 64900.0
            candles.append(Candle(
                pair=self.pair,
                timeframe="4h",
                timestamp=ts,
                event_timestamp=ts,
                collection_timestamp=ts,
                source_exchange="bybit",
                status="OK",
                schema_ingestion_version="candle-contract-v1",
                open=Decimal(f"{price - 80:.2f}"),
                high=Decimal(f"{hi:.2f}"),
                low=Decimal(f"{lo:.2f}"),
                close=Decimal(f"{price:.2f}"),
                volume=Decimal("1200.0"),
            ))
        Candle.objects.bulk_create(candles)
        now_dm = timezone.now()
        DerivativesMetric.objects.update_or_create(
            pair=self.pair,
            timestamp=now_dm,
            defaults={
                "event_timestamp": now_dm,
                "collection_timestamp": now_dm,
                "source_exchange": "bybit",
                "status": "OK",
                "schema_ingestion_version": "deriv-snapshot-contract-v1",
                "spot_status": "OK",
                "mark_status": "OK",
                "funding_status": "OK",
                "oi_status": "OK",
                "funding_rate": Decimal("0.0001"),
                "open_interest": Decimal("5000.0"),
                "open_interest_usd": Decimal("500000000"),
                "mark_price": Decimal("66800.00"),
                "spot_price": Decimal("66800.00"),
            },
        )

    def test_new_live_strategies_produce_real_signals(self):
        self._seed_trend_breakout_4h()
        tb_sig = TrendBreakoutStrategy("4h").analyze(self.pair.symbol, account=self.account)
        self.assertEqual(tb_sig["action"], "LONG", msg=f"TrendBreakout returned: {tb_sig}")
        self.assertEqual(tb_sig["strategy"], "trend_breakout")
        self.assertLess(tb_sig["stop_loss"], tb_sig["entry_price"])
        self.assertGreater(tb_sig["take_profit"], tb_sig["entry_price"])
        self.assertGreater(len(tb_sig["trailing_ladder"]), 0)

        # Volatility Squeeze on separate pair
        sq_pair = TradingPair.objects.create(
            exchange=self.account, symbol="ETH/USDT:USDT", base_asset="ETH", quote_asset="USDT", is_active=True,
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        now = now.replace(hour=(now.hour // 4) * 4)
        end_ts = now - timedelta(hours=8)
        start_ts = end_ts - timedelta(hours=4 * 79)
        sq_candles = []
        for i in range(80):
            ts = start_ts + timedelta(hours=4 * i)
            if i < 50:
                o, h, l, c, v = 100.0, 106.0, 94.0, 100.0 + ((-1) ** i) * 3.0, 100.0
            elif i < 79:
                o, h, l, c, v = 100.0, 100.6, 99.4, 100.0 + ((-1) ** i) * 0.15, 80.0
            else:
                o, h, l, c, v = 100.2, 105.0, 100.0, 104.5, 300.0
            sq_candles.append(Candle(
                pair=sq_pair, timeframe="4h", timestamp=ts,
                event_timestamp=ts, collection_timestamp=ts,
                source_exchange="bybit", status="OK",
                schema_ingestion_version="candle-contract-v1",
                open=Decimal(f"{o:.2f}"), high=Decimal(f"{h:.2f}"),
                low=Decimal(f"{l:.2f}"), close=Decimal(f"{c:.2f}"), volume=Decimal(f"{v:.2f}"),
            ))
        Candle.objects.bulk_create(sq_candles)
        now_sq = timezone.now()
        DerivativesMetric.objects.create(
            pair=sq_pair, timestamp=now_sq,
            event_timestamp=now_sq, collection_timestamp=now_sq,
            source_exchange="bybit", status="OK",
            schema_ingestion_version="deriv-snapshot-contract-v1",
            spot_status="OK", mark_status="OK", funding_status="OK", oi_status="OK",
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("1000"), open_interest_usd=Decimal("100000"), mark_price=Decimal("104.50"), spot_price=Decimal("104.50"),
        )
        sq_sig = VolatilitySqueezeStrategy("4h").analyze(sq_pair.symbol, account=self.account)
        self.assertEqual(sq_sig["action"], "LONG", msg=f"VolatilitySqueeze returned: {sq_sig}")
        self.assertEqual(sq_sig["strategy"], "volatility_squeeze")
        self.assertEqual(sq_sig["step_r"], 1.0)

        # Mean Reversion in flat range
        mr_pair = TradingPair.objects.create(
            exchange=self.account, symbol="XMR/USDT:USDT", base_asset="XMR", quote_asset="USDT", is_active=True,
        )
        import math
        mr_candles = []
        for i in range(80):
            ts = start_ts + timedelta(hours=4 * i)
            base = 100.0 + math.sin(i * 0.6) * 1.2
            if i == 79:
                c, l, h = 92.5, 92.0, max(base, 92.5) + 0.5
            else:
                c, l, h = base, base - 1.0, base + 1.0
            mr_candles.append(Candle(
                pair=mr_pair, timeframe="4h", timestamp=ts,
                event_timestamp=ts, collection_timestamp=ts,
                source_exchange="bybit", status="OK",
                schema_ingestion_version="candle-contract-v1",
                open=Decimal(f"{base:.2f}"), high=Decimal(f"{h:.2f}"),
                low=Decimal(f"{l:.2f}"), close=Decimal(f"{c:.2f}"), volume=Decimal("100.0"),
            ))
        Candle.objects.bulk_create(mr_candles)
        now_mr = timezone.now()
        DerivativesMetric.objects.create(
            pair=mr_pair, timestamp=now_mr,
            event_timestamp=now_mr, collection_timestamp=now_mr,
            source_exchange="bybit", status="OK",
            schema_ingestion_version="deriv-snapshot-contract-v1",
            spot_status="OK", mark_status="OK", funding_status="OK", oi_status="OK",
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("1000"), open_interest_usd=Decimal("100000"), mark_price=Decimal("92.50"), spot_price=Decimal("92.50"),
        )
        mr_sig = MeanReversionStrategy("4h").analyze(mr_pair.symbol, account=self.account)
        self.assertEqual(mr_sig["action"], "LONG", msg=f"MeanReversion returned: {mr_sig}")
        self.assertEqual(mr_sig["strategy"], "mean_reversion")
        self.assertIsNone(mr_sig["step_r"])
        self.assertEqual(mr_sig["trailing_ladder"], [])

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    @patch("apps.execution.views.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.execution.views.CryptoCollector")
    def test_signals_desk_scan_now_all_and_auto_wire_new_strategies(
        self, mock_collector_cls, mock_tg, mock_gate,
    ):
        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        self.client.force_login(self.user)
        self._seed_trend_breakout_4h()
        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0

        resp = self.client.post("/signals/", {
            "action": "scan_now",
            "account_id": self.account.id,
            "scan_strategy": "ALL",
            "scan_timeframe": "4h",
            "side_filter": "BOTH",
        })
        self.assertEqual(resp.status_code, 302)
        prop = TradeProposal.objects.filter(account=self.account, pair=self.pair, status="PENDING").first()
        self.assertIsNotNone(prop)
        self.assertEqual(prop.side, "LONG")
        self.assertEqual(prop.signal.get("strategy"), "trend_breakout")
        mock_tg.assert_called_once()

        # Verify MODERATE_TREND and AUTO modes execute cleanly without NameError
        for mode in ("MODERATE_TREND", "AUTO"):
            resp_mode = self.client.post("/signals/", {
                "action": "scan_now",
                "account_id": self.account.id,
                "scan_strategy": mode,
                "scan_timeframe": "4h",
                "side_filter": "BOTH",
            })
            self.assertEqual(resp_mode.status_code, 302)

    def test_signals_desk_pulls_all_knowledge_sources_and_coins(self):
        import json
        import tempfile
        from pathlib import Path
        from apps.decision.rag import KnowledgeRAGService

        TradingPair.objects.create(
            exchange=self.account, symbol="SOL/USDT:USDT", base_asset="SOL", quote_asset="USDT", is_active=True,
        )
        TradingPair.objects.create(
            exchange=self.account, symbol="LINK/USDT:USDT", base_asset="LINK", quote_asset="USDT", is_active=True,
        )
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_dir = root / "news"
            news_dir.mkdir(parents=True, exist_ok=True)
            for idx, (src, title, body) in enumerate([
                ("CoinDesk", "Solana breakout rally", "SOL strong rally and BTC institutional demand."),
                ("ForkLog", "Chainlink oracle expansion", "LINK integration grows while ETH consolidates."),
                ("Bits.media (RU)", "Обзор альткоинов", "По XRP и SOL наблюдается рост объёма торгов."),
            ]):
                (news_dir / f"feed_{idx}.json").write_text(json.dumps({
                    "source_name": src,
                    "items": [{
                        "title": title,
                        "summary": body,
                        "published": "2026-11-26",
                        "url": f"https://example.com/{idx}",
                    }],
                }, ensure_ascii=False), encoding="utf-8")
            yt_dir = root / "recent_frontman"
            yt_dir.mkdir(parents=True, exist_ok=True)
            (yt_dir / "20261126_[vid12345]_Утренний обзор.txt").write_text(
                "Биткоин и эфир в боковике, смотрим на SOL и LINK.", encoding="utf-8",
            )
            with patch("apps.decision.rag._memory_root", return_value=root):
                ctx = KnowledgeRAGService.list_documents()
                self.assertEqual(len(ctx), 4)
                resp = self.client.get(f"/signals/?account_id={self.account.id}")
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, "Все источники (4)")
                self.assertContains(resp, "SOL")
                self.assertContains(resp, "LINK")
                self.assertContains(resp, "CoinDesk")
                self.assertContains(resp, "ForkLog")

    def test_signals_desk_shows_macro_climate_and_arbiter_explanation(self):
        from datetime import date
        from apps.market_data.models import MacroSeriesPoint

        today = timezone.now().date()
        now_dt = timezone.now()
        for day_offset in range(7):
            d = today - timedelta(days=6 - day_offset)
            for code, val in (('VIXCLS', '31.5'), ('DTWEXBGS', '106.0'), ('DCOILWTICO', '82.0'), ('GPR_INDEX', '130.0')):
                MacroSeriesPoint.objects.create(
                    series_code=code, source='fred', observation_date=d, published_at=now_dt, value=Decimal(val),
                )

        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("350.00"),
            entry_price=Decimal("90000.00"),
            stop_loss_price=Decimal("88200.00"),
            reason="Пробой канала 4h",
            signal={
                "strategy": "trend_breakout",
                "timeframe": "4h",
                "step_r": 1.0,
                "arbiter": {
                    "verdict": "REDUCE_50",
                    "label": "Снизить объём ×0.5",
                    "reasons": ["Макро-режим RISK_OFF: повышенный риск для LONG."],
                },
            },
            expires_at=timezone.now() + timedelta(hours=4),
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=observed")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Как фильтр (SignalArbiter) влияет на размер")
        self.assertContains(resp, "Фильтр: Снизить объём ×0.5")
        self.assertContains(resp, "Оценка фильтра (Arbiter):")
        self.assertContains(resp, "Макро-режим RISK_OFF: повышенный риск для LONG.")

    def test_signals_desk_radar_timeframe_switcher(self):
        self.client.force_login(self.user)
        for tf in ('1h', '4h', '12h', '1d', 'ALL'):
            resp = self.client.get(f"/signals/?account_id={self.account.id}&radar_tf={tf}")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Все (лучший по ТФ)")
            self.assertEqual(resp.context['radar_tf'], tf)
            if tf != 'ALL':
                self.assertContains(resp, f">{tf}<")

    def test_signals_desk_strategy_selector_updates_mode_and_radar(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        resp = self.client.post("/signals/", {
            "action": "set_strategy_mode",
            "account_id": self.account.id,
            "scan_strategy": "AUTO",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn("radar_strategy=AUTO", resp["Location"])
        self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, "AUTO")

        page_all = self.client.get(f"/signals/?account_id={self.account.id}&radar_strategy=ALL&radar_tf=4h")
        self.assertEqual(page_all.status_code, 200)
        self.assertContains(page_all, "Статус радара (ALL)")

    def test_set_strategy_mode_all_persists_and_syncs_studio(self):
        from apps.strategies.studio import StrategyStudioService

        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        custom = StrategyStudioService.save_strategy({
            "id": "preset_custom_all_check",
            "name": "Кастомный ансамбль",
            "timeframe": "4h",
            "min_votes": 2,
            "rules": {"ema_trend": {"enabled": True, "period": 50}},
            "active": True,
        })
        self.assertTrue(custom["active"])

        resp = self.client.post("/signals/", {
            "action": "set_strategy_mode",
            "account_id": self.account.id,
            "scan_strategy": "ALL",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn("radar_strategy=ALL", resp["Location"])
        self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, "ALL")

        active_ids = {
            s["id"] for s in StrategyStudioService.list_strategies() if s.get("active")
        }
        self.assertEqual(active_ids, {
            "preset_triple_st",
            "preset_trend_breakout",
            "preset_volatility_squeeze",
            "preset_mean_reversion",
            "preset_moderate_trend",
        })

    def test_set_leverage_settings_persists_for_staff_only(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        resp = self.client.post("/signals/", {
            "action": "set_leverage_settings",
            "account_id": self.account.id,
            "futures_leverage_mode": "FIXED",
            "futures_leverage": "2",
            "research_top_pairs": "7",
            "max_signal_cards_per_cycle": "30",
            "max_pairs_by_liquidity": "120",
        })
        self.assertEqual(resp.status_code, 302)
        gs = SystemGlobalSettings.get_settings()
        self.assertEqual(gs.futures_leverage_mode, "FIXED")
        self.assertEqual(gs.futures_leverage, 2)
        self.assertEqual(gs.research_top_pairs, 7)
        self.assertEqual(gs.max_signal_cards_per_cycle, 30)
        self.assertEqual(gs.max_pairs_by_liquidity, 120)
        page = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertContains(page, "Плечо и ротация пар")
        self.assertContains(page, "Карточек за цикл")
        self.assertContains(page, "Пар по ликвидности")

        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])
        bad = self.client.post("/signals/", {
            "action": "set_leverage_settings",
            "account_id": self.account.id,
            "futures_leverage_mode": "AUTO",
            "futures_leverage": "3",
        })
        self.assertEqual(bad.status_code, 302)
        gs.refresh_from_db()
        self.assertEqual(gs.futures_leverage_mode, "FIXED")

    def test_signal_card_is_human_readable_with_tp_money_risk_and_exchange_qty(self):
        link_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="LINK/USDT:USDT",
            base_asset="LINK",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        DerivativesMetric.objects.create(
            pair=link_pair,
            timestamp=timezone.now(),
            mark_price=Decimal("9.71000000"),
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("100000"),
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=link_pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("1211.86"),
            entry_price=Decimal("9.66900000"),
            stop_loss_price=Decimal("10.06781818"),
            take_profit_price=Decimal("9.22600000"),
            reason="Боковик (сила тренда ADX 18), цена перекуплена и отклонилась от средней на +2.3σ (RSI 69).",
            signal={
                **validated_signal(link_pair, 'mean_reversion', MeanReversionStrategy().params),
                "step_r": None,
                "trailing_ladder": [],
                "qty": "125.334574",
                "arbiter": {
                    "verdict": "APPROVE",
                    "label": "Одобрено (100% лота)",
                    "reasons": ["Противоречий по новостям, макро-фону и ставке финансирования (funding) не выявлено."],
                },
            },
            expires_at=timezone.now() + timedelta(hours=4),
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # Human-readable strategy, pair, current price next to entry, TP, dollar risk/reward, and exchange order quantity
        self.assertIn("LINK/USDT", html)
        self.assertIn("USDT-фьючерс", html)
        self.assertIn("Возврат к среднему (флэт) · 4ч", html)
        self.assertIn("Ориентир входа / Текущая цена", html)
        self.assertIn("$9.669", html)
        self.assertIn("$9.71", html)
        self.assertIn("$10.0678", html)
        self.assertIn("$9.226", html)
        self.assertIn("$1,211.86", html)
        self.assertIn("125.33 LINK", html)
        self.assertIn("Take-Profit (цель)", html)
        self.assertIn("−$49.99", html)
        self.assertIn("+$55.52", html)
        self.assertIn("Что сделать на бирже вручную:", html)
        self.assertIn("фиксированный Take-Profit у средней цены", html)

        # No raw 8-decimal robot numbers or fake trailing ladder for mean_reversion
        self.assertNotIn("9,66900000", html)
        self.assertNotIn("9.66900000", html)
        self.assertNotIn("1211,86000000", html)
        self.assertNotIn("Кол-во монет", html)
        self.assertNotIn("Лесенка переноса стопа (шаг", html)

    @patch("apps.market_data.tasks.ResearchGate.evaluate")
    def test_signal_rotation_archives_expired_sl_hit_and_superseded_and_live_endpoint(self, mock_gate):
        from apps.market_data.tasks import _create_manual_signal_proposal, rotate_stale_proposals

        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')

        link_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="LINK/USDT:USDT",
            base_asset="LINK",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        # 1. Expired by TTL -> archived with reason
        expired_prop = TradeProposal.objects.create(
            account=self.account, pair=link_pair, mode="MANUAL", side="SHORT",
            size_usd=Decimal("500.00"), entry_price=Decimal("10.00"),
            stop_loss_price=Decimal("10.50"), take_profit_price=Decimal("9.20"),
            signal={"strategy": "mean_reversion", "timeframe": "4h"},
            expires_at=timezone.now() - timedelta(minutes=5),
        )
        rotated = rotate_stale_proposals(self.account)
        self.assertEqual(len(rotated), 1)
        expired_prop.refresh_from_db()
        self.assertEqual(expired_prop.status, "EXPIRED")
        self.assertIn("Истёк срок", expired_prop.execution_error)

        # 2. Live price crosses Stop-Loss -> archived immediately
        sl_prop = TradeProposal.objects.create(
            account=self.account, pair=link_pair, mode="MANUAL", side="SHORT",
            size_usd=Decimal("500.00"), entry_price=Decimal("10.00"),
            stop_loss_price=Decimal("10.50"), take_profit_price=Decimal("9.20"),
            signal={"strategy": "mean_reversion", "timeframe": "4h"},
            expires_at=timezone.now() + timedelta(hours=4),
        )
        rotate_stale_proposals(self.account, current_prices={"LINK/USDT:USDT": Decimal("10.60")})
        sl_prop.refresh_from_db()
        self.assertEqual(sl_prop.status, "EXPIRED")
        self.assertIn("Stop-Loss", sl_prop.execution_error)

        # 3. Fresh signal replaces older setup on same pair instead of being blocked
        old_prop = TradeProposal.objects.create(
            account=self.account, pair=link_pair, mode="MANUAL", side="SHORT",
            size_usd=Decimal("500.00"), entry_price=Decimal("10.00"),
            stop_loss_price=Decimal("10.50"), take_profit_price=Decimal("9.20"),
            signal={"strategy": "mean_reversion", "timeframe": "4h", "signal_at": "2026-11-27T04:00:00+00:00"},
            expires_at=timezone.now() + timedelta(hours=4),
        )
        new_prop, _, _ = _create_manual_signal_proposal(
            self.account,
            link_pair,
            {
                "pair": "LINK/USDT:USDT",
                "action": "LONG",
                "strategy": "trend_breakout",
                "timeframe": "1h",
                "signal_at": "2026-11-27T09:00:00+00:00",
                "entry_price": Decimal("10.10"),
                "stop_loss": Decimal("9.70"),
                "take_profit": Decimal("10.90"),
                "reason": "Свежий пробой вверх",
            },
        )
        self.assertIsNotNone(new_prop)
        old_prop.refresh_from_db()
        self.assertEqual(old_prop.status, "EXPIRED")
        self.assertIn("Заменён", old_prop.execution_error)

        # 4. Live JSON endpoint + Archive visible on /signals/
        DerivativesMetric.objects.create(
            pair=link_pair, timestamp=timezone.now(),
            mark_price=Decimal("10.12"), funding_rate=Decimal("0.0001"),
            open_interest=Decimal("100000"),
        )
        self.client.force_login(self.user)
        live_resp = self.client.get(f"/api/signals/live/?account_id={self.account.id}&refresh=0")
        self.assertEqual(live_resp.status_code, 200)
        live_data = live_resp.json()
        self.assertTrue(live_data["ok"])
        self.assertEqual(live_data["pending_ids"], [new_prop.id])
        self.assertEqual(live_data["proposals"][str(new_prop.id)]["current_price_fmt"], "$10.12")

        page = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("Архив и ротация сигналов", html)
        self.assertIn("Заменён более свежим сигналом", html)

    def test_watchlist_radar_shows_every_link_of_pair(self):
        self.client.force_login(self.user)
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = "WATCHLIST"
        gs.save(update_fields=["strategy_mode"])
        # Пара вне набора: у неё нет связок, и в радаре набора её быть не должно.
        TradingPair.objects.create(
            exchange=self.account, symbol="XRP/USDT:USDT", base_asset="XRP",
            quote_asset="USDT", is_active=True,
        )
        RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode="WATCHLIST",
            action="HOLD", timeframe="1d", computed_at=timezone.now(),
            scan_payload={
                "action": "HOLD", "timeframe": "1d",
                "links": [
                    {"action": "HOLD", "strategy": "trend_breakout", "timeframe": "1d",
                     "strategy_label": "Пробой канала по тренду (1d)", "reason": "нет пробоя"},
                    {"action": "LONG", "strategy": "triple_supertrend", "timeframe": "1d",
                     "strategy_label": "Triple SuperTrend (1d)", "reason": "разворот"},
                ],
            },
        )
        resp = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_strategy=WATCHLIST&radar_tf=ALL"
        )
        self.assertEqual(resp.status_code, 200, resp.get("Location"))
        scans = [row["scan"] for row in resp.context["live_scans"]]
        self.assertEqual(
            sorted(scan["strategy"] for scan in scans),
            ["trend_breakout", "triple_supertrend"],
        )
        self.assertEqual(resp.context["radar_counts"]["total"], 2)
        self.assertEqual(resp.context["radar_counts"]["signals"], 1)

    def test_warm_signals_get_uses_precomputed_snapshots_with_zero_strategy_evals_and_stale_banner(self):
        gs = SystemGlobalSettings.get_settings()
        mode = gs.strategy_mode or "MODERATE_TREND"
        now = timezone.now()
        snap = RadarSnapshot.objects.create(
            account=self.account,
            pair=self.pair,
            strategy_mode=mode,
            action="LONG",
            timeframe="4h",
            mark_price=Decimal("91250.00"),
            funding_rate=0.0001,
            has_candles=True,
            scan_payload={
                "action": "LONG",
                "strategy": "moderate_trend",
                "strategy_label": "Moderate Trend",
                "timeframe": "4h",
                "signal_at": (now - timedelta(hours=1)).isoformat(),
                "reason": "Precomputed snapshot signal",
                "tf_matrix": [
                    {
                        "timeframe": "4h",
                        "tf_display": "4h",
                        "action": "LONG",
                        "strategy_label": "Moderate Trend",
                        "reason": "Precomputed",
                    }
                ],
                "evals_by_tf": {
                    "4h": {
                        "action": "LONG",
                        "strategy": "moderate_trend",
                        "strategy_label": "Moderate Trend",
                        "timeframe": "4h",
                        "reason": "Precomputed 4h",
                    }
                },
            },
        )
        RadarSnapshot.objects.filter(pk=snap.pk).update(computed_at=now - timedelta(minutes=25))

        self.client.force_login(self.user)
        with patch("apps.execution.views.evaluate_active_strategy_multitf") as mock_eval_views, \
             patch("apps.strategies.snapshots.evaluate_active_strategy_multitf") as mock_eval_snaps, \
             patch("apps.execution.views.rotate_stale_proposals") as mock_rotate:
            resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        mock_eval_views.assert_not_called()
        mock_eval_snaps.assert_not_called()
        mock_rotate.assert_not_called()
        self.assertTrue(resp.context["radar_snapshots_stale"])
        self.assertIsNotNone(resp.context["radar_snapshot_age_minutes"])
        self.assertGreaterEqual(resp.context["radar_snapshot_age_minutes"], 15.0)
        self.assertContains(resp, "Снимки устарели")
        self.assertContains(resp, "Авто-сканер на паузе")

    def test_signals_page_shows_worker_buttons_for_staff(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        with patch("apps.execution.views.read_launch", return_value=None):
            resp = self.client.get(
                "/signals/?account_id=1&radar_tf=ALL&radar_strategy=AUTO"
            )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "btnRefreshNow")
        self.assertContains(resp, "btnWorkerToggle")
        self.assertFalse(resp.context["worker_active"])
        # S4.6 fail-closed initial markup: controls stay disabled until the
        # effective scheduler API confirms state and can_start.
        self.assertContains(resp, "Проверка состояния планировщика")
        self.assertRegex(
            resp.content.decode("utf-8"),
            r'id="btnRefreshNow"[^>]*\bdisabled\b',
        )
        self.assertTrue(resp.context["worker_managed"] in (True, False))

    def test_signals_page_hides_worker_buttons_for_non_staff(self):
        self.client.force_login(self.user)
        with patch("apps.execution.views.read_launch", return_value=None):
            resp = self.client.get("/signals/")
        self.assertEqual(resp.status_code, 200)
        # Buttons are not rendered for non-staff. The JS source still refers
        # to their IDs, so check the actual markup rather than raw substrings.
        self.assertNotIn(b'id="btnWorkerToggle"', resp.content)
        self.assertNotIn(b'id="btnRefreshNow"', resp.content)

    def test_signals_page_warns_about_cards_left_out_of_cycle(self):
        SystemHeartbeat.objects.update_or_create(
            name="market_data_scheduler",
            defaults={
                "last_seen": timezone.now(),
                "details": {"source": "worker", "protected_truncated": 3},
            },
        )
        self.client.force_login(self.user)

        resp = self.client.get("/signals/")

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Карточек вне цикла: 3")

    def test_signals_page_hides_warning_without_truncation(self):
        SystemHeartbeat.objects.update_or_create(
            name="market_data_scheduler",
            defaults={
                "last_seen": timezone.now(),
                "details": {"source": "worker", "protected_truncated": 0},
            },
        )
        self.client.force_login(self.user)

        resp = self.client.get("/signals/")

        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Карточек вне цикла")

    def test_signals_page_shows_stop_action_for_ui_managed_worker(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        SystemHeartbeat.objects.update_or_create(
            name="market_data_scheduler",
            defaults={
                "last_seen": timezone.now(),
                "details": {"source": "worker", "pid": 4321},
            },
        )
        self.client.force_login(self.user)
        with patch("apps.execution.views.read_launch", return_value={
            "pid": 4321, "started_at": timezone.now().isoformat(),
        }):
            resp = self.client.get("/signals/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["worker_active"])
        self.assertTrue(resp.context["worker_managed"])
        self.assertEqual(resp.context["worker_pid"], 4321)
        self.assertIsNotNone(resp.context["data_as_of_display"])
        self.assertContains(resp, "Выключить авто-сканер")
        # Spec §8.1: разовый цикл недоступен, пока работает внешний воркер.
        self.assertRegex(
            resp.content.decode("utf-8"),
            r'id="btnRefreshNow"[^>]*\bdisabled\b',
        )

    def test_signals_page_shows_readonly_badge_for_external_worker(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        SystemHeartbeat.objects.update_or_create(
            name="market_data_scheduler",
            defaults={
                "last_seen": timezone.now(),
                "details": {"source": "docker", "pid": 9999},
            },
        )
        self.client.force_login(self.user)
        with patch("apps.execution.views.read_launch", return_value=None):
            resp = self.client.get("/signals/")
        # S4.6 supersedes the legacy heartbeat-driven "external worker" badge:
        # initial controls are fail-closed and the effective scheduler API
        # decides the final state in the browser. Legacy heartbeat flags must
        # not enable the controls server-side.
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "внешний воркер")
        self.assertContains(resp, "Проверка состояния планировщика")
        self.assertRegex(
            resp.content.decode("utf-8"),
            r'id="btnWorkerToggle"[^>]*\bdisabled\b',
        )
        self.assertRegex(
            resp.content.decode("utf-8"),
            r'id="btnRefreshNow"[^>]*\bdisabled\b',
        )

    @patch("apps.decision.telegram.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.execution.views.CryptoCollector")
    def test_scan_now_refreshes_radar_snapshot(self, mock_collector_cls, mock_tg):
        self._seed_4h_uptrend_with_fresh_flip()
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save(update_fields=["strategy_mode"])

        metric = DerivativesMetric.objects.filter(pair=self.pair).first()
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0

        old_snap = RadarSnapshot.objects.create(
            account=self.account,
            pair=self.pair,
            strategy_mode="TRIPLE_SUPERTREND",
            action="HOLD",
            timeframe="4h",
        )
        stale_ts = timezone.now() - timedelta(minutes=30)
        RadarSnapshot.objects.filter(pk=old_snap.pk).update(computed_at=stale_ts)

        self.client.force_login(self.user)
        resp = self.client.post("/signals/", {
            "action": "scan_now",
            "account_id": self.account.id,
            "scan_strategy": "TRIPLE_SUPERTREND",
            "scan_timeframe": "4h",
            "side_filter": "BOTH",
        })
        self.assertEqual(resp.status_code, 302)

        old_snap.refresh_from_db()
        self.assertEqual(old_snap.action, "LONG")
        self.assertGreater(old_snap.computed_at, stale_ts)
        self.assertIn("4h", (old_snap.scan_payload or {}).get("evals_by_tf", {}))

    def test_set_strategy_mode_invalidates_target_mode_and_account_snapshots(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        other_account = ExchangeAccount.objects.create(
            user=self.user,
            name="Other Account",
            exchange_id="binance",
            balance_usdt=Decimal("1000.00"),
            is_testnet=True,
            is_active=True,
        )
        other_pair = TradingPair.objects.create(
            exchange=other_account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        RadarSnapshot.objects.create(
            account=self.account, pair=self.pair, strategy_mode="AUTO", action="HOLD", timeframe="4h",
        )
        RadarSnapshot.objects.create(
            account=other_account, pair=other_pair, strategy_mode="TRIPLE_SUPERTREND", action="SHORT", timeframe="4h",
        )

        resp = self.client.post("/signals/", {
            "action": "set_strategy_mode",
            "account_id": self.account.id,
            "scan_strategy": "TRIPLE_SUPERTREND",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(RadarSnapshot.objects.filter(account=self.account).exists())
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode="TRIPLE_SUPERTREND").exists())

    def test_trade_proposal_outcome_defaults_and_dashboard_confirm_links_position(self):
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="PAPER",
            side="LONG",
            size_usd=Decimal("300.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            expires_at=timezone.now() + timedelta(hours=2),
        )
        self.assertIsNone(prop.position)
        self.assertEqual(prop.outcome_status, "")
        self.assertEqual(prop.outcome_mode, "")
        self.assertFalse(prop.outcome_is_final)
        self.assertEqual(prop.outcome_bars_checked, 0)
        self.assertIsNone(prop.outcome_pnl_usd)
        self.assertIsNone(prop.outcome_pnl_pct)
        self.assertIsNone(prop.outcome_r)
        self.assertIsNone(prop.outcome_exit_price)
        self.assertIsNone(prop.outcome_mfe_r)
        self.assertIsNone(prop.outcome_mae_r)
        self.assertIsNone(prop.outcome_evaluated_at)

        self.client.force_login(self.user)
        resp = self.client.post(f"/overview/?account_id={self.account.id}", {
            "action": "confirm_proposal",
            "proposal_id": prop.id,
        })
        self.assertEqual(resp.status_code, 302)
        prop.refresh_from_db()
        self.assertEqual(prop.status, "CONFIRMED")
        pos = Position.objects.get(account=self.account, pair=self.pair, mode="PAPER", status="OPEN")
        self.assertEqual(prop.position, pos)
        self.assertIn(prop, pos.source_proposals.all())

    def test_signals_get_renders_sizing_formula_archive_stats_and_runs_zero_outcome_evals(self):
        now = timezone.now()
        pending_normal = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            signal={"strategy": "triple_supertrend", "timeframe": "4h", "step_r": 1.0},
            expires_at=now + timedelta(hours=4),
        )
        # Второй сигнал — на другой паре: активная карточка на пару одна.
        reduced_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="ETH/USDT:USDT",
            base_asset="ETH",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        pending_reduced = TradeProposal.objects.create(
            account=self.account,
            pair=reduced_pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("500.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("102.00"),
            take_profit_price=Decimal("94.00"),
            signal={
                "strategy": "triple_supertrend",
                "timeframe": "4h",
                "arbiter": {"verdict": "REDUCE_50", "label": "Снизить объём ×0.5"},
            },
            expires_at=now + timedelta(hours=4),
        )

        # Finalized archived proposals: TP_HIT, SL_HIT, BREAKEVEN
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=1),
            decided_at=now - timedelta(hours=1),
            outcome_status="TP_HIT",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_pnl_usd=Decimal("58.0000"),
            outcome_pnl_pct=5.8,
            outcome_r=2.9,
            outcome_mfe_r=3.1,
            outcome_mae_r=-0.2,
            outcome_bars_checked=6,
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="REJECTED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=2),
            decided_at=now - timedelta(hours=2),
            outcome_status="SL_HIT",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_pnl_usd=Decimal("-21.0000"),
            outcome_pnl_pct=-2.1,
            outcome_r=-1.05,
            outcome_mfe_r=0.3,
            outcome_mae_r=-1.0,
            outcome_bars_checked=3,
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("102.00"),
            take_profit_price=Decimal("94.00"),
            status="EXPIRED",
            signal={"strategy": "trend_breakout", "timeframe": "1h"},
            expires_at=now - timedelta(hours=3),
            decided_at=now - timedelta(hours=3),
            outcome_status="BREAKEVEN",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_pnl_usd=Decimal("-1.0000"),
            outcome_pnl_pct=-0.1,
            outcome_r=-0.05,
            outcome_mfe_r=1.1,
            outcome_mae_r=-0.1,
            outcome_bars_checked=5,
        )

        self.client.force_login(self.user)
        with patch("apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_proposal") as mock_eval:
            resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        mock_eval.assert_not_called()

        pending_ctx = {item["obj"].id: item for item in resp.context["pending_proposals"]}
        normal_item = pending_ctx[pending_normal.id]
        self.assertIn("допустимый убыток", normal_item["sizing_formula_hint"])
        self.assertIn("÷ стоп", normal_item["sizing_formula_hint"])
        self.assertNotIn("фильтр ×0.5", normal_item["sizing_formula_hint"])
        self.assertEqual(normal_item["size_usd_val"], 1000.0)
        self.assertEqual(normal_item["risk_usd_val"], 20.0)
        self.assertEqual(normal_item["reward_usd_val"], 60.0)
        self.assertEqual(normal_item["rr_ratio_val"], 3.0)
        self.assertEqual(normal_item["stop_pct_val"], 2.0)
        self.assertGreater(normal_item["created_ts"], 0)

        reduced_item = pending_ctx[pending_reduced.id]
        self.assertIn("фильтр ×0.5", reduced_item["sizing_formula_hint"])

        stats = resp.context["archive_stats"]
        self.assertEqual(stats["total_archived"], 3)
        self.assertEqual(stats["evaluated_count"], 3)
        self.assertEqual(stats["wins_count"], 1)
        self.assertEqual(stats["losses_count"], 1)
        self.assertEqual(stats["breakeven_count"], 1)
        self.assertEqual(stats["win_rate_pct"], 50.0)

        arch_by_status = {a["outcome_status"]: a for a in resp.context["archived_proposals"]}
        self.assertIn("TP_HIT", arch_by_status)
        self.assertEqual(arch_by_status["TP_HIT"]["outcome_badge_cls"], "ds-badge-long")
        self.assertTrue(arch_by_status["TP_HIT"]["outcome_is_win"])
        self.assertFalse(arch_by_status["TP_HIT"]["outcome_is_loss"])
        self.assertIn("+$58.00", arch_by_status["TP_HIT"]["outcome_pnl_fmt"])
        self.assertIn("+2.90R", arch_by_status["TP_HIT"]["outcome_r_fmt"])
        self.assertTrue(arch_by_status["TP_HIT"]["outcome_mfe_mae_hint"])
        self.assertTrue(arch_by_status["TP_HIT"]["outcome_mode_label"])

    def test_archive_stats_cover_every_archived_signal_not_only_displayed_page(self):
        """Сводка архива считается по всем записям, отображение остаётся ограниченным."""
        now = timezone.now()
        # Старые прибыльные сигналы: по сортировке они выходят за пределы
        # первых 50 строк и раньше полностью выпадали из сводки.
        for i in range(10):
            TradeProposal.objects.create(
                account=self.account,
                pair=self.pair,
                mode="MANUAL",
                side="LONG",
                size_usd=Decimal("1000.00"),
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("98.00"),
                take_profit_price=Decimal("106.00"),
                status="EXPIRED",
                signal={"strategy": "old_winner", "timeframe": "4h"},
                expires_at=now - timedelta(days=10, hours=i),
                decided_at=now - timedelta(days=10, hours=i),
                outcome_status="TP_HIT",
                outcome_mode="SIMULATED",
                outcome_is_final=True,
                outcome_pnl_usd=Decimal("100.0000"),
                outcome_pnl_pct=10.0,
                outcome_r=2.0,
            )
        # Свежие убыточные сигналы: именно они попадают в отображаемые 50 строк.
        for i in range(50):
            TradeProposal.objects.create(
                account=self.account,
                pair=self.pair,
                mode="MANUAL",
                side="SHORT",
                size_usd=Decimal("1000.00"),
                entry_price=Decimal("100.00"),
                stop_loss_price=Decimal("102.00"),
                take_profit_price=Decimal("94.00"),
                status="EXPIRED",
                signal={"strategy": "recent_loser", "timeframe": "4h"},
                expires_at=now - timedelta(hours=i),
                decided_at=now - timedelta(hours=i),
                outcome_status="SL_HIT",
                outcome_mode="SIMULATED",
                outcome_is_final=True,
                outcome_pnl_usd=Decimal("-10.0000"),
                outcome_pnl_pct=-1.0,
                outcome_r=-1.0,
            )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        stats = resp.context["archive_stats"]
        self.assertEqual(stats["total_archived"], 60)
        self.assertEqual(stats["evaluated_count"], 60)
        self.assertEqual(stats["wins_count"], 10)
        self.assertEqual(stats["losses_count"], 50)
        self.assertEqual(stats["total_pnl_usd"], 500.0)  # 10 × 100 − 50 × 10
        # Отображение остаётся ограниченным, чтобы страница не разрасталась.
        self.assertEqual(len(resp.context["archived_proposals"]), 50)

    def test_database_rejects_second_pending_proposal_for_same_pair(self):
        """Два процесса не могут создать две активные карточки на одну пару."""
        from django.db import IntegrityError, transaction

        now = timezone.now()
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="PENDING",
            signal={"strategy": "triple_supertrend", "timeframe": "4h"},
            expires_at=now + timedelta(hours=4),
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TradeProposal.objects.create(
                    account=self.account,
                    pair=self.pair,
                    mode="MANUAL",
                    side="LONG",
                    size_usd=Decimal("1000.00"),
                    entry_price=Decimal("100.00"),
                    stop_loss_price=Decimal("98.00"),
                    take_profit_price=Decimal("106.00"),
                    status="PENDING",
                    signal={"strategy": "triple_supertrend", "timeframe": "4h"},
                    expires_at=now + timedelta(hours=4),
                )

        self.assertEqual(
            TradeProposal.objects.filter(
                account=self.account, pair=self.pair, status="PENDING",
            ).count(),
            1,
        )

    def test_tracking_with_computed_pnl_is_labelled_as_in_simulation_not_waiting_for_entry(self):
        """Вход уже был, идёт симуляция — подпись не должна говорить «Ожидает входа»."""
        now = timezone.now()
        filled = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "preset_triple_st", "timeframe": "4h"},
            expires_at=now - timedelta(hours=2),
            decided_at=now - timedelta(hours=2),
            outcome_status="TRACKING",
            outcome_mode="SIMULATED",
            outcome_entry_type="MARKET",
            outcome_is_final=False,
            outcome_pnl_usd=Decimal("-13.2000"),
            outcome_r=-0.26,
            outcome_mfe_r=0.22,
            outcome_mae_r=-0.29,
            outcome_bars_checked=7,
        )
        # Входа ещё не было: PnL не посчитан.
        waiting_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="ETH/USDT:USDT",
            base_asset="ETH",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        waiting = TradeProposal.objects.create(
            account=self.account,
            pair=waiting_pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "preset_triple_st", "timeframe": "4h"},
            expires_at=now - timedelta(hours=2),
            decided_at=now - timedelta(hours=2),
            outcome_status="TRACKING",
            outcome_mode="SIMULATED",
            outcome_is_final=False,
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        by_id = {item["obj"].id: item for item in resp.context["archived_proposals"]}
        self.assertEqual(by_id[filled.id]["outcome_label"], "В симуляции")
        self.assertEqual(by_id[waiting.id]["outcome_label"], "Ожидает входа")

    def test_closed_manual_pnl_sums_every_closed_trade_not_only_displayed_15(self):
        """Итог по закрытым сделкам считается по всем сделкам, список — по 15."""
        now = timezone.now()
        # 15 свежих сделок по −1 $ и одна старая на +100 $: она выпадает из
        # отображаемого списка, но обязана попасть в итог.
        for i in range(15):
            Position.objects.create(
                account=self.account,
                pair=self.pair,
                mode="MANUAL",
                side="LONG",
                size=Decimal("1000.00"),
                entry_price=Decimal("100.00"),
                current_price=Decimal("99.00"),
                stop_loss_price=Decimal("95.00"),
                status="CLOSED",
                realized_pnl=Decimal("-1.00"),
                opened_at=now - timedelta(hours=i),
                closed_at=now - timedelta(hours=i),
            )
        Position.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            current_price=Decimal("110.00"),
            stop_loss_price=Decimal("95.00"),
            status="CLOSED",
            realized_pnl=Decimal("100.00"),
            opened_at=now - timedelta(days=30),
            closed_at=now - timedelta(days=30),
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context["closed_manual_positions"]), 15)
        self.assertEqual(resp.context["closed_manual_pnl"], Decimal("85.00"))

    def test_paper_account_gets_signals_without_walk_forward_backtest(self):
        """В симуляции карточки создаются без бэктеста: иначе статистику не собрать."""
        from apps.market_data.tasks import _create_manual_signal_proposal

        paper = ExchangeAccount.objects.create(
            user=self.user,
            name="Paper Only",
            exchange_id="bybit",
            balance_usdt=Decimal("1000.00"),
            is_testnet=True,
            is_active=True,
        )
        pair = TradingPair.objects.create(
            exchange=paper,
            symbol="SOL/USDT:USDT",
            base_asset="SOL",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )

        prop, size_usd, qty = _create_manual_signal_proposal(
            paper,
            pair,
            {
                "pair": "SOL/USDT:USDT",
                "action": "LONG",
                "strategy": "preset_triple_st",
                "source": "studio",
                "timeframe": "4h",
                "signal_at": "2026-11-30T00:00:00+00:00",
                "entry_price": Decimal("100.00"),
                "stop_loss": Decimal("98.00"),
                "take_profit": Decimal("106.00"),
            },
        )

        self.assertIsNotNone(prop)
        self.assertEqual(prop.pair_id, pair.id)
        self.assertEqual(prop.status, "PENDING")

    def test_real_money_account_still_requires_research_gate(self):
        """Реальные деньги без бэктеста не получают карточку, даже при включённом LIVE."""
        from apps.market_data.tasks import _create_manual_signal_proposal

        real = ExchangeAccount.objects.create(
            user=self.user,
            name="Real Bybit",
            exchange_id="bybit",
            balance_usdt=Decimal("1000.00"),
            is_testnet=False,
            is_active=True,
        )
        pair = TradingPair.objects.create(
            exchange=real,
            symbol="XRP/USDT:USDT",
            base_asset="XRP",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )

        with patch.dict("os.environ", {"LIVE_TRADING_CONFIRM": "YES"}):
            prop, _, _ = _create_manual_signal_proposal(
                real,
                pair,
                {
                    "pair": "XRP/USDT:USDT",
                    "action": "LONG",
                    "strategy": "preset_triple_st",
                    "source": "studio",
                    "timeframe": "4h",
                    "signal_at": "2026-11-30T00:00:00+00:00",
                    "entry_price": Decimal("1.00"),
                    "stop_loss": Decimal("0.98"),
                    "take_profit": Decimal("1.06"),
                },
            )

        self.assertIsNone(prop)
        self.assertFalse(
            TradeProposal.objects.filter(account=real, pair=pair).exists()
        )

    def test_signals_page_explains_outcome_counters(self):
        now = timezone.now()
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=1),
            decided_at=now - timedelta(hours=1),
            outcome_status="NOT_FILLED",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_entry_type="LIMIT",
            outcome_bars_checked=4,
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=2),
            decided_at=now - timedelta(hours=2),
            outcome_status="TRACKING",
            outcome_mode="SIMULATED",
            outcome_entry_type="MARKET",
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("102.00"),
            take_profit_price=Decimal("94.00"),
            status="REJECTED",
            signal={"strategy": "trend_breakout", "timeframe": "1h"},
            expires_at=now - timedelta(hours=3),
            decided_at=now - timedelta(hours=3),
            outcome_status="NO_DATA",
            outcome_mode="SIMULATED",
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)

        stats = resp.context["archive_stats"]
        self.assertEqual(stats["total_archived"], 3)
        self.assertEqual(stats["evaluated_count"], 0)
        self.assertEqual(stats["tracking_count"], 1)
        self.assertEqual(stats["not_filled_count"], 1)
        self.assertEqual(stats["no_data_count"], 1)
        self.assertIsNone(stats["win_rate_pct"])

        hint = resp.context["outcome_label_hint"]
        self.assertIn("Win Rate", hint)
        self.assertIn("несостоявшиеся", hint)

        self.assertEqual(stats["rejected_risk_count"], 0)
        self.assertEqual(stats["exec_error_count"], 0)
        self.assertContains(resp, "Не состоялось")
        self.assertContains(resp, "цена не дошла до входа — не убыток")
        self.assertContains(resp, "Отклонено риском")
        self.assertContains(resp, "ожидают входа: 1")
        self.assertContains(resp, "нет данных: 1")
        self.assertContains(resp, "Вход: рынок/лимит")
        self.assertContains(resp, "Вход: лимит")
        self.assertContains(resp, "Вход: рынок")

        # Honest base status labels must render alongside the new counters.
        self.assertContains(resp, "Сигнал не сработал")
        self.assertContains(resp, "Ожидает входа")
        self.assertContains(resp, "Нет данных для оценки")

    def test_signals_page_failure_reason_overrides_honest_outcome_label(self):
        now = timezone.now()
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="EXPIRED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=1),
            decided_at=now - timedelta(hours=1),
            outcome_status="NOT_FILLED",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_failure_reason="PRICE_NOT_REACHED",
            outcome_bars_checked=4,
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)

        arch = resp.context["archived_proposals"][0]
        self.assertEqual(arch["outcome_status"], "NOT_FILLED")
        self.assertEqual(arch["outcome_label"], "Цена не дошла до уровня")
        self.assertContains(resp, "Цена не дошла до уровня")
        self.assertNotContains(resp, "Сигнал не сработал")

    def test_partial_http_recalculation_action_removed(self):
        """POST action='recompute_archive_outcomes' больше не пересчитывает архив."""
        base_ts = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=10)
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            status="EXPIRED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h", "step_r": 1.0},
            expires_at=base_ts + timedelta(hours=4),
            decided_at=base_ts + timedelta(hours=4),
        )
        TradeProposal.objects.filter(pk=prop.pk).update(created_at=base_ts)

        Candle.objects.bulk_create([
            Candle(
                pair=self.pair,
                timeframe="1h",
                timestamp=base_ts,
                open=Decimal("100.00"),
                high=Decimal("102.00"),
                low=Decimal("99.00"),
                close=Decimal("101.00"),
                volume=Decimal("1000.0"),
            ),
            Candle(
                pair=self.pair,
                timeframe="1h",
                timestamp=base_ts + timedelta(hours=1),
                open=Decimal("101.00"),
                high=Decimal("111.00"),
                low=Decimal("100.50"),
                close=Decimal("110.50"),
                volume=Decimal("1000.0"),
            ),
        ])

        self.client.force_login(self.user)
        resp = self.client.post(
            "/signals/",
            {
                "action": "recompute_archive_outcomes",
                "account_id": self.account.id,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Пересчёт архива завершён", resp.content.decode("utf-8", "ignore"))
        prop.refresh_from_db()
        self.assertFalse(prop.outcome_is_final)

    def test_signals_accordion_filters_and_archive_outcome_markup(self):
        now = timezone.now()
        eth_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="ETH/USDT:USDT",
            base_asset="ETH",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("108.00"),
            signal={"strategy": "triple_supertrend", "timeframe": "4h", "step_r": 1.0},
            expires_at=now + timedelta(hours=4),
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=eth_pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("400.00"),
            entry_price=Decimal("200.00"),
            stop_loss_price=Decimal("204.00"),
            take_profit_price=Decimal("190.00"),
            signal={
                "strategy": "trend_breakout",
                "timeframe": "1h",
                "step_r": 1.0,
                "arbiter": {"verdict": "REDUCE_50", "label": "Снизить объём ×0.5"},
            },
            expires_at=now + timedelta(hours=3),
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            status="CONFIRMED",
            signal={"strategy": "triple_supertrend", "timeframe": "1h"},
            expires_at=now - timedelta(hours=1),
            decided_at=now - timedelta(hours=1),
            outcome_status="TP_HIT",
            outcome_mode="ACTUAL",
            outcome_is_final=True,
            outcome_pnl_usd=Decimal("58.0000"),
            outcome_pnl_pct=5.8,
            outcome_r=2.9,
            outcome_mfe_r=3.1,
            outcome_mae_r=-0.2,
            outcome_bars_checked=6,
        )
        TradeProposal.objects.create(
            account=self.account,
            pair=eth_pair,
            mode="MANUAL",
            side="SHORT",
            size_usd=Decimal("500.00"),
            entry_price=Decimal("200.00"),
            stop_loss_price=Decimal("204.00"),
            take_profit_price=Decimal("192.00"),
            status="EXPIRED",
            signal={"strategy": "trend_breakout", "timeframe": "1h"},
            expires_at=now - timedelta(hours=2),
            decided_at=now - timedelta(hours=2),
            outcome_status="NOT_FILLED",
            outcome_mode="SIMULATED",
            outcome_is_final=True,
            outcome_bars_checked=4,
        )

        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}&tab=observed")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn('id="activeSignalsToolbar"', html)
        self.assertIn('data-sig-filter="symbol"', html)
        self.assertIn('data-sig-filter="risk"', html)
        self.assertIn('data-sig-filter="min_reward"', html)
        self.assertIn('data-sig-filter="max_size"', html)
        self.assertIn('data-sig-filter="sort"', html)
        self.assertIn('id="activeSignalsCountBadge"', html)
        self.assertIn('id="activeSignalsResetBtn"', html)
        self.assertIn('sig-acc-list', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('sig-acc-body d-none', html)
        self.assertIn("Расчёт лота: допустимый убыток", html)
        self.assertIn('id="archiveSignalsBox"', html)
        self.assertNotIn('value="recompute_archive_outcomes"', html)
        self.assertNotIn("Пересчитать итоги архива", html)
        self.assertIn("Самооценка (итог $ / R)", html)
        self.assertIn("Win Rate", html)
        self.assertIn("Profit Factor", html)
        self.assertIn("+$58.00", html)
        self.assertIn("+2.90R", html)
        self.assertIn("Сигнал не сработал", html)

    def test_archive_recalculation_hint_is_staff_only(self):
        self.client.force_login(self.user)
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertNotIn("manage.py reevaluate_outcomes", resp.content.decode("utf-8"))

        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        html = resp.content.decode("utf-8")
        self.assertIn("manage.py reevaluate_outcomes", html)
        self.assertIn('value="recompute_archive_outcomes"', html)

    @patch('apps.execution.views.call_command')
    def test_staff_can_recompute_archive_outcomes(self, mock_command):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)

        resp = self.client.post("/signals/", {
            "action": "recompute_archive_outcomes",
            "account_id": self.account.id,
        })
        self.assertEqual(resp.status_code, 302)
        mock_command.assert_called_once()

    @patch('apps.execution.views.call_command')
    def test_non_staff_cannot_recompute_archive_outcomes(self, mock_command):
        self.client.force_login(self.user)
        resp = self.client.post("/signals/", {
            "action": "recompute_archive_outcomes",
            "account_id": self.account.id,
        })
        self.assertEqual(resp.status_code, 302)
        mock_command.assert_not_called()

    def test_signals_created_ts_ms_risk_asc_sort_and_redirect_preserves_radar_params(self):
        now = timezone.now()
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("98.00"),
            take_profit_price=Decimal("106.00"),
            signal=validated_signal(self.pair, 'triple_supertrend', TripleSuperTrendStrategy().params),
            expires_at=now + timedelta(hours=4),
        )
        self.client.force_login(self.user)
        resp = self.client.get(
            f"/signals/?account_id={self.account.id}&radar_tf=1h&radar_strategy=AUTO&side_filter=LONG"
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        items = {item["obj"].id: item for item in resp.context["pending_proposals"]}
        self.assertGreaterEqual(items[prop.id]["created_ts"], 1_000_000_000_000)
        self.assertIn('value="risk_asc"', html)
        self.assertIn('Риск $ ↑', html)
        self.assertIn("data-prop-id", html)
        self.assertIn(
            f'href="?account_id={self.account.id}&radar_tf=1h&radar_strategy=AUTO&side_filter=LONG"',
            html,
        )
        self.assertIn('class="ds-pill active"', html)

        post_resp = self.client.post("/signals/", {
            "action": "set_strategy_mode",
            "account_id": self.account.id,
            "radar_tf": "1h",
            "radar_strategy": "AUTO",
            "side_filter": "LONG",
        })
        self.assertEqual(post_resp.status_code, 302)
        self.assertIn("radar_tf=1h", post_resp["Location"])
        self.assertIn("radar_strategy=AUTO", post_resp["Location"])
        self.assertIn("side_filter=LONG", post_resp["Location"])

    @patch("apps.decision.telegram.TelegramNotifier.send_position_alert")
    @patch("apps.market_data.tasks.evaluate_active_strategy_multitf", return_value={"action": "HOLD"})
    @patch("apps.market_data.tasks.evaluate_active_strategy", return_value={"action": "HOLD"})
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_scheduler_evaluates_outcomes_after_trailing_closes_manual_position(
        self, mock_collector_cls, _eval_single, _eval_multi, _mock_tg,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.execution_mode = "SIGNALS"
        gs.strategy_mode = "TRIPLE_SUPERTREND"
        gs.save()

        pos = ExecutionEngine.open_position(
            account=self.account,
            pair=self.pair,
            side="LONG",
            size_usd=Decimal("300.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            mode="MANUAL",
            trailing_step_r=Decimal("1.0"),
            strategy_name="triple_supertrend",
        )
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("300.00"),
            entry_price=Decimal("100.00"),
            stop_loss_price=Decimal("95.00"),
            status="CONFIRMED",
            position=pos,
            signal={"strategy": "triple_supertrend", "timeframe": "4h"},
            expires_at=timezone.now() + timedelta(hours=4),
            decided_at=timezone.now(),
        )

        # Mark price hits stop-loss (94.00 <= 95.00) -> Step 4 trailing closes pos -> Step 6 evaluator finalizes prop
        metric = DerivativesMetric.objects.create(
            pair=self.pair,
            timestamp=timezone.now(),
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("1000"),
            mark_price=Decimal("94.00"),
        )
        mock_collector = mock_collector_cls.return_value
        mock_collector.fetch_and_save_derivatives.return_value = metric
        mock_collector.fetch_and_save_candles.return_value = 0

        run_market_data_scheduler()

        pos.refresh_from_db()
        prop.refresh_from_db()
        self.assertEqual(pos.status, "CLOSED")
        self.assertTrue(prop.outcome_is_final)
        self.assertEqual(prop.outcome_mode, "ACTUAL")
        self.assertEqual(prop.outcome_status, "SL_HIT")


class PlanShadowStatsTests(TestCase):
    """Теневые счётчики ИИ в блоке рабочего набора."""

    def setUp(self):
        self.user = User.objects.create_user(username="plan_shadow", password="secret")
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Plan Shadow",
            exchange_id="bybit",
            balance_usdt=Decimal("3000.00"),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        SignalPlanLink.objects.create(
            pair=self.pair,
            strategy="triple_supertrend",
            timeframe="1d",
            is_enabled=True,
        )
        self.client.force_login(self.user)

    def _seed_rejected_card(self):
        """Карточка с REJECT и завершённым исходом по первой связке плана."""
        proposal = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            status="EXPIRED",
            side="LONG",
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=110,
            size_usd=1000,
            expires_at=timezone.now(),
            outcome_is_final=True,
            outcome_status="SL_HIT",
            outcome_pnl_usd=-10,
            outcome_r=-1.0,
            signal={"strategy": "triple_supertrend", "timeframe": "1d"},
        )
        SignalVerdict.objects.create(
            proposal=proposal,
            account=self.account,
            decision="REJECT",
            pair_symbol=self.pair.symbol,
            strategy="triple_supertrend",
            timeframe="1d",
        )
        return proposal

    def _shadow_badge_tag(self, html):
        """Открывающий тег бейджа теневого прогона: класс проверяется по нему.

        `ds-badge-short` и другие классы встречаются в разных блоках страницы,
        поэтому assertContains по всей странице прошёл бы при любом тоне.
        """
        marker = html.find('title="Теневой прогон')
        self.assertGreaterEqual(marker, 0, "бейдж теневого прогона не найден")
        tag_start = html.rfind("<span", 0, marker)
        return html[tag_start:html.find(">", marker) + 1]

    def _ai_column_cell(self, html):
        """Ячейка колонки «ИИ отклонил» в первой строке рабочего набора.

        Проверять по всей странице нельзя: « · PF » печатается и в колонке
        живых сделок, и совпадение нашлось бы в чужой ячейке.

        Индекс берётся из шапки по названию, а не литералом: вставка колонки
        иначе перенаправила бы проверку в соседнюю ячейку, и тест остался бы
        зелёным, читая не то поле.
        """
        box = html.find('id="workingSetBox"')
        self.assertGreaterEqual(box, 0, "блок рабочего набора не найден")
        table = html.find('<table class="ds-table">', box)
        self.assertGreaterEqual(table, 0, "таблица рабочего набора не найдена")
        thead = html[table:html.find("</thead>", table)]
        headers = [
            h.strip() for h in re.findall(r"<th\b[^>]*>(.*?)</th>", thead, re.S)
        ]
        self.assertIn("ИИ отклонил", headers, "колонка ИИ не найдена в шапке")
        body = html.find("<tbody>", table)
        row = html[body:html.find("</tr>", body)]
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        self.assertEqual(
            len(cells), len(headers),
            "число ячеек в строке не совпало с числом колонок",
        )
        return re.sub(r"\s+", " ", cells[headers.index("ИИ отклонил")]).strip()

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_plan_block_shows_shadow_counters(self, _configured):
        self._seed_rejected_card()
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertContains(response, "Тень: 1 из 30")
        # Ячейка колонки «ИИ отклонил»: и объём фильтра, и вес доказательства.
        self.assertContains(response, "завершено 1")
        row = response.context["plan_rows"][0]
        self.assertEqual(row["ai_rejected"], 1)
        self.assertEqual(row["ai_rejected_total"], 1)
        # rejected_finished=1 < 30 — тон базовый. Без этой проверки замена
        # всей цепочки на безусловный класс прошла бы незамеченной.
        self.assertIn("ds-badge-muted", self._shadow_badge_tag(response.content.decode()))

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_plan_block_says_ai_not_configured(self, _configured):
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertContains(response, "ИИ не настроен")
        self.assertFalse(response.context["ai_configured"])
        # Отсутствие ключа — не поломка. Если флаг ошибки взвестись, бейдж
        # сменился бы на «ИИ не отвечает», и оператор пошёл бы в лог за
        # несуществующей аварией. Проверяется явно, а не через текст.
        self.assertFalse(response.context["ai_status_error"])

    def test_plan_table_header_matches_body_columns(self):
        # Пропажа одного <th> сдвигает все заголовки влево относительно их
        # колонок, и таблица продолжает рендериться. Поэтому число и порядок
        # колонок проверяются явно, а не на глаз.
        response = self.client.get("/signals/", {"account_id": self.account.id})
        html = response.content.decode()
        box = html.find('id="workingSetBox"')
        self.assertGreaterEqual(box, 0, "блок рабочего набора не найден")
        start = html.find('<table class="ds-table">', box)
        self.assertGreaterEqual(start, 0, "таблица рабочего набора не найдена")
        table = html[start:]
        thead = table[:table.find("</thead>")]
        headers = [
            h.strip() for h in re.findall(r"<th\b[^>]*>(.*?)</th>", thead, re.S)
        ]
        self.assertEqual(headers, [
            "Пара", "Стратегия", "ТФ", "Сделок", "PF", "Просадка",
            "Живых сделок", "ИИ отклонил", "Гейт",
        ])
        row_html = table[table.find("</thead>"):table.find("</tbody>")]
        first_row = row_html[:row_html.find("</tr>")]
        self.assertEqual(len(re.findall(r"<td", first_row)), len(headers))

    @patch("apps.execution.views._plan_shadow_summary")
    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_plan_block_marks_bad_verdict_red(self, _configured, summary):
        # `bad` — худший случай: фильтр отбрасывает прибыль. Если цепочка
        # условий в шаблоне провалится в `else`, оператор увидит его серым,
        # как «данных пока нет». Проверяется класс, а не текст.
        summary.return_value = {
            "per_link": {},
            "total": {
                "rejected_finished": 40, "approved_finished": 5,
                "rejected_pf": 1.8, "approved_pf": 1.1, "ready": True,
                "verdict_text": "Фильтр отклоняет прибыльные сделки",
                "verdict_tone": "bad",
                "reject_share": 0.7, "alarm": False,
            },
        }
        response = self.client.get("/signals/", {"account_id": self.account.id})
        html = response.content.decode()
        # `ds-badge-short` есть и в других блоках страницы (макро-режим, стоп-лоссы),
        # поэтому проверяется именно бейдж теневого прогона: берётся его
        # открывающий тег по title, а не вся страница.
        self.assertIn("ds-badge-short", self._shadow_badge_tag(html))

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_shadow_cell_shows_zero_profit_factor(self, _configured):
        # Одна отклонённая карточка, убыток 10: gross_win=0, gross_loss=10,
        # profit_factor=0.0. Это лучший исход для фильтра, и прятать его
        # за проверкой на истинность нельзя — ноль в шаблоне ложен.
        self._seed_rejected_card()
        response = self.client.get("/signals/", {"account_id": self.account.id})
        # LANGUAGE_CODE='ru-ru' — Django локализует дробную часть в запятую.
        cell = self._ai_column_cell(response.content.decode())
        self.assertIn("PF 0,0", cell)
        self.assertEqual(response.context["plan_rows"][0]["ai_rejected_pf"], 0.0)

    @patch(
        "apps.decision.verdicts.SignalVerdictService.is_configured",
        side_effect=RuntimeError("sdk сломан"),
    )
    def test_ai_crash_is_not_reported_as_missing_key(self, _configured):
        # Сломанный провайдер и отсутствие ключа — разные диагнозы. Если
        # показать «нет ключа», оператор пойдёт искать ключ, которого не
        # потерял, вместо того чтобы идти в лог.
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertContains(response, "ошибка конфигурации")
        self.assertNotContains(response, "нет ключа провайдера")
        self.assertTrue(response.context["ai_status_error"])

    @patch(
        "apps.execution.views._plan_shadow_summary",
        side_effect=RuntimeError("сводка сломана"),
    )
    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_shadow_summary_crash_keeps_page_alive(self, _configured, _summary):
        # Падение сводки не должно ронять /signals/ в 500: это страница, по
        # которой оператор смотрит карточки. Заглушка — пустое состояние.
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Тень: 0 из 30")
        self.assertEqual(response.context["ai_shadow"]["total"]["verdict_tone"], "muted")
        self.assertFalse(response.context["ai_shadow"]["total"]["alarm"])

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=True)
    def test_badge_says_pass_disabled_when_key_present_but_flag_off(self, _configured):
        # Ключ добавили, флаг забыли: без бейджа «Без вердикта ИИ: N» растёт
        # вечно и читается как поломка.
        settings_row = SystemGlobalSettings.get_settings()
        settings_row.ai_verdict_enabled = False
        settings_row.save()
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertContains(response, "ИИ настроен, но проход выключен")
        self.assertNotContains(response, "ИИ не настроен")
        self.assertTrue(response.context["ai_pass_disabled"])

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=True)
    def test_no_pass_badge_when_pass_is_enabled(self, _configured):
        settings_row = SystemGlobalSettings.get_settings()
        settings_row.ai_verdict_enabled = True
        settings_row.save()
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertNotContains(response, "ИИ настроен, но проход выключен")
        self.assertNotContains(response, "ИИ не настроен")
        self.assertFalse(response.context["ai_pass_disabled"])

    @patch("apps.decision.verdicts.SignalVerdictService.is_configured", return_value=False)
    def test_no_pass_badge_without_key(self, _configured):
        # Два бейджа одновременно не появляются: без ключа диагноз один.
        settings_row = SystemGlobalSettings.get_settings()
        settings_row.ai_verdict_enabled = False
        settings_row.save()
        response = self.client.get("/signals/", {"account_id": self.account.id})
        self.assertContains(response, "ИИ не настроен")
        self.assertNotContains(response, "проход выключен")
        self.assertFalse(response.context["ai_pass_disabled"])


class RadarVerdictColumnTests(TestCase):
    """Колонка вердикта ИИ в строке радара."""

    def setUp(self):
        self.user = User.objects.create_user(username="radar_verdict", password="secret")
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Radar Verdict",
            exchange_id="bybit",
            balance_usdt=Decimal("3000.00"),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        SignalPlanLink.objects.create(
            pair=self.pair,
            strategy="triple_supertrend",
            timeframe="1d",
            is_enabled=True,
        )
        # Радар набора читает связки из снапшота, а не считает стратегии:
        # сетевых вызовов и пересчёта в тесте не будет.
        RadarSnapshot.objects.create(
            account=self.account,
            pair=self.pair,
            strategy_mode="WATCHLIST",
            action="LONG",
            timeframe="1d",
            computed_at=timezone.now(),
            scan_payload={
                "action": "LONG",
                "timeframe": "1d",
                "links": [
                    {
                        "action": "LONG",
                        "strategy": "triple_supertrend",
                        "timeframe": "1d",
                        "strategy_label": "Triple SuperTrend (1d)",
                        "reason": "разворот",
                        "signal_at": (timezone.now() - timedelta(hours=1)).isoformat(),
                    },
                ],
            },
        )
        self.client.force_login(self.user)

    def _make_card(self):
        proposal = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            status="PENDING",
            side="LONG",
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=110,
            size_usd=1000,
            expires_at=timezone.now() + timedelta(hours=4),
            signal={"strategy": "triple_supertrend", "timeframe": "1d"},
        )
        SignalVerdict.objects.create(
            proposal=proposal,
            account=self.account,
            decision="REJECT",
            confidence=0.756,
            reasoning="Вход против режима",
            pair_symbol=self.pair.symbol,
            strategy="triple_supertrend",
            timeframe="1d",
        )
        return proposal

    def _get_radar(self):
        return self.client.get("/signals/", {
            "account_id": self.account.id,
            "radar_strategy": "WATCHLIST",
            "radar_tf": "ALL",
        })

    def _radar_table(self, html):
        """Таблица радара, найденная по уникальному заголовку колонки.

        Брать «первую ds-table на странице» нельзя: таблиц с этим классом
        в шаблоне шесть, и первая — рабочий набор. Заголовок «Сигнал, время
        и оценка» встречается только в радаре, поэтому граница поиска
        строится от него назад к открывающему тегу таблицы.
        """
        marker = html.find("Сигнал, время и оценка")
        self.assertGreaterEqual(marker, 0, "таблица радара не найдена")
        start = html.rfind('<table class="ds-table">', 0, marker)
        self.assertGreaterEqual(start, 0, "открывающий тег таблицы радара не найден")
        return html[start:html.find("</table>", marker)]

    def test_radar_row_shows_verdict_only_with_current_card(self):
        self._make_card()
        response = self._get_radar()
        self.assertEqual(response.status_code, 200)
        ai_rows = [r for r in response.context["live_scans"] if r["ai"]]
        self.assertTrue(ai_rows, "в радаре нет строки с вердиктом ИИ")
        row = ai_rows[0]
        self.assertEqual(row["ai"]["label"], "не входи")
        self.assertEqual(row["ai"]["state"], "reject")
        self.assertContains(response, "не входи")

    def test_radar_row_without_card_has_no_verdict(self):
        response = self._get_radar()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(r["ai"] is None for r in response.context["live_scans"]))
        self.assertContains(response, "нет карточки")

    def test_card_without_verdict_is_not_reported_as_missing_card(self):
        # Карточка есть, вердикта ещё нет: проход ИИ идёт после торгового
        # цикла. Колонка не имеет права говорить «нет карточки» в строке,
        # где первая колонка показывает «Заявка #N» — это противоречие
        # в одном предложении.
        TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            status="PENDING",
            side="LONG",
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=110,
            size_usd=1000,
            expires_at=timezone.now() + timedelta(hours=4),
            signal={"strategy": "triple_supertrend", "timeframe": "1d"},
        )
        response = self._get_radar()
        self.assertEqual(response.status_code, 200)
        row = next(r for r in response.context["live_scans"] if r["pair"].id == self.pair.id)
        self.assertIsNone(row["ai"])
        self.assertTrue(row["has_card"])
        self.assertNotContains(response, "нет карточки")
        self.assertContains(response, "нет вердикта")

    def test_verdict_title_keeps_order_and_rounds_confidence(self):
        # Подсказка собирается из непустых частей: причина, затем уверенность
        # целым процентом. Порядок и округление проверяются явно, иначе
        # 0.756 могло бы остаться «75,6%» или уехать в конец строки.
        self._make_card()
        response = self._get_radar()
        self.assertContains(
            response,
            'title="Вход против режима · Уверенность: 76%"',
        )

    def test_verdict_title_shows_zero_confidence(self):
        # 0.0 — валидное значение: провайдер возвращает его, когда уверенность
        # не распознана. Проверка на истинность вместо `is not None` молча
        # выкинула бы «Уверенность: 0%», и ни один тест не упал бы.
        proposal = self._make_card()
        SignalVerdict.objects.filter(proposal=proposal).update(confidence=0.0)
        response = self._get_radar()
        self.assertContains(response, "Уверенность: 0%")

    def test_unknown_decision_does_not_render_empty_badge(self):
        # Пустой код дал бы цветную пилюлю без текста: оператор увидел бы
        # значок и не смог бы прочитать вердикт. Лучше честное «неизвестно».
        proposal = self._make_card()
        SignalVerdict.objects.filter(proposal=proposal).update(decision="")
        response = self._get_radar()
        self.assertContains(response, "неизвестно")

    def test_unavailable_verdict_title_is_error_without_leading_separator(self):
        # Пустая причина не должна оставлять разделитель в начале подсказки:
        # « · провайдер не ответил» читается как обрыв строки.
        proposal = self._make_card()
        SignalVerdict.objects.filter(proposal=proposal).update(
            decision="UNAVAILABLE",
            reasoning="",
            confidence=None,
            error="провайдер не ответил",
        )
        response = self._get_radar()
        self.assertContains(response, "нет ответа")
        self.assertContains(response, 'title="провайдер не ответил"')
        self.assertNotContains(response, 'title=" · ')

    def test_radar_table_header_matches_body_columns(self):
        # Пропажа одного <th> не роняет страницу: подписи съезжают на ячейку,
        # и «Сигнал, время и оценка» встаёт над колонкой ИИ. Поэтому число и
        # порядок колонок проверяются явно.
        self._make_card()
        response = self._get_radar()
        self.assertEqual(response.status_code, 200)
        table = self._radar_table(response.content.decode())
        thead = table[:table.find("</thead>")]
        headers = [
            re.sub(r"\s+", " ", h).strip()
            for h in re.findall(r"<th\b[^>]*>(.*?)</th>", thead, re.S)
        ]
        self.assertEqual(headers, [
            "Пара / Статус заявки",
            "Цена / Funding",
            "Сигнал, время и оценка 1h → 24h",
            "ИИ",
        ])
        row_html = table[table.find("</thead>"):table.find("</tbody>")]
        first_row = row_html[:row_html.find("</tr>")]
        self.assertEqual(len(re.findall(r"<td\b", first_row)), len(headers))
