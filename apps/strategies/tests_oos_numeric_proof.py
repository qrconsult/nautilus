"""Numeric/DB proof tests for OOS remediation evidence package.

Covers D1 boundary parity/tolerance on synthetic equity curves across scales,
canonical hashing determinism, sealed writer canonical consistency against the
obs-v2 SQLite trigger, and presence of migration 0033 triggers.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import DatabaseError, connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.test import SimpleTestCase, TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import (
    BacktestResult, Strategy, StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_contract import (
    CURVE_NORMALIZED_INDEX, MULTIPLICITY_APPROVED_776, NUMERIC_D1,
    OBS_SCHEMA_VERSION, PROTOCOL_APPROVED_FOR_B2, PROTOCOL_P2, ZERO,
    ContractError, build_canonical_oos, canonical_decimal_str,
    canonical_hash_v2, canonical_json_v2, compute_evidence_hash,
    quantize_decimal, validate_equity_return_v2,
)
from apps.strategies.oos_provenance import (
    seal_backtest_result, verify_sealed_result, write_canonical_observations,
)
from apps.strategies.oos_test_helpers import ensure_test_approvals


class D1BoundaryParityToleranceProofTests(SimpleTestCase):
    SCALES = (
        Decimal("1"),
        Decimal("1000"),
        Decimal("1000000"),
        Decimal("1000000000"),
    )
    BAR_RETURNS = (
        Decimal("0.01000000"),
        Decimal("-0.00500000"),
        Decimal("0.00250000"),
    )

    def test_canonical_returns_equity_identity_across_scales(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for scale in self.SCALES:
            with self.subTest(scale=str(scale)):
                eq = quantize_decimal(scale)
                points = []
                for i, bar_return in enumerate(self.BAR_RETURNS):
                    eq = quantize_decimal(eq * (Decimal(1) + bar_return))
                    points.append((t0 + timedelta(hours=i), eq))
                fold = {
                    "test_start": t0,
                    "test_end": t0 + timedelta(hours=len(self.BAR_RETURNS)),
                    "points": points,
                }
                res = build_canonical_oos([fold], initial_equity=scale)
                self.assertEqual(res.coverage_status, "COMPLETE")
                self.assertTrue(res.gate_eligible)
                self.assertEqual(res.errors, [])
                self.assertEqual(len(res.canonical_returns),
                                 len(self.BAR_RETURNS))
                self.assertEqual(len(res.canonical_curve),
                                 len(self.BAR_RETURNS) + 1)
                self.assertEqual(res.canonical_curve[0][1],
                                 quantize_decimal(scale))

                prev_equity = quantize_decimal(scale)
                for i, bar_return in enumerate(self.BAR_RETURNS):
                    close_ts, canonical_return = res.canonical_returns[i]
                    self.assertEqual(close_ts, t0 + timedelta(hours=i + 1))
                    self.assertEqual(canonical_return, bar_return)

                    checked = validate_equity_return_v2(
                        prev_equity, points[i][1], canonical_return)
                    self.assertTrue(checked.ok, checked)
                    self.assertEqual(checked.net_return, canonical_return)
                    self.assertEqual(checked.equity_before, prev_equity)
                    self.assertEqual(checked.equity_after, points[i][1])

                    expected_after = quantize_decimal(
                        res.canonical_curve[i][1]
                        * (Decimal(1) + canonical_return))
                    self.assertEqual(res.canonical_curve[i + 1][1],
                                     expected_after)
                    self.assertEqual(res.canonical_curve[i + 1][1],
                                     quantize_decimal(points[i][1]))
                    prev_equity = res.canonical_curve[i + 1][1]

    def test_exact_equality_default_rejects_one_quantum_return_mismatch(self):
        for scale in self.SCALES:
            with self.subTest(scale=str(scale)):
                equity_before = quantize_decimal(scale)
                equity_after = quantize_decimal(scale * Decimal("1.01"))
                derived = validate_equity_return_v2(
                    equity_before, equity_after)
                self.assertTrue(derived.ok, derived)
                self.assertEqual(derived.net_return, Decimal("0.01000000"))

                exact = validate_equity_return_v2(
                    equity_before, equity_after, derived.net_return)
                self.assertTrue(exact.ok, exact)

                # A fixed 1e-8 return tolerance must NOT be accepted by default.
                one_quantum_off = derived.net_return + Decimal("0.00000001")
                mismatch = validate_equity_return_v2(
                    equity_before, equity_after, one_quantum_off)
                self.assertFalse(mismatch.ok)
                self.assertEqual(mismatch.code, "EQUITY_RETURN_MISMATCH")

                mismatch_explicit_false = validate_equity_return_v2(
                    equity_before, equity_after, one_quantum_off,
                    allow_tolerance=False)
                self.assertFalse(mismatch_explicit_false.ok)
                self.assertEqual(mismatch_explicit_false.code,
                                 "EQUITY_RETURN_MISMATCH")

    def test_scale_aware_tol_eq_only_with_allow_tolerance(self):
        # Each case has raised return_raw rounding at a half-quantum tie, with
        # supplied net_return differing by one 1e-8 quantum. Default exact
        # validation rejects; explicit allow_tolerance checks TOL_EQ in equity
        # space: 1e-8 + |equity_before_q| * 5e-9.
        accepted_with_tolerance = [
            (Decimal("1"), Decimal("1.00000001"),
             Decimal("0.00000000"), Decimal("0.00000001")),
            (Decimal("1000"), Decimal("1000.00000500"),
             Decimal("0.00000001"), Decimal("0.00000000")),
            (Decimal("1000000"), Decimal("1000000.00500000"),
             Decimal("0.00000001"), Decimal("0.00000000")),
            (Decimal("1000000000"), Decimal("1000000005.00000000"),
             Decimal("0.00000001"), Decimal("0.00000000")),
        ]
        for eb, ea, supplied_return, canonical_return in accepted_with_tolerance:
            with self.subTest(scale=str(eb), case="within_tol_eq"):
                default = validate_equity_return_v2(eb, ea, supplied_return)
                self.assertFalse(default.ok)
                self.assertEqual(default.code, "EQUITY_RETURN_MISMATCH")

                tolerated = validate_equity_return_v2(
                    eb, ea, supplied_return, allow_tolerance=True)
                self.assertTrue(tolerated.ok, tolerated)
                self.assertEqual(tolerated.net_return, canonical_return)
                self.assertEqual(tolerated.equity_before, eb)
                self.assertEqual(tolerated.equity_after, ea)

        # Just beyond scale-aware TOL_EQ: one extra equity quantum in the same
        # direction must still be rejected even with allow_tolerance=True.
        rejected_beyond_tolerance = [
            (Decimal("1"), Decimal("1.00000002"), Decimal("0.00000000")),
            (Decimal("1000"), Decimal("1000.00000502"),
             Decimal("0.00000000")),
            (Decimal("1000000"), Decimal("1000000.00500002"),
             Decimal("0.00000000")),
            (Decimal("1000000000"), Decimal("1000000005.00000002"),
             Decimal("0.00000000")),
        ]
        for eb, ea, supplied_return in rejected_beyond_tolerance:
            with self.subTest(scale=str(eb), case="beyond_tol_eq"):
                default = validate_equity_return_v2(eb, ea, supplied_return)
                self.assertFalse(default.ok)
                self.assertEqual(default.code, "EQUITY_RETURN_MISMATCH")
                tolerated = validate_equity_return_v2(
                    eb, ea, supplied_return, allow_tolerance=True)
                self.assertFalse(tolerated.ok)
                self.assertEqual(tolerated.code, "EQUITY_RETURN_MISMATCH")

    def test_structured_errors_huge_nan_inf_negative_zero_rounding(self):
        # Huge finite Decimal must produce structured errors, never exceptions.
        huge = validate_equity_return_v2(
            Decimal("1e1000000"), Decimal("2e1000000"))
        self.assertFalse(huge.ok)
        self.assertIn(huge.code, (
            "DECIMAL_OUT_OF_RANGE", "DECIMAL_INVALID_OR_QUANTIZE_ERROR"))
        huge_before = validate_equity_return_v2(
            Decimal("1e1000000"), Decimal("100"))
        self.assertFalse(huge_before.ok)
        self.assertIn(huge_before.code, (
            "DECIMAL_OUT_OF_RANGE", "DECIMAL_INVALID_OR_QUANTIZE_ERROR"))
        huge_return = validate_equity_return_v2(
            Decimal("100"), Decimal("101"), Decimal("1e1000000"))
        self.assertFalse(huge_return.ok)
        self.assertEqual(huge_return.code, "RETURN_OUT_OF_RANGE")

        # NaN/Inf, both as raw floats and as Decimal specials.
        non_finite = (
            float("nan"), float("inf"), float("-inf"),
            Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"),
        )
        for bad in non_finite:
            with self.subTest(bad=repr(bad)):
                before_bad = validate_equity_return_v2(bad, 100)
                self.assertFalse(before_bad.ok)
                self.assertEqual(before_bad.code, "INVALID_EQUITY")
                after_bad = validate_equity_return_v2(100, bad)
                self.assertFalse(after_bad.ok)
                self.assertEqual(after_bad.code, "INVALID_EQUITY")
                return_bad = validate_equity_return_v2(100, 101, bad)
                self.assertFalse(return_bad.ok)
                self.assertEqual(return_bad.code, "INVALID_RETURN")

        # Negative zero / tiny negative equity fail closed; canonical output is
        # normalized to positive zero.
        for negative_zero in (Decimal("-0"), Decimal("-0.00000000")):
            res = validate_equity_return_v2(negative_zero, Decimal("100"))
            self.assertFalse(res.ok)
            self.assertEqual(res.code, "NON_POSITIVE_EQUITY")
            res = validate_equity_return_v2(Decimal("100"), negative_zero)
            self.assertFalse(res.ok)
            self.assertEqual(res.code, "NON_POSITIVE_EQUITY")
        self.assertEqual(canonical_decimal_str(Decimal("-0")), "0.00000000")
        self.assertEqual(canonical_decimal_str(Decimal("-0.000000004")),
                         "0.00000000")
        negative_tiny = quantize_decimal(Decimal("-0.000000004"))
        self.assertEqual(negative_tiny, ZERO)
        self.assertEqual(negative_tiny.as_tuple().sign, 0)
        zero_return = validate_equity_return_v2(
            Decimal("100"), Decimal("100.00000000"), Decimal("-0"))
        self.assertTrue(zero_return.ok, zero_return)
        self.assertEqual(zero_return.net_return, ZERO)
        self.assertEqual(canonical_decimal_str(zero_return.net_return),
                         "0.00000000")

        # ROUND_HALF_EVEN rounding boundary for equity and returns.
        self.assertEqual(quantize_decimal(Decimal("100.000000005")),
                         Decimal("100.00000000"))
        self.assertEqual(quantize_decimal(Decimal("100.000000015")),
                         Decimal("100.00000002"))
        tie_even_down = validate_equity_return_v2(
            Decimal("100"), Decimal("100.000000005"))
        self.assertTrue(tie_even_down.ok, tie_even_down)
        self.assertEqual(tie_even_down.equity_after,
                         Decimal("100.00000000"))
        self.assertEqual(tie_even_down.net_return, ZERO)
        tie_even_up = validate_equity_return_v2(
            Decimal("100"), Decimal("100.000000015"))
        self.assertTrue(tie_even_up.ok, tie_even_up)
        self.assertEqual(tie_even_up.equity_after,
                         Decimal("100.00000002"))
        self.assertEqual(tie_even_up.net_return, Decimal("0.00000000"))

        return_tie_down = validate_equity_return_v2(
            Decimal("1000"), Decimal("1000.000005"))
        self.assertTrue(return_tie_down.ok, return_tie_down)
        self.assertEqual(return_tie_down.net_return, Decimal("0.00000000"))
        return_tie_up = validate_equity_return_v2(
            Decimal("1000"), Decimal("1000.000015"))
        self.assertTrue(return_tie_up.ok, return_tie_up)
        self.assertEqual(return_tie_up.net_return, Decimal("0.00000002"))

        # Return range boundary is closed on the upper side (r >= 10).
        out_of_range = validate_equity_return_v2(
            Decimal("100"), Decimal("1100"))
        self.assertFalse(out_of_range.ok)
        self.assertEqual(out_of_range.code, "RETURN_OUT_OF_RANGE")

    def test_canonical_json_and_evidence_hash_determinism(self):
        dt_utc = datetime(2026, 1, 2, 0, 4, 5, 123456, tzinfo=timezone.utc)
        dt_plus3 = datetime(
            2026, 1, 2, 3, 4, 5, 123456,
            tzinfo=timezone(timedelta(hours=3)))
        payload_a = {
            "b": Decimal("1.230000000"),
            "a": "e\u0301",
            "dt": dt_plus3,
            "z": [Decimal("0.00000001"), 2, None, True],
        }
        payload_b = {
            "z": [Decimal("0.00000001"), 2, None, True],
            "dt": dt_utc,
            "a": "\u00e9",
            "b": Decimal("1.23"),
        }
        json_a = canonical_json_v2(payload_a)
        json_b = canonical_json_v2(payload_b)
        self.assertEqual(json_a, json_b)
        self.assertEqual(canonical_json_v2(payload_a), json_a)
        self.assertNotIn(" ", json_a)
        self.assertIn('"a":"\u00e9"', json_a)
        self.assertIn('"dt":"2026-01-02T00:04:05.123456Z"', json_a)
        self.assertIn('"b":"1.23000000"', json_a)

        hash_a = canonical_hash_v2("test.domain.v2", payload_a)
        hash_b = canonical_hash_v2("test.domain.v2", payload_b)
        self.assertEqual(hash_a, hash_b)
        self.assertEqual(len(hash_a), 64)
        self.assertEqual(hash_a, canonical_hash_v2("test.domain.v2", payload_a))

        ev_a = compute_evidence_hash(payload_a)
        ev_b = compute_evidence_hash(payload_b)
        self.assertEqual(ev_a, ev_b)
        self.assertEqual(ev_a, canonical_hash_v2("wf.evidence.v2", payload_a))
        self.assertEqual(len(ev_a), 64)

        with self.assertRaises(ContractError) as cm:
            canonical_json_v2({"x": 1.5})
        self.assertEqual(cm.exception.code, "FLOAT_FORBIDDEN")
        with self.assertRaises(ContractError) as cm:
            canonical_json_v2({"x": Decimal("NaN")})
        self.assertEqual(cm.exception.code, "INVALID_DECIMAL")

        # build_canonical_oos hash determinism and key-order independence.
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        points = [
            (t0, Decimal("100.00000000")),
            (t0 + timedelta(hours=1), Decimal("101.00000000")),
        ]
        fold_a = {
            "test_start": t0, "test_end": t0 + timedelta(hours=2),
            "points": points,
        }
        fold_b = {
            "points": [list(p) for p in points],
            "test_end": t0 + timedelta(hours=2),
            "test_start": t0,
        }
        res_a = build_canonical_oos([fold_a], initial_equity=100)
        res_b = build_canonical_oos([fold_b], initial_equity=Decimal("100.0"))
        self.assertTrue(res_a.gate_eligible)
        self.assertEqual(res_a.canonical_oos_hash, res_b.canonical_oos_hash)
        self.assertEqual(len(res_a.canonical_oos_hash), 64)
        res_other_scale = build_canonical_oos([fold_a], initial_equity=1000)
        self.assertNotEqual(res_a.canonical_oos_hash,
                            res_other_scale.canonical_oos_hash)


class SealedWriterAndMigration0033Tests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("numeric_proof_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="NUMPROOF", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="NUMPROOF/USDT:USDT", exchange=self.account,
            base_asset="NUMPROOF")
        self.settings = SystemGlobalSettings.get_settings()
        self.now = (
            dj_timezone.now().replace(minute=0, second=0, microsecond=0)
            + timedelta(hours=1)
        )
        self.cutoff = self.now.replace(minute=0, second=0, microsecond=0)
        self.start = self.cutoff - timedelta(hours=30)

    def _make_result(self, key="numeric_proof_strategy"):
        strategy = Strategy.objects.create(key=key, name=key)
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1,
            config_snapshot={"timeframe": "1h", "study_pair": self.pair.symbol},
            status="PASSED",
        )
        points = []
        eq = Decimal("100")
        for i in range(30):
            ts = self.start + timedelta(hours=i)
            eq = quantize_decimal(
                eq + (Decimal("1.25") if i % 2 == 0 else Decimal("-0.50")))
            points.append([ts.isoformat(), float(eq)])
        fold = {
            "train_start": (self.start - timedelta(days=90)).isoformat(),
            "train_end": self.start.isoformat(),
            "test_start": self.start.isoformat(),
            "test_end": self.cutoff.isoformat(),
            "oos_curve": points,
            "params": {"strategy": key, "atr_stop_mult": 1.5},
            "trials": 16,
            "oos_trade_list": [],
        }
        ev = {
            "config_hash": version.config_hash,
            "dsr": "0.9682",
            "trials": 776,
            "min_dsr": "0.9500",
            "gate_passed": True,
            "gate_reason": "Research gate passed",
        }
        result = BacktestResult.objects.create(
            pair=self.pair, strategy=key, version=version,
            timeframe="1h", engine_version="wf-v1",
            status="PASSED", is_oos_positive=True, oos_trades=50,
            oos_net_return_pct=Decimal("3"),
            oos_max_drawdown_pct=Decimal("5"),
            oos_sharpe=Decimal("1.2"),
            deflated_sharpe=Decimal("0.9682"),
            deflated_sharpe_multiplicity=Decimal("0.9682"),
            deflated_sharpe_trials=776,
            validation_status="PASSED", validation_evidence=ev,
            fold_results=[fold], metrics={"initial_equity": 100.0},
            data_start=self.start,
            data_end=self.cutoff,
        )
        return version, result

    def _seal(self, result):
        mc = {
            "protocol_eligibility_status": PROTOCOL_APPROVED_FOR_B2,
            "multiplicity_approval_status": MULTIPLICITY_APPROVED_776,
            "numeric_contract_approval_status": "APPROVED",
        }
        mc = ensure_test_approvals(PROTOCOL_P2, mc, NUMERIC_D1)
        return seal_backtest_result(
            result,
            data_manifest={"candles_hash": "a" * 64, "bars": 30},
            protocol_version=PROTOCOL_P2,
            curve_semantics=CURVE_NORMALIZED_INDEX,
            numeric_contract=NUMERIC_D1,
            multiplicity_contract=mc,
            gate_settings=self.settings,
        )

    def _raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def test_migration_0033_recorded_and_sqlite_triggers_present(self):
        self.assertTrue(MigrationRecorder.Migration.objects.filter(
            app="strategies", name="0033_obs_v2_consistency_triggers",
        ).exists())
        if connection.vendor != "sqlite":
            self.skipTest("SQLite trigger catalog check only applies to SQLite")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = %s",
                ["strategies_strategyreturnobservation"],
            )
            triggers = {row[0]: row[1] for row in cursor.fetchall()}
        self.assertIn("oos_obs_v2_insert_validate", triggers)
        v2_sql = triggers["oos_obs_v2_insert_validate"]
        self.assertIn("obs-v2", v2_sql)
        self.assertIn("canonical_oos_hash", v2_sql)
        self.assertIn("source_evidence_hash", v2_sql)
        self.assertIn("fold_curve_hash", v2_sql)
        self.assertIn("RAISE(ABORT", v2_sql)
        # Append-only triggers from 0031 are also expected in the same DB.
        for name in ("oos_obs_no_update", "oos_obs_no_delete",
                     "oos_obs_no_duplicate_insert", "oos_obs_insert_validate"):
            self.assertIn(name, triggers)

    def test_obs_v2_trigger_rejects_inconsistent_and_allows_consistent(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite obs-v2 trigger proof only applies to SQLite")
        version, result = self._make_result("numeric_proof_trigger")
        result = self._seal(result)
        ts = self.cutoff.strftime("%Y-%m-%d %H:%M:%S")
        base = {
            "strategy_version_id": version.pk.hex,
            "backtest_result_id": result.pk,
            "pair_id": self.pair.pk,
            "timestamp": ts,
            "period": "1h",
            "source_hash": "a" * 64,
            "observation_schema_version": OBS_SCHEMA_VERSION,
            "canonical_oos_hash": result.canonical_oos_hash,
            "fold_curve_hash": "c" * 64,
            "source_evidence_hash": result.evidence_hash,
        }

        # Inconsistent equity/return (0.5 vs implied 50%) must be blocked.
        bad = {
            **base,
            "net_return": Decimal("0.5"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
        }
        cols = ", ".join(bad)
        placeholders = ", ".join(["%s"] * len(bad))
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    f"INSERT INTO strategies_strategyreturnobservation "
                    f"({cols}) VALUES ({placeholders})",
                    list(bad.values()),
                )
        self.assertEqual(
            StrategyReturnObservation.objects.filter(
                strategy_version=version, pair=self.pair).count(), 0)

        # Missing provenance hash length must also be blocked for obs-v2.
        bad_hash = {
            **base,
            "net_return": Decimal("0.01000000"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
            "canonical_oos_hash": "short",
        }
        cols = ", ".join(bad_hash)
        placeholders = ", ".join(["%s"] * len(bad_hash))
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    f"INSERT INTO strategies_strategyreturnobservation "
                    f"({cols}) VALUES ({placeholders})",
                    list(bad_hash.values()),
                )

        # Consistent row (100 * 1.01 = 101) with valid provenance is allowed.
        good = {
            **base,
            "net_return": Decimal("0.01000000"),
            "equity_before": Decimal("100.00000000"),
            "equity_after": Decimal("101.00000000"),
        }
        cols = ", ".join(good)
        placeholders = ", ".join(["%s"] * len(good))
        self._raw(
            f"INSERT INTO strategies_strategyreturnobservation "
            f"({cols}) VALUES ({placeholders})",
            list(good.values()),
        )
        self.assertEqual(
            StrategyReturnObservation.objects.filter(
                strategy_version=version, pair=self.pair,
                observation_schema_version=OBS_SCHEMA_VERSION).count(), 1)

    def test_sealed_writer_rows_are_canonically_consistent_and_allowed(self):
        version, result = self._make_result("numeric_proof_writer")
        sealed = self._seal(result)
        ok, errors = verify_sealed_result(sealed)
        self.assertTrue(ok, errors)
        report = write_canonical_observations(sealed)
        self.assertEqual(report["created"], 30)
        self.assertEqual(report["conflicts"], 0)

        rows = list(StrategyReturnObservation.objects.filter(
            backtest_result=sealed, strategy_version=version,
            observation_schema_version=OBS_SCHEMA_VERSION,
        ).order_by("timestamp"))
        self.assertEqual(len(rows), 30)
        for obs in rows:
            self.assertEqual(len(obs.canonical_oos_hash), 64)
            self.assertEqual(len(obs.fold_curve_hash), 64)
            self.assertEqual(len(obs.source_evidence_hash), 64)
            checked = validate_equity_return_v2(
                obs.equity_before, obs.equity_after, obs.net_return)
            self.assertTrue(checked.ok, checked)
            self.assertEqual(checked.net_return, obs.net_return)
            implied = quantize_decimal(
                obs.equity_before * (Decimal(1) + obs.net_return))
            self.assertEqual(obs.equity_after, implied)
            # Same inequality as migration 0033 SQLite trigger.
            trigger_tolerance = (
                Decimal("0.00000001")
                + abs(obs.equity_before) * Decimal("0.000000005"))
            self.assertLessEqual(
                abs(obs.equity_after - implied), trigger_tolerance)

        # Idempotent re-write must also pass trigger checks without conflicts.
        report2 = write_canonical_observations(sealed)
        self.assertEqual(report2["created"], 0)
        self.assertEqual(report2["existing"], 30)
