"""Tests for canonical P2 walk-forward v2 engine and sealing flow."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.strategies.backtest import BacktestEngine
from apps.strategies.models import BacktestResult, Strategy, StrategyVersion
from apps.strategies.oos_provenance import build_canonical_from_result


class WalkForwardV2Tests(TestCase):
    def test_v2_builds_complete_canonical_curve(self):
        user = User.objects.create_user("engv2", password="x")
        account = ExchangeAccount.objects.create(
            user=user, name="ENGV2", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        pair = TradingPair.objects.create(
            symbol="ENGV2/USDT", exchange=account, base_asset="ENGV2",
            quote_asset="USDT", is_active=True)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for i in range(220):
            ts = start + timedelta(hours=i)
            # deterministic non-flat prices
            price = Decimal("100") + Decimal(i % 20)
            Candle.objects.create(
                pair=pair, timeframe="1h", timestamp=ts,
                open=price, high=price + 1, low=price - 1, close=price + Decimal("0.5"),
                volume=Decimal("1000"),
            )
        grid = BacktestEngine._default_grid("volatility_squeeze", has_oi=False)[:1]
        result = BacktestEngine.run_walk_forward_v2(
            pair, strategy="volatility_squeeze", timeframe="1h",
            train_days=3, grid=grid, min_test_bars=10,
        )
        self.assertIsInstance(result, BacktestResult)
        self.assertEqual(result.folds, 1)
        self.assertEqual(result.timeframe, "1h")
        self.assertEqual(result.fold_results[0]["test_start"],
                         (start + timedelta(days=3)).isoformat())
        canonical = build_canonical_from_result(result)
        self.assertEqual(canonical.coverage_status, "COMPLETE")
        self.assertTrue(canonical.gate_eligible)
        self.assertTrue(canonical.canonical_oos_hash)
        self.assertGreater(len(canonical.canonical_returns), 0)
        self.assertEqual(result.data_manifest["schema_version"], "df-v2")
        self.assertEqual(result.data_manifest["bars_count"], 220)
