"""DB-level append-only/raw SQL guard tests for StrategyReturnObservation."""
from decimal import Decimal
from datetime import datetime, timedelta, timezone

from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from apps.strategies.models import (
    BacktestResult, ImmutableVersionError, Strategy, StrategyReturnObservation,
    StrategyVersion,
)
from apps.exchanges.models import ExchangeAccount, TradingPair
from django.contrib.auth.models import User


class ObservationDbGuardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("dbg_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="DBG", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="DBG/USDT:USDT", exchange=self.account, base_asset="DBG")
        self.strategy = Strategy.objects.create(key="dbg_strategy", name="dbg")
        self.version = StrategyVersion.objects.create(
            strategy=self.strategy, version_number=1, config_snapshot={})
        self.result = BacktestResult.objects.create(
            pair=self.pair, strategy="dbg_strategy", version=self.version,
            timeframe="1h",
        )
        self.ts = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
        self.obs = StrategyReturnObservation.objects.create(
            strategy_version=self.version, backtest_result=self.result,
            pair=self.pair, timestamp=self.ts, period="1h",
            net_return=Decimal("0.01000000"),
            equity_before=Decimal("100.00000000"),
            equity_after=Decimal("101.00000000"),
        )

    def _raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def test_raw_update_delete_blocked(self):
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "UPDATE strategies_strategyreturnobservation "
                    "SET net_return = 0.5 WHERE id = %s", [self.obs.pk])
        self.obs.refresh_from_db()
        self.assertEqual(self.obs.net_return, Decimal("0.01000000"))
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "DELETE FROM strategies_strategyreturnobservation WHERE id = %s",
                    [self.obs.pk])
        self.assertTrue(StrategyReturnObservation.objects.filter(pk=self.obs.pk).exists())

    def test_replace_and_upsert_blocked(self):
        # SQLite: INSERT OR REPLACE with same unique key must abort via guard trigger
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT OR REPLACE INTO strategies_strategyreturnobservation "
                    "(id, strategy_version_id, backtest_result_id, pair_id, timestamp, "
                    "period, net_return, equity_before, equity_after, source_hash, "
                    "observation_schema_version, canonical_oos_hash, fold_curve_hash, "
                    "source_evidence_hash) "
                    "SELECT id, strategy_version_id, backtest_result_id, pair_id, timestamp, "
                    "period, net_return, equity_before, equity_after, source_hash, "
                    "observation_schema_version, canonical_oos_hash, fold_curve_hash, "
                    "source_evidence_hash FROM strategies_strategyreturnobservation "
                    "WHERE id = %s", [self.obs.pk])
        # ON CONFLICT DO UPDATE path must also be blocked (duplicate guard or update trigger)
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT INTO strategies_strategyreturnobservation "
                    "(strategy_version_id, backtest_result_id, pair_id, timestamp, period, "
                    "net_return, equity_before, equity_after, source_hash) "
                    "VALUES (%s, %s, %s, %s, '1h', 0.02, 100, 102, %s) "
                    "ON CONFLICT(strategy_version_id, pair_id, timestamp, period) "
                    "DO UPDATE SET net_return = 0.02",
                    [self.version.pk.hex, self.result.pk, self.pair.pk,
                     "2026-12-27 18:00:00", "a" * 64])
        self.obs.refresh_from_db()
        self.assertEqual(self.obs.net_return, Decimal("0.01000000"))

    def test_bulk_create_blocked_and_valid_orm_create_allowed(self):
        with self.assertRaises(ImmutableVersionError):
            StrategyReturnObservation.objects.bulk_create([
                StrategyReturnObservation(
                    strategy_version=self.version, backtest_result=self.result,
                    pair=self.pair, timestamp=self.ts + timedelta(hours=1),
                    period="1h", net_return=Decimal("0.01"),
                    equity_before=Decimal("100"), equity_after=Decimal("101"),
                ),
            ])
        new = StrategyReturnObservation.objects.create(
            strategy_version=self.version, backtest_result=self.result,
            pair=self.pair, timestamp=self.ts + timedelta(hours=1),
            period="1h", net_return=Decimal("0.01"),
            equity_before=Decimal("100"), equity_after=Decimal("101"),
        )
        self.assertTrue(new.pk)

    def test_invalid_rows_rejected(self):
        base = {
            "strategy_version_id": self.version.pk.hex,
            "backtest_result_id": self.result.pk,
            "pair_id": self.pair.pk,
            "period": "1h",
            "source_hash": "a" * 64,
        }
        cases = [
            {"net_return": 10, "equity_before": 100, "equity_after": 101,
             "timestamp": "2026-12-27 19:00:00"},
            {"net_return": 0.01, "equity_before": 0, "equity_after": 101,
             "timestamp": "2026-12-27 20:00:00"},
            {"net_return": 0.01, "equity_before": 100, "equity_after": 101,
             "period": "4h", "timestamp": "2026-12-27 21:00:00"},
            {"net_return": 0.01, "equity_before": 100, "equity_after": 101,
             "source_hash": "short", "timestamp": "2026-12-27 22:00:00"},
        ]
        for extra in cases:
            values = {**base, **extra}
            cols = ", ".join(values)
            placeholders = ", ".join(["%s"] * len(values))
            with self.assertRaises(DatabaseError):
                with transaction.atomic():
                    self._raw(
                        f"INSERT INTO strategies_strategyreturnobservation "
                        f"({cols}) VALUES ({placeholders})",
                        list(values.values()))

    def test_sealed_backtest_result_is_immutable(self):
        sealed = BacktestResult.objects.create(
            pair=self.pair, strategy="dbg_strategy", version=self.version,
            timeframe="1h", sealed_at=self.ts,
            evidence_schema_version="wf-oos-v2-evidence",
            evidence_hash="e" * 64,
            canonical_oos_hash="c" * 64,
            manifest_hash="d" * 64,
        )
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "UPDATE strategies_backtestresult SET status = 'PASSED' "
                    "WHERE id = %s", [sealed.pk])
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "DELETE FROM strategies_backtestresult WHERE id = %s",
                    [sealed.pk])
        self.assertTrue(BacktestResult.objects.filter(pk=sealed.pk).exists())
        # unsealed legacy rows remain mutable for compatibility
        unsealed = BacktestResult.objects.create(
            pair=self.pair, strategy="dbg_strategy", version=self.version,
            timeframe="1h",
        )
        BacktestResult.objects.filter(pk=unsealed.pk).update(status="PASSED")
        unsealed.refresh_from_db()
        self.assertEqual(unsealed.status, "PASSED")
