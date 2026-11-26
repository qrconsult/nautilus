from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine
from apps.execution.streaming import RealtimeMonitor
from apps.market_data.models import Candle, DerivativesMetric
from apps.market_data.tasks import run_market_data_scheduler
from apps.risk.models import RiskSettings
from apps.strategies.services import TripleSuperTrendStrategy


class SignalCoPilotTests(TestCase):
    def setUp(self):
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
                open=Decimal(f"{price - 50:.2f}"),
                high=Decimal(f"{hi:.2f}"),
                low=Decimal(f"{lo:.2f}"),
                close=Decimal(f"{price:.2f}"),
                volume=Decimal("1000.0"),
            ))
        Candle.objects.bulk_create(candles)
        DerivativesMetric.objects.create(
            pair=self.pair,
            timestamp=timezone.now(),
            funding_rate=Decimal("0.0001"),
            open_interest=Decimal("5000.0"),
            open_interest_usd=Decimal("500000000"),
            mark_price=Decimal("84500.00"),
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

    @patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
    @patch("apps.market_data.tasks.CryptoCollector")
    def test_scheduler_in_signals_mode_creates_manual_proposal_never_auto_opens(self, mock_collector_cls, mock_tg):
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

    def test_signals_desk_view_full_manual_workflow(self):
        self.client.force_login(self.user)

        # 1. GET /signals/
        resp = self.client.get(f"/signals/?account_id={self.account.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Пульт Сигналов")

        # 2. Включение режима SIGNALS + Triple SuperTrend
        resp = self.client.post("/signals/", {
            "action": "enable_signals_mode",
            "account_id": self.account.id,
        })
        self.assertEqual(resp.status_code, 302)
        gs = SystemGlobalSettings.get_settings()
        self.assertEqual(gs.execution_mode, "SIGNALS")
        self.assertEqual(gs.strategy_mode, "TRIPLE_SUPERTREND")

        # 3. Обновление ручного депозита и риска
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
            signal={"strategy": "triple_supertrend", "timeframe": "4h", "step_r": 1.0},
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
