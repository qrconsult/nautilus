import json
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.execution.outcome_evaluator import (
    FINAL_OUTCOME_STATUSES,
    HORIZON_HOURS,
    SignalOutcomeEvaluator,
)
from apps.market_data.models import Candle


class SignalOutcomeEvaluatorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="outcome_tester", password="secret")
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Outcomes",
            exchange_id="bybit",
            balance_usdt=Decimal("5000.00"),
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
        self.base_time = datetime(2026, 11, 1, 0, 0, tzinfo=dt_timezone.utc)

    def _create_proposal(
        self,
        *,
        side: str = "LONG",
        status: str = "EXPIRED",
        entry: str = "100.0",
        stop: str = "95.0",
        tp: str | None = "110.0",
        size_usd: str = "1000.0",
        created_at=None,
        expires_hours: int = 4,
        strategy: str = "triple_supertrend",
        timeframe: str = "1h",
        step_r: float | None = 1.0,
        execution_error: str = "",
        position=None,
        decided_at=None,
        entry_type: str = "",
    ) -> TradeProposal:
        created = created_at or self.base_time
        sig = {"strategy": strategy, "timeframe": timeframe}
        if step_r is not None:
            sig["step_r"] = step_r
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side=side,
            size_usd=Decimal(size_usd),
            entry_price=Decimal(entry),
            stop_loss_price=Decimal(stop),
            take_profit_price=Decimal(tp) if tp is not None else None,
            status=status,
            signal=sig,
            execution_error=execution_error,
            expires_at=created + timedelta(hours=expires_hours),
            decided_at=decided_at or (created + timedelta(hours=expires_hours)),
            position=position,
            outcome_entry_type=entry_type,
        )
        TradeProposal.objects.filter(pk=prop.pk).update(created_at=created)
        prop.refresh_from_db()
        return prop

    def _seed_candles(self, bars: list[tuple[datetime, float, float, float, float]], timeframe: str = "1h"):
        objs = [
            Candle(
                pair=self.pair,
                timeframe=timeframe,
                timestamp=ts,
                open=Decimal(str(o)),
                high=Decimal(str(h)),
                low=Decimal(str(l)),
                close=Decimal(str(c)),
                volume=Decimal("1000.0"),
            )
            for ts, o, h, l, c in bars
        ]
        Candle.objects.bulk_create(objs)

    def test_evaluate_account_covers_every_non_final_proposal_not_just_newest_fifty(self):
        """Оценка исходов доходит до старых записей, а не только до 50 свежих."""
        props = [
            self._create_proposal(created_at=self.base_time + timedelta(hours=i))
            for i in range(60)
        ]
        TradeProposal.objects.filter(pk__in=[p.pk for p in props]).update(
            outcome_status="TRACKING", outcome_is_final=False,
        )

        seen: list[int] = []
        with patch.object(
            SignalOutcomeEvaluator,
            "evaluate_proposal",
            side_effect=lambda prop, **kwargs: seen.append(prop.pk),
        ):
            summary = SignalOutcomeEvaluator.evaluate_account(
                self.account, now=self.base_time + timedelta(hours=200),
            )

        self.assertEqual(len(seen), 60)
        self.assertEqual(set(seen), {p.pk for p in props})
        self.assertEqual(summary["checked"], 60)

    def test_long_and_short_tp_hit_deducts_fees_and_slippage(self):
        long_prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0", size_usd="1000.0",
        )
        t0 = self.base_time
        self._seed_candles([
            (t0, 100.0, 102.0, 99.0, 101.0),
            (t0 + timedelta(hours=1), 101.0, 111.0, 100.5, 110.5),
        ])
        now = t0 + timedelta(hours=10)
        res_long = SignalOutcomeEvaluator.evaluate_proposal(long_prop, now=now)
        res_long.refresh_from_db()

        self.assertEqual(res_long.outcome_status, "TP_HIT")
        self.assertEqual(res_long.outcome_mode, "SIMULATED")
        self.assertTrue(res_long.outcome_is_final)
        self.assertGreater(float(res_long.outcome_pnl_usd), 0.0)
        # Gross TP without fees/slippage = $1000 * (110 - 100) / 100 = $100
        self.assertLess(float(res_long.outcome_pnl_usd), 100.0)
        # Legacy proposals charge both fees against the opening $1000.
        self.assertAlmostEqual(float(res_long.outcome_pnl_usd), (109.945 - 100.05) * 1000 / 100.05 - 1, places=4)
        self.assertGreater(res_long.outcome_r, 1.8)
        self.assertGreaterEqual(res_long.outcome_mfe_r, 2.0)

        # SHORT case on a separate pair/time window
        short_pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="ETH/USDT:USDT",
            base_asset="ETH",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        short_prop = self._create_proposal(
            side="SHORT", entry="100.0", stop="105.0", tp="90.0", size_usd="1000.0",
        )
        short_prop.pair = short_pair
        short_prop.save(update_fields=["pair"])
        Candle.objects.bulk_create([
            Candle(
                pair=short_pair, timeframe="1h", timestamp=t0,
                open=Decimal("100.0"), high=Decimal("101.0"), low=Decimal("98.5"), close=Decimal("99.0"),
                volume=Decimal("500.0"),
            ),
            Candle(
                pair=short_pair, timeframe="1h", timestamp=t0 + timedelta(hours=1),
                open=Decimal("99.0"), high=Decimal("99.5"), low=Decimal("89.0"), close=Decimal("90.0"),
                volume=Decimal("500.0"),
            ),
        ])
        res_short = SignalOutcomeEvaluator.evaluate_proposal(short_prop, now=now)
        self.assertEqual(res_short.outcome_status, "TP_HIT")
        self.assertEqual(res_short.outcome_mode, "SIMULATED")
        self.assertTrue(res_short.outcome_is_final)
        self.assertGreater(float(res_short.outcome_pnl_usd), 0.0)
        self.assertLess(float(res_short.outcome_pnl_usd), 100.0)
        self.assertAlmostEqual(float(res_short.outcome_pnl_usd), (99.95 - 90.045) * 1000 / 99.95 - 1, places=4)
        self.assertGreater(res_short.outcome_r, 1.8)

    def test_worst_case_sl_beats_tp_on_same_candle(self):
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0", size_usd="1000.0",
        )
        t0 = self.base_time
        self._seed_candles([
            (t0, 100.0, 101.0, 99.0, 100.5),
            # Touches both SL (<=95) and TP (>=110) in the same bar
            (t0 + timedelta(hours=1), 100.5, 115.0, 93.0, 112.0),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=10))
        self.assertEqual(res.outcome_status, "SL_HIT")
        self.assertTrue(res.outcome_is_final)
        self.assertLess(float(res.outcome_pnl_usd), 0.0)
        self.assertLessEqual(res.outcome_r, -1.0)

    def test_dynamic_trailing_beyond_four_r_without_lookahead_and_breakeven_classification(self):
        t0 = self.base_time
        # 1) Price reaches +5.5R on bar 2 (while dipping below +4R on bar 2 itself -> must NOT lookahead-stop on bar 2!),
        #    then reverses on bar 3 -> locks +4.0R (not capped at +3R!).
        prop_trail = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="140.0", size_usd="1000.0",
            strategy="triple_supertrend", step_r=1.0,
        )
        self._seed_candles([
            (t0, 100.0, 102.0, 99.0, 101.0),
            # +5.5R high = 100 + 5.5*5 = 127.5; low = 118 (< 120, > 95)
            (t0 + timedelta(hours=1), 101.0, 127.5, 118.0, 125.0),
            # Reverses to 119 -> hits +4.0R trailing stop at 120
            (t0 + timedelta(hours=2), 125.0, 125.5, 119.0, 119.5),
        ])
        res_trail = SignalOutcomeEvaluator.evaluate_proposal(prop_trail, now=t0 + timedelta(hours=10))
        self.assertEqual(res_trail.outcome_status, "TRAILING_PROFIT")
        self.assertTrue(res_trail.outcome_is_final)
        self.assertGreater(res_trail.outcome_r, 3.5)
        # Рыночный вход: fill = 100 * (1 + SLIPPAGE) = 100.05, риск = 5.05.
        effective_entry = 100.0 * (1 + SignalOutcomeEvaluator.SLIPPAGE)
        expected_mfe = (127.5 - effective_entry) / (effective_entry - 95.0)
        self.assertAlmostEqual(res_trail.outcome_mfe_r, round(expected_mfe, 4), places=3)

        # 2) Reaches +1.2R on bar 2 -> moves stop to BE (entry=100), reverses on bar 3 -> BREAKEVEN
        Candle.objects.all().delete()
        prop_be = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="130.0", size_usd="1000.0",
            strategy="trend_breakout", step_r=1.0,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=1), 100.5, 106.0, 100.0, 104.0),  # +1.2R
            (t0 + timedelta(hours=2), 104.0, 104.5, 98.0, 98.5),    # hits BE at 100.0
        ])
        res_be = SignalOutcomeEvaluator.evaluate_proposal(prop_be, now=t0 + timedelta(hours=10))
        self.assertEqual(res_be.outcome_status, "BREAKEVEN")
        self.assertTrue(res_be.outcome_is_final)
        self.assertLess(abs(res_be.outcome_r), 0.25)

        # 3) mean_reversion disables trailing even after +1.5R
        Candle.objects.all().delete()
        prop_mr = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="120.0", size_usd="1000.0",
            strategy="mean_reversion", step_r=None,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=1), 100.5, 107.5, 100.0, 106.0),  # +1.5R
            (t0 + timedelta(hours=2), 106.0, 106.0, 99.0, 99.5),    # passes entry (no BE!)
            (t0 + timedelta(hours=3), 99.5, 100.0, 94.0, 94.5),     # hits initial SL
        ])
        res_mr = SignalOutcomeEvaluator.evaluate_proposal(prop_mr, now=t0 + timedelta(hours=10))
        self.assertEqual(res_mr.outcome_status, "SL_HIT")
        self.assertTrue(res_mr.outcome_is_final)

    def test_missing_tp_trailing_and_time_exit_plus_zero_size_guard(self):
        t0 = self.base_time
        # 1) take_profit_price=None exits via trailing
        prop_no_tp = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp=None, size_usd="1000.0",
            strategy="volatility_squeeze", step_r=1.0,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=1), 100.5, 111.0, 100.0, 110.0),  # +2.2R -> locks +1.0R (105)
            (t0 + timedelta(hours=2), 110.0, 110.5, 104.0, 104.5),  # hits +1.0R stop
        ])
        res_trail = SignalOutcomeEvaluator.evaluate_proposal(prop_no_tp, now=t0 + timedelta(hours=10))
        self.assertEqual(res_trail.outcome_status, "TRAILING_PROFIT")
        self.assertTrue(res_trail.outcome_is_final)
        self.assertGreater(res_trail.outcome_r, 0.8)

        # 2) take_profit_price=None with mean_reversion -> TIME_EXIT_WIN / TIME_EXIT_LOSS after horizon
        Candle.objects.all().delete()
        horizon_h = HORIZON_HOURS["1h"]
        prop_win = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp=None, size_usd="1000.0",
            strategy="mean_reversion", timeframe="1h", step_r=None,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=horizon_h - 1), 100.5, 103.5, 100.0, 103.0),
        ])
        res_win = SignalOutcomeEvaluator.evaluate_proposal(
            prop_win, now=t0 + timedelta(hours=horizon_h + 1),
        )
        self.assertEqual(res_win.outcome_status, "TIME_EXIT_WIN")
        self.assertTrue(res_win.outcome_is_final)
        self.assertGreater(float(res_win.outcome_pnl_usd), 0.0)

        Candle.objects.all().delete()
        prop_loss = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp=None, size_usd="1000.0",
            strategy="mean_reversion", timeframe="1h", step_r=None,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=horizon_h - 1), 100.5, 101.0, 97.5, 98.0),
        ])
        res_loss = SignalOutcomeEvaluator.evaluate_proposal(
            prop_loss, now=t0 + timedelta(hours=horizon_h + 1),
        )
        self.assertEqual(res_loss.outcome_status, "TIME_EXIT_LOSS")
        self.assertTrue(res_loss.outcome_is_final)
        self.assertLess(float(res_loss.outcome_pnl_usd), 0.0)

        # 3) Zero size & zero risk guards (no ZeroDivisionError)
        prop_zero_size = self._create_proposal(size_usd="0.0")
        res_zs = SignalOutcomeEvaluator.evaluate_proposal(prop_zero_size, now=t0 + timedelta(hours=10))
        self.assertEqual(res_zs.outcome_status, "NOT_FILLED")
        self.assertTrue(res_zs.outcome_is_final)
        self.assertEqual(res_zs.outcome_pnl_usd, Decimal("0.0000"))

        prop_zero_risk = self._create_proposal(entry="100.0", stop="100.0", size_usd="1000.0")
        res_zr = SignalOutcomeEvaluator.evaluate_proposal(prop_zero_risk, now=t0 + timedelta(hours=10))
        self.assertEqual(res_zr.outcome_status, "NOT_FILLED")
        self.assertTrue(res_zr.outcome_is_final)
        self.assertEqual(res_zr.outcome_pnl_usd, Decimal("0.0000"))

    def test_not_filled_vs_no_data_coverage(self):
        t0 = self.base_time
        # 1) Candles present in [created_at .. expires_at] but never reach entry (100) and > 0.5% away
        prop_miss = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0", expires_hours=2,
        )
        self._seed_candles([
            (t0, 103.0, 105.0, 102.0, 104.0),
            (t0 + timedelta(hours=1), 104.0, 106.0, 103.0, 105.0),
        ])
        res_miss = SignalOutcomeEvaluator.evaluate_proposal(prop_miss, now=t0 + timedelta(hours=10))
        self.assertEqual(res_miss.outcome_status, "NOT_FILLED")
        self.assertTrue(res_miss.outcome_is_final)
        self.assertEqual(res_miss.outcome_pnl_usd, Decimal("0.0000"))

        # 2) Historical proposal (>6h old) with 0 candles covering [created_at .. expires_at] -> NO_DATA
        Candle.objects.all().delete()
        prop_old = self._create_proposal(
            created_at=t0 - timedelta(days=30), expires_hours=4,
        )
        # Seed only recent candles (outside historical proposal's entry window)
        self._seed_candles([(t0, 100.0, 105.0, 99.0, 104.0)])
        res_old = SignalOutcomeEvaluator.evaluate_proposal(prop_old, now=t0 + timedelta(hours=10))
        self.assertEqual(res_old.outcome_status, "NO_DATA")
        self.assertTrue(res_old.outcome_is_final)
        self.assertIsNone(res_old.outcome_pnl_usd)

        # 3) Fresh (<6h) without candles -> TRACKING (outcome_is_final=False)
        Candle.objects.all().delete()
        prop_fresh = self._create_proposal(created_at=t0, expires_hours=4)
        res_fresh = SignalOutcomeEvaluator.evaluate_proposal(prop_fresh, now=t0 + timedelta(hours=2))
        self.assertEqual(res_fresh.outcome_status, "TRACKING")
        self.assertFalse(res_fresh.outcome_is_final)

        # 4) execution_error indicating 75%+ missed before entry -> NOT_FILLED immediately
        prop_err = self._create_proposal(
            created_at=t0, expires_hours=4,
            execution_error="Цена уже прошла 75%+ пути к цели — вход с опозданием невыгоден",
        )
        res_err = SignalOutcomeEvaluator.evaluate_proposal(prop_err, now=t0 + timedelta(hours=10))
        self.assertEqual(res_err.outcome_status, "NOT_FILLED")
        self.assertTrue(res_err.outcome_is_final)
        self.assertEqual(res_err.outcome_pnl_usd, Decimal("0.0000"))

        # 5) Backfilling candles + evaluate_account(include_no_data=True) re-evaluates NO_DATA
        Candle.objects.all().delete()
        self._seed_candles([
            (prop_old.created_at, 100.0, 102.0, 99.5, 101.0),
            (prop_old.created_at + timedelta(hours=1), 101.0, 111.0, 100.5, 110.5),
        ])
        recheck = SignalOutcomeEvaluator.evaluate_account(
            self.account, include_no_data=True, now=t0 + timedelta(hours=10),
        )
        prop_old.refresh_from_db()
        self.assertGreaterEqual(recheck["checked"], 1)
        self.assertEqual(prop_old.outcome_status, "TP_HIT")
        self.assertTrue(prop_old.outcome_is_final)

        # 6) 15m candles covering window are preferred over 1h when available
        Candle.objects.all().delete()
        prop_15m = self._create_proposal(
            created_at=t0, expires_hours=1, timeframe="15m",
            entry="100.0", stop="95.0", tp="110.0",
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(minutes=15), 100.5, 111.0, 100.0, 110.5),
        ], timeframe="15m")
        res_15m = SignalOutcomeEvaluator.evaluate_proposal(prop_15m, now=t0 + timedelta(hours=2))
        self.assertEqual(res_15m.outcome_status, "TP_HIT")
        self.assertEqual(res_15m.outcome_bars_checked, 2)

        # 7) FAILED proposal marks final with empty outcome_status
        prop_fail = self._create_proposal(status="FAILED")
        res_fail = SignalOutcomeEvaluator.evaluate_proposal(prop_fail, now=t0 + timedelta(hours=2))
        self.assertEqual(res_fail.outcome_status, "")
        self.assertEqual(res_fail.outcome_mode, "")
        self.assertTrue(res_fail.outcome_is_final)

    def test_confirmed_open_then_closed_position_sync_and_final_skip(self):
        pos = Position.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            status="OPEN",
            entry_price=Decimal("100.00"),
            current_price=Decimal("102.50"),
            size=Decimal("10.0"),
            leverage=1,
            stop_loss_price=Decimal("95.00"),
            initial_stop_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            unrealized_pnl=Decimal("25.0000"),
        )
        prop = self._create_proposal(
            status="CONFIRMED", entry="100.0", stop="95.0", tp="110.0", size_usd="1000.0",
            position=pos,
        )

        # Step 1: OPEN position -> LIVE_POSITION (not final)
        summary1 = SignalOutcomeEvaluator.evaluate_account(self.account, now=self.base_time + timedelta(hours=2))
        prop.refresh_from_db()
        self.assertEqual(summary1["checked"], 1)
        self.assertEqual(prop.outcome_status, "LIVE_POSITION")
        self.assertEqual(prop.outcome_mode, "ACTUAL")
        self.assertFalse(prop.outcome_is_final)
        self.assertEqual(prop.outcome_pnl_usd, Decimal("25.0000"))

        # Step 2: Close position in profit -> re-running evaluate_account finalizes ACTUAL
        pos.status = "CLOSED"
        pos.exit_price = Decimal("110.00")
        pos.realized_pnl = Decimal("98.5000")
        pos.unrealized_pnl = Decimal("0.0000")
        pos.closed_at = self.base_time + timedelta(hours=3)
        pos.save()

        summary2 = SignalOutcomeEvaluator.evaluate_account(self.account, now=self.base_time + timedelta(hours=4))
        prop.refresh_from_db()
        self.assertEqual(summary2["finalized"], 1)
        self.assertTrue(prop.outcome_is_final)
        self.assertEqual(prop.outcome_mode, "ACTUAL")
        self.assertEqual(prop.outcome_status, "TP_HIT")
        self.assertEqual(prop.outcome_pnl_usd, Decimal("98.5000"))
        self.assertAlmostEqual(prop.outcome_r, 98.5 / 50.0, places=2)

        # Step 3: Repeated call skips outcome_is_final=True even if position changes
        Position.objects.filter(pk=pos.pk).update(realized_pnl=Decimal("999.0000"))
        summary3 = SignalOutcomeEvaluator.evaluate_account(self.account, now=self.base_time + timedelta(hours=5))
        prop.refresh_from_db()
        self.assertEqual(summary3["checked"], 0)
        self.assertEqual(prop.outcome_pnl_usd, Decimal("98.5000"))

    def test_summarize_counts_duplicate_cards_separately_and_keeps_them_out_of_pnl(self):
        """Дубль карточки не должен попадать ни в PnL, ни в «Не состоялось»."""
        p_real = self._create_proposal(strategy="preset_triple_st")
        p_real.outcome_status = "SL_HIT"
        p_real.outcome_is_final = True
        p_real.outcome_pnl_usd = Decimal("-55.0000")
        p_real.outcome_r = -1.0

        p_dup = self._create_proposal(strategy="preset_triple_st")
        p_dup.outcome_status = "NOT_FILLED"
        p_dup.outcome_is_final = True
        p_dup.outcome_failure_reason = "DUPLICATE"
        p_dup.outcome_pnl_usd = None
        p_dup.outcome_r = None

        stats = SignalOutcomeEvaluator.summarize([p_real, p_dup])

        self.assertEqual(stats["total_archived"], 2)
        self.assertEqual(stats["duplicate_count"], 1)
        self.assertEqual(stats["not_filled_count"], 0)
        self.assertEqual(stats["evaluated_count"], 1)
        self.assertAlmostEqual(stats["total_pnl_usd"], -55.0, places=2)

    def test_summarize_excludes_breakeven_tracking_not_filled_no_data_from_win_rate_and_kpis(self):
        p_win1 = self._create_proposal(strategy="triple_supertrend")
        p_win1.outcome_status = "TP_HIT"
        p_win1.outcome_is_final = True
        p_win1.outcome_pnl_usd = Decimal("100.0000")
        p_win1.outcome_r = 2.0

        p_win2 = self._create_proposal(strategy="trend_breakout")
        p_win2.outcome_status = "TRAILING_PROFIT"
        p_win2.outcome_is_final = True
        p_win2.outcome_pnl_usd = Decimal("50.0000")
        p_win2.outcome_r = 1.0

        p_loss = self._create_proposal(strategy="triple_supertrend")
        p_loss.outcome_status = "SL_HIT"
        p_loss.outcome_is_final = True
        p_loss.outcome_pnl_usd = Decimal("-50.0000")
        p_loss.outcome_r = -1.0

        p_be = self._create_proposal(strategy="trend_breakout")
        p_be.outcome_status = "BREAKEVEN"
        p_be.outcome_is_final = True
        p_be.outcome_pnl_usd = Decimal("-1.0000")
        p_be.outcome_r = -0.02

        p_track = self._create_proposal(strategy="triple_supertrend")
        p_track.outcome_status = "TRACKING"
        p_track.outcome_is_final = False
        p_track.outcome_pnl_usd = Decimal("30.0000")
        p_track.outcome_r = 0.6

        p_live = self._create_proposal(status="CONFIRMED", strategy="trend_breakout")
        p_live.outcome_status = "LIVE_POSITION"
        p_live.outcome_is_final = False
        p_live.outcome_pnl_usd = Decimal("40.0000")
        p_live.outcome_r = 0.8

        p_nf = self._create_proposal(strategy="mean_reversion")
        p_nf.outcome_status = "NOT_FILLED"
        p_nf.outcome_is_final = True
        p_nf.outcome_pnl_usd = Decimal("0.0000")
        p_nf.outcome_r = 0.0

        p_nd = self._create_proposal(strategy="mean_reversion")
        p_nd.outcome_status = "NO_DATA"
        p_nd.outcome_is_final = True
        p_nd.outcome_pnl_usd = None
        p_nd.outcome_r = None

        stats = SignalOutcomeEvaluator.summarize([
            p_win1, p_win2, p_loss, p_be, p_track, p_live, p_nf, p_nd,
        ])

        self.assertEqual(FINAL_OUTCOME_STATUSES, frozenset({
            "TP_HIT", "SL_HIT", "TRAILING_PROFIT", "BREAKEVEN", "TIME_EXIT_WIN", "TIME_EXIT_LOSS",
        }))
        self.assertEqual(stats["total_archived"], 8)
        self.assertEqual(stats["evaluated_count"], 4)
        self.assertEqual(stats["wins_count"], 2)
        self.assertEqual(stats["losses_count"], 1)
        self.assertEqual(stats["breakeven_count"], 1)
        self.assertEqual(stats["tracking_count"], 2)
        self.assertEqual(stats["not_filled_count"], 1)
        self.assertEqual(stats["no_data_count"], 1)
        # Win rate = 2 / (2 + 1) * 100 = 66.7% (BREAKEVEN excluded from denominator!)
        self.assertEqual(stats["win_rate_pct"], 66.7)
        # Avg R = round((2.0 + 1.0 - 1.0 - 0.02) / 4, 2) = 0.49
        self.assertAlmostEqual(stats["avg_r"], 0.49, places=2)
        self.assertAlmostEqual(stats["total_pnl_usd"], 99.0, places=2)
        # Profit factor = 150 / 51 = 2.94
        self.assertAlmostEqual(stats["profit_factor"], 2.94, places=2)
        self.assertEqual(stats["profit_factor_label"], "2,94")

        by_strat = stats["by_strategy"]
        self.assertIn("triple_supertrend", by_strat)
        self.assertIn("trend_breakout", by_strat)
        self.assertNotIn("mean_reversion", by_strat)
        self.assertEqual(by_strat["triple_supertrend"]["count"], 2)
        self.assertEqual(by_strat["triple_supertrend"]["wins"], 1)
        self.assertEqual(by_strat["triple_supertrend"]["losses"], 1)
        self.assertEqual(by_strat["triple_supertrend"]["win_rate_pct"], 50.0)
        self.assertEqual(by_strat["trend_breakout"]["count"], 2)
        self.assertEqual(by_strat["trend_breakout"]["wins"], 1)
        self.assertEqual(by_strat["trend_breakout"]["losses"], 0)
        self.assertEqual(by_strat["trend_breakout"]["breakeven"], 1)
        self.assertEqual(by_strat["trend_breakout"]["win_rate_pct"], 100.0)

    def test_summarize_shows_tiny_profit_factor_as_less_than_one_percent(self):
        """Профит-фактор 0,003 нельзя показывать как «0,00»: это не «нет убытков»."""
        win = self._create_proposal(strategy="triple_supertrend")
        win.outcome_status = "TP_HIT"
        win.outcome_is_final = True
        win.outcome_pnl_usd = Decimal("0.3000")
        win.outcome_r = 0.01

        loss = self._create_proposal(strategy="triple_supertrend")
        loss.outcome_status = "SL_HIT"
        loss.outcome_is_final = True
        loss.outcome_pnl_usd = Decimal("-100.0000")
        loss.outcome_r = -1.0

        stats = SignalOutcomeEvaluator.summarize([win, loss])

        self.assertEqual(stats["profit_factor"], 0.0)
        self.assertEqual(stats["profit_factor_label"], "< 0,01")

    def test_summarize_separates_rejected_risk_and_execution_errors(self):
        win = self._create_proposal(strategy="triple_supertrend")
        win.outcome_status = "TP_HIT"
        win.outcome_is_final = True
        win.outcome_pnl_usd = Decimal("50.0000")
        win.outcome_r = 1.0

        rejected = self._create_proposal(strategy="mean_reversion")
        rejected.outcome_status = "NOT_FILLED"
        rejected.outcome_failure_reason = "INVALID_RISK"
        rejected.outcome_pnl_usd = Decimal("0.0000")

        failed = self._create_proposal(strategy="trend_breakout")
        failed.outcome_status = "NOT_FILLED"
        failed.outcome_failure_reason = "EXEC_ERROR"
        failed.outcome_pnl_usd = Decimal("0.0000")

        stats = SignalOutcomeEvaluator.summarize([win, rejected, failed])

        self.assertEqual(stats["wins_count"], 1)
        self.assertEqual(stats["losses_count"], 0)
        self.assertEqual(stats["rejected_risk_count"], 1)
        self.assertEqual(stats["exec_error_count"], 1)
        self.assertEqual(stats["not_filled_count"], 0)

    def test_gap_down_past_breakeven_stop_classifies_as_sl_hit_not_breakeven(self):
        t0 = self.base_time
        prop_win = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0", size_usd="1000.0",
            strategy="trend_breakout", step_r=1.0,
        )
        prop_win.outcome_status = "TP_HIT"
        prop_win.outcome_is_final = True
        prop_win.outcome_pnl_usd = Decimal("100.0000")
        prop_win.outcome_r = 2.0
        prop_win.save()

        prop_gap = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="140.0", size_usd="1000.0",
            strategy="trend_breakout", step_r=1.0,
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=1), 100.5, 106.0, 100.0, 104.0),  # +1.2R -> moves stop to BE (100.0)
            (t0 + timedelta(hours=2), 87.5, 88.0, 87.0, 87.5),      # gaps open -2.5R against trade
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop_gap, now=t0 + timedelta(hours=10))
        res.refresh_from_db()

        self.assertEqual(res.outcome_status, "SL_HIT")
        self.assertTrue(res.outcome_is_final)
        self.assertLessEqual(res.outcome_r, -2.5)
        self.assertLess(float(res.outcome_pnl_usd), -120.0)

        stats = SignalOutcomeEvaluator.summarize([prop_win, res])
        self.assertEqual(stats["wins_count"], 1)
        self.assertEqual(stats["losses_count"], 1)
        self.assertEqual(stats["breakeven_count"], 0)
        self.assertEqual(stats["win_rate_pct"], 50.0)

    def test_stalled_ingestion_without_post_expiry_bars_stays_tracking_until_candles_arrive(self):
        t0 = self.base_time
        prop = self._create_proposal(created_at=t0, expires_hours=4)
        # Seed only a bar BEFORE expires_at (outside [created_at .. expires_at] too)
        self._seed_candles([
            (t0 - timedelta(hours=5), 100.0, 101.0, 99.0, 100.0),
        ])
        # > 6h old, yet no closed candle at/after expires_at -> stalled ingestion -> TRACKING
        res_stalled = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=12))
        self.assertEqual(res_stalled.outcome_status, "TRACKING")
        self.assertFalse(res_stalled.outcome_is_final)

        # Now candles resume AFTER expires_at (still none inside [created_at .. expires_at]) -> NO_DATA
        self._seed_candles([
            (t0 + timedelta(hours=6), 100.0, 101.0, 99.0, 100.0),
        ])
        res_final = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=12))
        self.assertEqual(res_final.outcome_status, "NO_DATA")
        self.assertTrue(res_final.outcome_is_final)

    def test_partial_15m_falls_back_to_1h_when_1h_goes_further(self):
        t0 = self.base_time
        prop = self._create_proposal(
            created_at=t0, expires_hours=1, timeframe="15m",
            entry="100.0", stop="95.0", tp="110.0",
        )
        # Partial 15m stops after 30m (no TP/SL hit)
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(minutes=15), 100.5, 102.0, 100.0, 101.5),
        ], timeframe="15m")
        # 1h continues through horizon and hits TP at +10h
        self._seed_candles([
            (t0, 100.0, 102.0, 99.5, 101.5),
            (t0 + timedelta(hours=10), 101.5, 111.0, 101.0, 110.5),
            (t0 + timedelta(hours=23), 110.5, 111.0, 109.0, 110.0),
        ], timeframe="1h")

        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=25))
        self.assertEqual(res.outcome_status, "TP_HIT")
        self.assertTrue(res.outcome_is_final)

    def test_truncated_tail_before_horizon_end_stays_tracking(self):
        t0 = self.base_time
        horizon_h = HORIZON_HOURS["1h"]
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp=None, size_usd="1000.0",
            strategy="mean_reversion", timeframe="1h", step_r=None,
        )
        # Candles end at +10h, well short of horizon_end - 2h (+46h)
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=10), 100.5, 103.5, 100.0, 103.0),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(
            prop, now=t0 + timedelta(hours=horizon_h + 2),
        )
        self.assertEqual(res.outcome_status, "TRACKING")
        self.assertFalse(res.outcome_is_final)
        self.assertIsNone(res.outcome_exit_price)

    def test_confirmed_manual_small_loss_without_moved_stop_and_legacy_side_filter(self):
        t0 = self.base_time
        # 1) Manual close at small loss (-0.1R) where stop never moved -> TIME_EXIT_LOSS (not BREAKEVEN)
        pos_unmoved = Position.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            status="CLOSED",
            entry_price=Decimal("100.00"),
            current_price=Decimal("99.50"),
            exit_price=Decimal("99.50"),
            size=Decimal("10.0"),
            leverage=1,
            stop_loss_price=Decimal("95.00"),
            initial_stop_price=Decimal("95.00"),
            take_profit_price=Decimal("110.00"),
            realized_pnl=Decimal("-5.0000"),
            closed_at=t0 + timedelta(hours=2),
        )
        prop_unmoved = self._create_proposal(
            status="CONFIRMED", side="LONG", entry="100.0", stop="95.0", tp="110.0",
            size_usd="1000.0", position=pos_unmoved,
        )
        res_unmoved = SignalOutcomeEvaluator.evaluate_proposal(prop_unmoved, now=t0 + timedelta(hours=3))
        self.assertEqual(res_unmoved.outcome_status, "TIME_EXIT_LOSS")
        self.assertTrue(res_unmoved.outcome_is_final)

        # 2) Legacy unlinked lookup must match side (must NOT link LONG proposal to SHORT position)
        wrong_side_pos = Position.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="SHORT",
            status="CLOSED",
            entry_price=Decimal("100.00"),
            current_price=Decimal("90.00"),
            exit_price=Decimal("90.00"),
            size=Decimal("10.0"),
            leverage=1,
            stop_loss_price=Decimal("105.00"),
            initial_stop_price=Decimal("105.00"),
            take_profit_price=Decimal("90.00"),
            realized_pnl=Decimal("100.0000"),
            closed_at=t0 + timedelta(hours=2),
        )
        Position.objects.filter(pk=wrong_side_pos.pk).update(opened_at=t0 + timedelta(hours=4))
        prop_unlinked = self._create_proposal(
            status="CONFIRMED", side="LONG", entry="100.0", stop="95.0", tp="110.0",
            size_usd="1000.0", position=None, decided_at=t0 + timedelta(hours=4),
        )
        self._seed_candles([
            (t0, 100.0, 101.0, 99.5, 100.5),
            (t0 + timedelta(hours=1), 100.5, 101.0, 94.0, 94.5),
        ])
        res_unlinked = SignalOutcomeEvaluator.evaluate_proposal(prop_unlinked, now=t0 + timedelta(hours=6))
        res_unlinked.refresh_from_db()
        self.assertIsNone(res_unlinked.position)
        self.assertEqual(res_unlinked.outcome_mode, "SIMULATED")

    def test_market_entry_fills_at_next_bar_open(self):
        t0 = self.base_time
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp=None,
            size_usd="1000.0", timeframe="1h", strategy="triple_supertrend",
            step_r=1.0, entry_type="MARKET",
        )
        # Цена не касается 100.0, но рыночный вход исполняется по открытию первой свечи.
        self._seed_candles([
            (t0, 100.2, 101.0, 100.1, 100.5),
            (t0 + timedelta(hours=1), 100.5, 110.0, 100.0, 109.0),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=10))
        res.refresh_from_db()

        self.assertNotEqual(res.outcome_status, "NOT_FILLED")
        effective_entry = 100.2 * (1 + SignalOutcomeEvaluator.SLIPPAGE)
        expected_mfe = (110.0 - effective_entry) / (effective_entry - 95.0)
        self.assertAlmostEqual(res.outcome_mfe_r, round(expected_mfe, 4), places=3)

    def test_gap_through_stop_is_not_filled_with_gap_reason(self):
        t0 = self.base_time
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0",
            size_usd="1000.0", entry_type="MARKET",
        )
        self._seed_candles([
            (t0, 90.0, 91.0, 89.0, 90.5),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=10))
        res.refresh_from_db()

        self.assertEqual(res.outcome_status, "NOT_FILLED")
        self.assertEqual(res.outcome_failure_reason, "GAP")

    def test_market_gap_raw_open_below_stop_is_not_filled(self):
        # Сырое открытие 94.97 уже ниже стопа 95.0, но после slippage рыночный
        # fill ~= 95.017 > stop, поэтому проверка только по fill была fail-open.
        t0 = self.base_time
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0",
            size_usd="1000.0", entry_type="MARKET",
        )
        self._seed_candles([
            (t0, 94.97, 95.5, 94.9, 95.2),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=10))
        res.refresh_from_db()

        self.assertEqual(res.outcome_status, "NOT_FILLED")
        self.assertEqual(res.outcome_failure_reason, "GAP")

    def test_legacy_classification_uses_adaptive_bars(self):
        prop = self._create_proposal(entry="100.0")
        bars = [
            (self.base_time, 100.1, 101.0, 99.5, 100.5, 1000.0),
            (self.base_time + timedelta(hours=1), 100.5, 102.0, 100.0, 101.5, 1000.0),
        ]
        self.assertEqual(SignalOutcomeEvaluator._classify_entry_type(prop, bars), "MARKET")

    def test_legacy_classification_far_open_is_limit_and_db_field_wins(self):
        prop = self._create_proposal(entry="100.0")
        far_bars = [(self.base_time, 103.0, 105.0, 102.0, 104.0, 1000.0)]
        self.assertEqual(SignalOutcomeEvaluator._classify_entry_type(prop, far_bars), "LIMIT")

        prop.signal = {"strategy": "triple_supertrend", "entry_type": "MARKET"}
        prop.save(update_fields=["signal"])
        self.assertEqual(SignalOutcomeEvaluator._classify_entry_type(prop, far_bars), "MARKET")

        prop.outcome_entry_type = "LIMIT"
        prop.save(update_fields=["outcome_entry_type"])
        close_bars = [(self.base_time, 100.0, 101.0, 99.5, 100.5, 1000.0)]
        self.assertEqual(SignalOutcomeEvaluator._classify_entry_type(prop, close_bars), "LIMIT")

    def test_limit_miss_marks_price_not_reached(self):
        t0 = self.base_time
        prop = self._create_proposal(
            side="LONG", entry="100.0", stop="95.0", tp="110.0",
            size_usd="1000.0", entry_type="LIMIT", expires_hours=2,
        )
        self._seed_candles([
            (t0, 103.0, 105.0, 102.0, 104.0),
            (t0 + timedelta(hours=1), 104.0, 106.0, 103.0, 105.0),
        ])
        res = SignalOutcomeEvaluator.evaluate_proposal(prop, now=t0 + timedelta(hours=10))
        res.refresh_from_db()

        self.assertEqual(res.outcome_status, "NOT_FILLED")
        self.assertEqual(res.outcome_failure_reason, "PRICE_NOT_REACHED")

    def test_invalid_risk_and_execution_error_get_own_reasons(self):
        t0 = self.base_time
        prop_risk = self._create_proposal(size_usd="0.0")
        res_risk = SignalOutcomeEvaluator.evaluate_proposal(prop_risk, now=t0 + timedelta(hours=10))
        self.assertEqual(res_risk.outcome_failure_reason, "INVALID_RISK")

        prop_err = self._create_proposal(
            execution_error="Цена уже прошла 75%+ пути к цели — вход с опозданием невыгоден",
        )
        res_err = SignalOutcomeEvaluator.evaluate_proposal(prop_err, now=t0 + timedelta(hours=10))
        self.assertEqual(res_err.outcome_failure_reason, "EXEC_ERROR")

    def test_not_filled_label_depends_on_failure_reason(self):
        from apps.execution.views import _format_outcome_fields

        prop = self._create_proposal()
        prop.outcome_status = "NOT_FILLED"
        expected_parts = {
            "GAP": "разрыв",
            "PRICE_NOT_REACHED": "дошла до уровня",
            "INVALID_RISK": "параметры риска",
            "EXEC_ERROR": "исполнения",
            "": "сигнал не сработал",
        }
        for reason, part in expected_parts.items():
            with self.subTest(reason=reason):
                prop.outcome_failure_reason = reason
                label = _format_outcome_fields(prop)["outcome_label"].lower()
                self.assertIn(part, label)


class ProposalEntryStampingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="stamping_tester", password="secret")
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Stamping",
            exchange_id="bybit",
            balance_usdt=Decimal("5000.00"),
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

    def _make_signal(self, **extra) -> dict:
        signal = {
            "pair": self.pair.symbol,
            "action": "LONG",
            "strategy": "triple_supertrend",
            "timeframe": "1h",
            "entry_price": Decimal("100.0"),
            "stop_loss": Decimal("95.0"),
            "take_profit": Decimal("110.0"),
            "reason": "Тестовый сигнал",
        }
        signal.update(extra)
        return signal

    @patch('apps.market_data.tasks.ResearchGate.evaluate')
    def test_create_proposal_is_blocked_by_research_gate(self, mock_gate):
        from apps.market_data.tasks import _create_manual_signal_proposal

        mock_gate.return_value = SimpleNamespace(
            allowed=False, reason="Нет ни одного бэктеста для этой пары.",
        )
        result = _create_manual_signal_proposal(
            self.account, self.pair, self._make_signal(),
        )
        self.assertEqual(result, (None, Decimal('0'), Decimal('0')))
        self.assertEqual(TradeProposal.objects.count(), 0)

    @patch('apps.market_data.tasks.ResearchGate.evaluate')
    def test_new_proposal_stamps_market_entry_type(self, mock_gate):
        from apps.market_data.tasks import _create_manual_signal_proposal

        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        prop, _, _ = _create_manual_signal_proposal(self.account, self.pair, self._make_signal())
        self.assertEqual(prop.outcome_entry_type, "MARKET")
        self.assertEqual(prop.outcome_failure_reason, "")

    @patch('apps.market_data.tasks.ResearchGate.evaluate')
    def test_new_proposal_preserves_explicit_limit_entry_type(self, mock_gate):
        from apps.market_data.tasks import _create_manual_signal_proposal

        mock_gate.return_value = SimpleNamespace(allowed=True, reason='одобрено')
        prop, _, _ = _create_manual_signal_proposal(
            self.account, self.pair, self._make_signal(entry_type="LIMIT"),
        )
        self.assertEqual(prop.outcome_entry_type, "LIMIT")

    def test_model_defaults_leave_both_fields_blank(self):
        prop = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            side="LONG",
            size_usd=Decimal("1000.0"),
            entry_price=Decimal("100.0"),
            stop_loss_price=Decimal("95.0"),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.assertEqual(prop.outcome_entry_type, "")
        self.assertEqual(prop.outcome_failure_reason, "")


class ReevaluateOutcomesCommandTests(TestCase):
    """Проверки команды полного пересчёта: идемпотентность, бэкап, фильтры."""

    def setUp(self):
        self.user = User.objects.create_user(username="reeval_tester", password="secret")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="Reeval A", exchange_id="bybit",
            balance_usdt=Decimal("5000.00"), is_testnet=False, is_active=True,
        )
        self.other_account = ExchangeAccount.objects.create(
            user=self.user, name="Reeval B", exchange_id="bybit",
            balance_usdt=Decimal("5000.00"), is_testnet=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT", base_asset="BTC",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )
        self.other_pair = TradingPair.objects.create(
            exchange=self.other_account, symbol="ETH/USDT:USDT", base_asset="ETH",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )
        self.t0 = datetime(2026, 11, 1, 0, 0, tzinfo=dt_timezone.utc)

    def _backup_dir(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def _proposal(self, *, account=None, pair=None, outcome_mode='SIMULATED', entry_type='', **kwargs):
        created = kwargs.pop('created_at', self.t0)
        defaults = {
            'account': account or self.account,
            'pair': pair or self.pair,
            'mode': 'MANUAL',
            'side': 'LONG',
            'size_usd': Decimal('1000.0'),
            'entry_price': Decimal('100.0'),
            'stop_loss_price': Decimal('95.0'),
            'take_profit_price': Decimal('110.0'),
            'status': 'EXPIRED',
            'signal': {'strategy': 'triple_supertrend', 'timeframe': '1h'},
            'expires_at': created + timedelta(hours=4),
            'decided_at': created + timedelta(hours=4),
            'outcome_mode': outcome_mode,
            'outcome_entry_type': entry_type,
        }
        defaults.update(kwargs)
        prop = TradeProposal.objects.create(**defaults)
        TradeProposal.objects.filter(pk=prop.pk).update(created_at=created)
        prop.refresh_from_db()
        return prop

    def _seed(self, bars, pair=None, timeframe='1h'):
        Candle.objects.bulk_create([
            Candle(
                pair=pair or self.pair,
                timeframe=timeframe,
                timestamp=ts,
                open=Decimal(str(o)), high=Decimal(str(h)),
                low=Decimal(str(l)), close=Decimal(str(c)),
                volume=Decimal('1000.0'),
            )
            for ts, o, h, l, c in bars
        ])

    def _tp_bars(self):
        """Рыночный вход по открытию первой свечи, затем TP на второй."""
        return [
            (self.t0, 100.2, 101.0, 100.1, 100.5),
            (self.t0 + timedelta(hours=1), 100.5, 111.0, 100.0, 109.0),
        ]

    def test_reevaluate_is_idempotent_with_frozen_now(self):
        folder = self._backup_dir()
        sim = self._proposal(entry_type='MARKET')
        self._seed(self._tp_bars())

        # ACTUAL/CONFIRMED lives on another account and must not be touched at all.
        pos = Position.objects.create(
            account=self.other_account, pair=self.other_pair, mode='MANUAL', side='LONG',
            status='CLOSED', entry_price=Decimal('100.00'), current_price=Decimal('110.00'),
            exit_price=Decimal('110.00'), realized_pnl=Decimal('98.5000'),
            size=Decimal('10.0'), leverage=1,
            stop_loss_price=Decimal('95.00'), initial_stop_price=Decimal('95.00'),
            take_profit_price=Decimal('110.00'), closed_at=self.t0 + timedelta(hours=2),
        )
        actual = self._proposal(
            account=self.other_account, pair=self.other_pair, status='CONFIRMED',
            outcome_mode='ACTUAL', outcome_status='TP_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('98.5000'), position=pos,
        )

        call_command('reevaluate_outcomes', '--all', '--backup', str(folder))
        before = list(
            TradeProposal.objects.order_by('pk')
            .values_list('outcome_status', 'outcome_pnl_usd')
        )
        files = sorted(folder.glob('*.json'))
        self.assertEqual(len(files), 1, f"Ожидался один бэкап, найдены: {files}")
        data = json.loads(files[0].read_text(encoding='utf-8'))
        manifest_now = data['manifest']['now']
        self.assertEqual(
            datetime.fromisoformat(manifest_now),
            TradeProposal.objects.get(pk=sim.pk).outcome_evaluated_at,
        )
        self.assertEqual([row['id'] for row in data['proposals']], [sim.pk])

        call_command('reevaluate_outcomes', '--all', '--backup', str(folder))
        after = list(
            TradeProposal.objects.order_by('pk')
            .values_list('outcome_status', 'outcome_pnl_usd')
        )

        self.assertEqual(before, after)

        sim.refresh_from_db()
        self.assertEqual(sim.outcome_status, 'TP_HIT')
        self.assertEqual(sim.outcome_mode, 'SIMULATED')
        self.assertTrue(sim.outcome_is_final)
        # У каждого прогона своя заморозка now, зафиксированная в его манифесте.
        second_files = sorted(folder.glob('*.json'))
        self.assertEqual(len(second_files), 2)
        second_data = json.loads(second_files[-1].read_text(encoding='utf-8'))
        self.assertEqual(sim.outcome_evaluated_at.isoformat(), second_data['manifest']['now'])

        actual.refresh_from_db()
        self.assertEqual(actual.outcome_mode, 'ACTUAL')
        self.assertEqual(actual.outcome_pnl_usd, Decimal('98.5000'))

    def test_reevaluate_account_filter_and_dry_run(self):
        folder = self._backup_dir()
        sim_a = self._proposal()
        sim_b = self._proposal(account=self.other_account, pair=self.other_pair)
        self._seed(self._tp_bars())
        self._seed(self._tp_bars(), pair=self.other_pair)

        out = StringIO()
        call_command(
            'reevaluate_outcomes', '--account', str(self.account.pk),
            '--dry-run', '--backup', str(folder), stdout=out,
        )
        sim_a.refresh_from_db()
        sim_b.refresh_from_db()
        self.assertEqual(sim_a.outcome_status, '')
        self.assertEqual(sim_b.outcome_status, '')
        self.assertEqual(list(folder.glob('*.json')), [])
        self.assertIn('DRY-RUN', out.getvalue())

        call_command(
            'reevaluate_outcomes', '--account', str(self.account.pk),
            '--backup', str(folder), stdout=out,
        )

        sim_a.refresh_from_db()
        sim_b.refresh_from_db()
        self.assertEqual(sim_a.outcome_status, 'TP_HIT')
        self.assertEqual(sim_b.outcome_status, '')
        files = sorted(folder.glob('*.json'))
        self.assertEqual(len(files), 1)
        data = json.loads(files[0].read_text(encoding='utf-8'))
        self.assertEqual(data['manifest']['filters']['account'], self.account.pk)
        self.assertEqual([row['id'] for row in data['proposals']], [sim_a.pk])

    def test_reevaluate_defaults_to_all_accounts_and_rejects_unknown_account(self):
        folder = self._backup_dir()
        sim_a = self._proposal()
        sim_b = self._proposal(account=self.other_account, pair=self.other_pair)
        self._seed(self._tp_bars())
        self._seed(self._tp_bars(), pair=self.other_pair)

        call_command('reevaluate_outcomes', '--backup', str(folder))

        sim_a.refresh_from_db()
        sim_b.refresh_from_db()
        self.assertEqual(sim_a.outcome_status, 'TP_HIT')
        self.assertEqual(sim_b.outcome_status, 'TP_HIT')
        data = json.loads(sorted(folder.glob('*.json'))[0].read_text(encoding='utf-8'))
        self.assertIsNone(data['manifest']['filters']['account'])
        self.assertEqual(
            {row['id'] for row in data['proposals']}, {sim_a.pk, sim_b.pk},
        )
        # Один замороженный now используется для всех аккаунтов.
        manifest_now = data['manifest']['now']
        self.assertEqual(sim_a.outcome_evaluated_at.isoformat(), manifest_now)
        self.assertEqual(sim_b.outcome_evaluated_at.isoformat(), manifest_now)

        with self.assertRaises(CommandError):
            call_command(
                'reevaluate_outcomes', '--account', '999999', '--backup', str(folder),
            )

    def test_reevaluate_covers_more_than_one_batch_of_proposals(self):
        folder = self._backup_dir()
        count = 105
        proposals = [
            self._proposal(
                size_usd='0.0',  # неверный риск -> NOT_FILLED без свечей
                created_at=self.t0 + timedelta(minutes=i),
            )
            for i in range(count)
        ]
        ids = [prop.pk for prop in proposals]
        oldest_ids = ids[:5]
        newest_ids = ids[-5:]

        call_command('reevaluate_outcomes', '--all', '--backup', str(folder))

        rows = list(
            TradeProposal.objects.filter(pk__in=ids)
            .values_list('pk', 'outcome_status', 'outcome_is_final')
        )
        self.assertEqual(len(rows), count)
        self.assertTrue(all(status == 'NOT_FILLED' for _, status, _ in rows))
        self.assertTrue(all(is_final for _, _, is_final in rows))

        data = json.loads(sorted(folder.glob('*.json'))[0].read_text(encoding='utf-8'))
        self.assertEqual(data['manifest']['count'], count)
        backup_ids = {row['id'] for row in data['proposals']}
        self.assertEqual(backup_ids, set(ids))
        self.assertTrue(set(oldest_ids) <= backup_ids)
        self.assertTrue(set(newest_ids) <= backup_ids)

    def test_reevaluate_preserves_actual_and_confirmed_in_mixed_account(self):
        folder = self._backup_dir()
        sim = self._proposal(entry_type='MARKET')
        self._seed(self._tp_bars())
        old_evaluated = self.t0 + timedelta(hours=1)

        # ACTUAL с не-CONFIRMED статусом: без восстановления evaluator переключил
        # бы его в SIMULATED через _evaluate_simulated.
        actual = self._proposal(
            outcome_mode='ACTUAL', outcome_status='TP_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('98.5000'), outcome_evaluated_at=old_evaluated,
            outcome_entry_type='LIMIT',
        )

        # CONFIRMED с ACTUAL-исходом без позиции: evaluator привязал бы позицию
        # и перезаписал поля; исходный position_id === None.
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', side='LONG',
            status='CLOSED', entry_price=Decimal('100.00'), current_price=Decimal('110.00'),
            exit_price=Decimal('110.00'), realized_pnl=Decimal('98.5000'),
            size=Decimal('10.0'), leverage=1,
            stop_loss_price=Decimal('95.00'), initial_stop_price=Decimal('95.00'),
            take_profit_price=Decimal('110.00'),
        )
        Position.objects.filter(pk=pos.pk).update(opened_at=self.t0 + timedelta(hours=2))
        confirmed = self._proposal(
            status='CONFIRMED', decided_at=self.t0 + timedelta(hours=2),
            outcome_mode='ACTUAL', outcome_status='TP_HIT', outcome_is_final=True,
            outcome_pnl_usd=Decimal('98.5000'), outcome_evaluated_at=old_evaluated,
        )

        fields = (
            'outcome_mode', 'outcome_status', 'outcome_pnl_usd',
            'outcome_evaluated_at', 'outcome_entry_type',
            'outcome_failure_reason', 'position_id',
        )
        preserved_ids = [actual.pk, confirmed.pk]

        def snapshot():
            return list(
                TradeProposal.objects.filter(pk__in=preserved_ids)
                .order_by('pk').values_list(*fields)
            )

        before = snapshot()
        call_command('reevaluate_outcomes', '--all', '--backup', str(folder))
        self.assertEqual(snapshot(), before)

        sim.refresh_from_db()
        self.assertEqual(sim.outcome_status, 'TP_HIT')
        data = json.loads(sorted(folder.glob('*.json'))[0].read_text(encoding='utf-8'))
        self.assertEqual([row['id'] for row in data['proposals']], [sim.pk])
