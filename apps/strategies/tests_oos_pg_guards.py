"""PostgreSQL-only DB guard tests for OOS observation/provenance migrations.

These tests are intentionally skipped on SQLite (equivalent SQLite guard
proofs live in tests_observation_db_guards.py and
tests_oos_numeric_proof.py). They exercise the PostgreSQL trigger branches of
migrations 0031 and 0033.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth.models import User
from django.db import DatabaseError, connection, transaction
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import (
    BacktestResult, Strategy, StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_contract import OBS_SCHEMA_VERSION

PG_ONLY_REASON = (
    "PostgreSQL-only trigger semantics; SQLite equivalents are covered by "
    "tests_observation_db_guards.py and tests_oos_numeric_proof.py"
)


@skipUnless(connection.vendor == "postgresql", PG_ONLY_REASON)
class PostgresObservationGuardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("pg_guard_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="PGGUARD", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="PGGUARD/USDT:USDT", exchange=self.account,
            base_asset="PGGUARD")
        self.strategy = Strategy.objects.create(
            key="pg_guard_strategy", name="pg_guard_strategy")
        self.version = StrategyVersion.objects.create(
            strategy=self.strategy, version_number=1,
            config_snapshot={"timeframe": "1h"}, status="PASSED")
        self.ts = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
        self.result = BacktestResult.objects.create(
            pair=self.pair, strategy="pg_guard_strategy", version=self.version,
            timeframe="1h", sealed_at=self.ts,
            evidence_schema_version="wf-oos-v2-evidence",
            canonical_oos_hash="a" * 64, evidence_hash="c" * 64,
            manifest_hash="b" * 64)
        self.obs = StrategyReturnObservation.objects.create(
            strategy_version=self.version, backtest_result=self.result,
            pair=self.pair, timestamp=self.ts, period="1h",
            net_return=Decimal("0.01000000"),
            equity_before=Decimal("100.00000000"),
            equity_after=Decimal("101.00000000"),
            observation_schema_version=OBS_SCHEMA_VERSION,
            canonical_oos_hash="a" * 64,
            fold_curve_hash="b" * 64,
            source_evidence_hash="c" * 64,
        )

    def _raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def _obs_v2_columns(self):
        return {
            "strategy_version_id": str(self.version.pk),
            "backtest_result_id": self.result.pk,
            "pair_id": self.pair.pk,
            "period": "1h",
            "source_hash": "d" * 64,
            "observation_schema_version": OBS_SCHEMA_VERSION,
            "canonical_oos_hash": self.result.canonical_oos_hash,
            "fold_curve_hash": "f" * 64,
            "source_evidence_hash": self.result.evidence_hash,
        }

    def _insert_keyed(self, values):
        cols = ", ".join(values)
        placeholders = ", ".join(["%s"] * len(values))
        self._raw(
            f"INSERT INTO strategies_strategyreturnobservation "
            f"({cols}) VALUES ({placeholders})",
            list(values.values()),
        )

    def _insert_raw_expr(self, *, net_return_sql, equity_before_sql,
                         equity_after_sql, timestamp, obs_v2=True):
        provenance = (
            (OBS_SCHEMA_VERSION, self.result.canonical_oos_hash,
             "f" * 64, self.result.evidence_hash)
            if obs_v2 else ("", "", "", "")
        )
        self._raw(
            "INSERT INTO strategies_strategyreturnobservation "
            "(strategy_version_id, backtest_result_id, pair_id, timestamp, "
            "period, net_return, equity_before, equity_after, source_hash, "
            "observation_schema_version, canonical_oos_hash, fold_curve_hash, "
            "source_evidence_hash) "
            "VALUES (%s, %s, %s, %s, '1h', "
            f"{net_return_sql}, {equity_before_sql}, {equity_after_sql}, "
            "%s, %s, %s, %s, %s)",
            [
                str(self.version.pk), self.result.pk, self.pair.pk, timestamp,
                "d" * 64, *provenance,
            ],
        )

    def test_update_delete_truncate_blocked(self):
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "UPDATE strategies_strategyreturnobservation "
                    "SET net_return = %s WHERE id = %s",
                    [Decimal("0.5"), self.obs.pk],
                )
        self.obs.refresh_from_db()
        self.assertEqual(self.obs.net_return, Decimal("0.01000000"))

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "DELETE FROM strategies_strategyreturnobservation "
                    "WHERE id = %s", [self.obs.pk])
        self.assertTrue(StrategyReturnObservation.objects.filter(
            pk=self.obs.pk).exists())

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw("TRUNCATE TABLE strategies_strategyreturnobservation")
        self.assertTrue(StrategyReturnObservation.objects.filter(
            pk=self.obs.pk).exists())

    def test_on_conflict_do_update_and_replace_blocked(self):
        # PostgreSQL has no INSERT OR REPLACE syntax; the equivalent replace
        # paths are ON CONFLICT DO UPDATE / UPDATE / DELETE, all of which must
        # be blocked by the guard triggers.
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT INTO strategies_strategyreturnobservation "
                    "(strategy_version_id, backtest_result_id, pair_id, "
                    "timestamp, period, net_return, equity_before, "
                    "equity_after, source_hash) "
                    "VALUES (%s, %s, %s, %s, '1h', 0.02, 100, 102, %s) "
                    "ON CONFLICT (strategy_version_id, pair_id, timestamp, "
                    "period) DO UPDATE SET net_return = 0.02",
                    [str(self.version.pk), self.result.pk, self.pair.pk,
                     self.ts, "d" * 64],
                )

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT INTO strategies_strategyreturnobservation "
                    "(id, strategy_version_id, backtest_result_id, pair_id, "
                    "timestamp, period, net_return, equity_before, "
                    "equity_after, source_hash) "
                    "VALUES (%s, %s, %s, %s, %s, '1h', 0.02, 100, 102, %s) "
                    "ON CONFLICT (id) DO UPDATE SET net_return = 0.02",
                    [self.obs.pk, str(self.version.pk), self.result.pk,
                     self.pair.pk, self.ts, "d" * 64],
                )

        # SQLite-only INSERT OR REPLACE syntax is a syntax error on PostgreSQL.
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT OR REPLACE INTO strategies_strategyreturnobservation "
                    "(id, strategy_version_id, backtest_result_id, pair_id, "
                    "timestamp, period, net_return, equity_before, "
                    "equity_after, source_hash) "
                    "SELECT id, strategy_version_id, backtest_result_id, "
                    "pair_id, timestamp, period, net_return, equity_before, "
                    "equity_after, source_hash "
                    "FROM strategies_strategyreturnobservation WHERE id = %s",
                    [self.obs.pk],
                )

        self.obs.refresh_from_db()
        self.assertEqual(self.obs.net_return, Decimal("0.01000000"))

    def test_obs_v2_consistency_guard_rejects_inconsistent_allows_consistent(self):
        ts_bad = self.ts + timedelta(hours=1)
        values = {
            **self._obs_v2_columns(),
            "timestamp": ts_bad,
            "net_return": Decimal("0.50000000"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
        }
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._insert_keyed(values)

        values_short_hash = {
            **self._obs_v2_columns(),
            "canonical_oos_hash": "short",
            "timestamp": ts_bad,
            "net_return": Decimal("0.01000000"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
        }
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._insert_keyed(values_short_hash)

        values_ok = {
            **self._obs_v2_columns(),
            "timestamp": ts_bad,
            "net_return": Decimal("0.01000000"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
        }
        self._insert_keyed(values_ok)
        self.assertEqual(StrategyReturnObservation.objects.filter(
            strategy_version=self.version, pair=self.pair,
            observation_schema_version=OBS_SCHEMA_VERSION).count(), 2)

    def test_non_finite_net_return_rejected(self):
        for i, literal in enumerate(
                ("'NaN'::numeric", "'Infinity'::numeric",
                 "'-Infinity'::numeric")):
            with self.subTest(net_return=literal):
                with self.assertRaises(DatabaseError):
                    with transaction.atomic():
                        self._insert_raw_expr(
                            net_return_sql=literal,
                            equity_before_sql="100",
                            equity_after_sql="101",
                            timestamp=self.ts + timedelta(hours=2 + i),
                            obs_v2=False,
                        )

    def test_non_finite_equity_rejected(self):
        # Canonical contract requires finite positive equity; non-finite
        # equity must be rejected by DB guards for obs-v2 rows as well.
        cases = (
            ("eb_nan", "'0.01'::numeric", "'NaN'::numeric", "101"),
            ("eb_pos_inf", "'0.01'::numeric", "'Infinity'::numeric", "101"),
            ("eb_neg_inf", "'0.01'::numeric", "'-Infinity'::numeric", "101"),
            ("ea_nan", "'0.01'::numeric", "100", "'NaN'::numeric"),
            ("ea_pos_inf", "'0.01'::numeric", "100", "'Infinity'::numeric"),
            ("ea_neg_inf", "'0.01'::numeric", "100", "'-Infinity'::numeric"),
        )
        for i, (label, ret_sql, eb_sql, ea_sql) in enumerate(cases):
            with self.subTest(case=label):
                with self.assertRaises(DatabaseError):
                    with transaction.atomic():
                        self._insert_raw_expr(
                            net_return_sql=ret_sql,
                            equity_before_sql=eb_sql,
                            equity_after_sql=ea_sql,
                            timestamp=self.ts + timedelta(hours=3 + i),
                            obs_v2=True,
                        )
