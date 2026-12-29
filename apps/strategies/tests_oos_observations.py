"""Tests for OOS Observation Pipeline (BacktestResult -> StrategyReturnObservation).

Test database only; no production DB, no Portfolio creation, no PAPER run,
no execution/scheduler/LIVE, no schema changes.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.lifecycle import StrategyLifecycleService
from apps.strategies.models import (
    BacktestResult,
    ImmutableVersionError,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
)
from apps.strategies.oos_observations import (
    PERIOD,
    compute_source_hash,
    ingest_oos_observations,
    validate_equity_return,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.observation_windows import (
    InsufficientOverlapError as OWInsufficientOverlap,
    ZeroVarianceError as OWZeroVariance,
    compute_series_for_strategy_pair,
)
from apps.strategies.portfolio_alloc import (
    ConstraintViolationError,
    InsufficientOverlapError,
    aligned_observation_matrix,
    aligned_return_series,
    covariance_from_aligned,
    m2_weights_from_versions,
    m3_erc_from_versions,
    m4_min_variance_from_versions,
)
from apps.strategies.portfolio_m5 import m5_weights_from_versions


class OOSBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            "oos_admin", "oos@example.com", "x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="OOS", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="OOS/USDT:USDT", exchange=self.account, base_asset="OOS")
        self.settings = SystemGlobalSettings.get_settings()
        self.t0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)

    @staticmethod
    def curve(start, equities, step=timedelta(hours=1)):
        return [
            [(start + step * i).isoformat(), eq]
            for i, eq in enumerate(equities)
        ]

    def fold(self, start, equities, *, step=timedelta(hours=1),
             test_end=None, curve=None):
        if test_end is None:
            n = len(curve) if curve is not None else (
                len(equities) if equities is not None else 1)
            test_end = start + step * n
        out = {
            "test_start": start.isoformat(),
            "test_end": test_end.isoformat(),
            "train_start": (start - timedelta(days=90)).isoformat(),
            "train_end": start.isoformat(),
        }
        if curve is not None:
            out["oos_curve"] = curve
        elif equities is not None:
            out["oos_curve"] = self.curve(start, equities, step)
        return out

    def make_result(self, key, folds, *, timeframe="1h", gate_passed=False,
                    config_extra=None, config_override=None, metrics=None,
                    params=None, pair=None, link=True, version_link=True,
                    result_kwargs=None):
        strategy = Strategy.objects.create(key=key, name=key)
        config = {"timeframe": timeframe, "study_pair": self.pair.symbol}
        if config_extra:
            config.update(config_extra)
        if config_override is not None:
            config = config_override
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1, config_snapshot=config,
        )
        pair = pair or self.pair
        defaults = dict(
            pair=pair, strategy=key, timeframe=timeframe,
            engine_version=ResearchGate.ENGINE_VERSION,
            fold_results=folds,
            metrics=metrics if metrics is not None else {"initial_equity": 100.0},
            params=params if params is not None else {},
            version=version if version_link else None,
            data_end=dj_timezone.now(),
        )
        if gate_passed:
            defaults.update(
                status="PASSED", is_oos_positive=True, oos_trades=50,
                oos_net_return_pct=Decimal("3"),
                oos_max_drawdown_pct=Decimal("5"),
                deflated_sharpe=Decimal("0.9682"),
                deflated_sharpe_multiplicity=Decimal("0.9682"),
                deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            )
        else:
            defaults.update(
                status="FAILED", is_oos_positive=False, oos_trades=10,
                oos_net_return_pct=Decimal("-5"),
                oos_max_drawdown_pct=Decimal("30"),
                deflated_sharpe=Decimal("0.0"),
                deflated_sharpe_multiplicity=Decimal("0.0"),
                deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            )
        if result_kwargs:
            defaults.update(result_kwargs)
        result = BacktestResult.objects.create(**defaults)
        if link:
            result = StrategyLifecycleService.link_backtest_to_version(
                result, version, self.user)
            result.refresh_from_db()
        return version, result

    @staticmethod
    def equity_path(returns, initial=Decimal("100")):
        eq = initial
        out = []
        for r in returns:
            eq = (eq * (Decimal("1") + Decimal(str(r)))).quantize(
                Decimal("0.00000001"))
            out.append(float(eq))
        return out


class OOSValidationUnitTests(TestCase):
    def test_equity_return_valid_and_mismatch(self):
        ok, code, vals = validate_equity_return(100, 110, Decimal("0.10"))
        self.assertTrue(ok, code)
        self.assertEqual(vals["net_return"], Decimal("0.10000000"))
        self.assertEqual(vals["equity_before"], Decimal("100.00000000"))
        ok, code, _ = validate_equity_return(100, 110, Decimal("0.05"))
        self.assertFalse(ok)
        self.assertEqual(code, "EQUITY_RETURN_MISMATCH")
        ok, code, _ = validate_equity_return(100, 110)
        self.assertTrue(ok)
        self.assertEqual(vals["net_return"], Decimal("0.10000000"))

    def test_equity_return_rejects_invalid(self):
        for bad in (0, -1, None, True, "100"):
            ok, code, _ = validate_equity_return(bad, 110)
            self.assertFalse(ok)
            self.assertIn(code, ("INVALID_EQUITY", "NON_POSITIVE_EQUITY"))
        ok, code, _ = validate_equity_return(100, 0)
        self.assertFalse(ok)
        self.assertEqual(code, "NON_POSITIVE_EQUITY")
        ok, code, _ = validate_equity_return(float("nan"), 100)
        self.assertFalse(ok)
        self.assertEqual(code, "INVALID_EQUITY")
        ok, code, _ = validate_equity_return(100, float("inf"))
        self.assertFalse(ok)
        self.assertEqual(code, "INVALID_EQUITY")
        ok, code, _ = validate_equity_return(100, 1200)  # +1100% -> r=11
        self.assertFalse(ok)
        self.assertEqual(code, "RETURN_OUT_OF_RANGE")
        ok, code, _ = validate_equity_return(100, 110, Decimal("NaN"))
        self.assertFalse(ok)
        self.assertEqual(code, "INVALID_RETURN")
        ok, code, _ = validate_equity_return(1, 1e15)
        self.assertFalse(ok)
        self.assertIn(code, ("EQUITY_OUT_OF_RANGE", "RETURN_OUT_OF_RANGE"))


class OOSPipelineIngestTests(OOSBase):
    """Legacy/unsealed results are quarantine metadata only (DR-08/OOS-04).

    They must never create StrategyReturnObservation rows; the analysis report
    still records validation diagnostics for research visibility.
    """

    def _assert_quarantined(self, report):
        self.assertFalse(report.ok)
        self.assertTrue(any(
            e.startswith("LEGACY_OR_UNSEALED_SOURCE")
            for e in report.fatal_errors), report.fatal_errors)
        self.assertEqual(report.created, 0)
        self.assertEqual(report.existing, 0)
        self.assertEqual(report.committed, False)
        self.assertEqual(report.research_scope, "RESEARCH_ARTIFACT_ONLY")
        self.assertEqual(StrategyReturnObservation.objects.count(), 0)

    def test_valid_single_fold_analysis_is_quarantined_with_zero_writes(self):
        start = self.t0
        fold = self.fold(start, [101, 111, 99])
        _version, result = self.make_result(
            "oos_valid", [fold], metrics={"initial_equity": 100.0})
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 3)
        self.assertEqual(report.valid_points, 3)
        self.assertEqual(report.excluded_points, 0)
        self.assertFalse(report.research_gate_passed)
        self.assertEqual(report.version_status, "DRAFT")

    def test_multiple_contiguous_folds_quarantined(self):
        f1 = self.fold(self.t0, [101, 111],
                       test_end=self.t0 + timedelta(hours=2))
        f2 = self.fold(self.t0 + timedelta(hours=2), [121, 100],
                       test_end=self.t0 + timedelta(hours=4))
        _v, result = self.make_result("oos_multi", [f1, f2])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 4)
        self.assertEqual(report.valid_points, 4)

    def test_rejection_is_deterministic_and_idempotent(self):
        fold = self.fold(self.t0, [101, 111, 99])
        _v, result = self.make_result("oos_idem", [fold])
        r1 = ingest_oos_observations(result)
        r2 = ingest_oos_observations(result)
        self._assert_quarantined(r1)
        self._assert_quarantined(r2)
        self.assertEqual((r1.valid_points, r2.valid_points), (3, 3))

    def test_dry_run_writes_nothing(self):
        fold = self.fold(self.t0, [101, 111, 99])
        _v, result = self.make_result("oos_dry", [fold])
        report = ingest_oos_observations(result, dry_run=True)
        self._assert_quarantined(report)
        self.assertEqual(report.would_create, 0)

    def test_unsorted_curve_analysis_order(self):
        start = self.t0
        fold = self.fold(start, None, curve=[
            [(start + timedelta(hours=2)).isoformat(), 99],
            [start.isoformat(), 101],
            [(start + timedelta(hours=1)).isoformat(), 111],
        ])
        _v, result = self.make_result("oos_unsorted", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 3)
        self.assertEqual(report.valid_points, 3)

    def test_duplicate_timestamps_all_duplicates_excluded(self):
        start = self.t0
        fold = self.fold(start, None, test_end=start + timedelta(hours=3),
                         curve=[
                             [start.isoformat(), 101],
                             [start.isoformat(), 102],
                             [(start + timedelta(hours=1)).isoformat(), 110],
                             [(start + timedelta(hours=2)).isoformat(), 120],
                         ])
        _v, result = self.make_result("oos_dupts", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 4)
        self.assertEqual(report.valid_points, 1)
        self.assertEqual(report.excluded_points, 3)
        self.assertEqual(report.excluded_reasons.get("DUPLICATE_TIMESTAMP"), 2)
        self.assertEqual(report.excluded_reasons.get("MISSING_PRIOR_BAR"), 1)

    def test_missing_and_empty_oos_curves(self):
        start = self.t0
        f_missing = self.fold(start, None,
                              test_end=start + timedelta(hours=2))
        f_empty = self.fold(start + timedelta(hours=3), None,
                            test_end=start + timedelta(hours=5), curve=[])
        _v, result = self.make_result("oos_empty", [f_missing, f_empty])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 0)
        self.assertEqual(report.fold_errors.get("MISSING_OOS_CURVE"), 1)
        self.assertEqual(report.fold_errors.get("EMPTY_OOS_CURVE"), 1)

    def test_malformed_points_and_invalid_equity(self):
        start = self.t0
        naive = datetime(2026, 1, 1, 1, 0).isoformat()
        fold = self.fold(start, None, test_end=start + timedelta(hours=10),
                         curve=[
                             "not-a-pair",
                             [start.isoformat()],
                             ["bad-ts", 100],
                             [naive, 100],
                             [(start + timedelta(minutes=30)).isoformat(), 100],
                             [(start + timedelta(hours=1)).isoformat(), -5],
                             [(start + timedelta(hours=2)).isoformat(), "abc"],
                             [(start + timedelta(hours=3)).isoformat(), None],
                             [(start + timedelta(hours=4)).isoformat(), "NaN"],
                             [(start + timedelta(hours=5)).isoformat(),
                              "Infinity"],
                             [(start + timedelta(hours=6)).isoformat(), 101],
                             [(start + timedelta(hours=7)).isoformat(), 111],
                         ])
        _v, result = self.make_result("oos_malformed", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        reasons = report.excluded_reasons
        self.assertEqual(reasons.get("MALFORMED_POINT"), 2)
        self.assertEqual(reasons.get("INVALID_TIMESTAMP"), 1)
        self.assertEqual(reasons.get("NAIVE_TIMESTAMP"), 1)
        self.assertEqual(reasons.get("TIMESTAMP_NOT_HOUR_ALIGNED"), 1)
        self.assertEqual(reasons.get("NON_POSITIVE_EQUITY"), 1)
        self.assertEqual(reasons.get("INVALID_EQUITY"), 4)
        self.assertEqual(reasons.get("MISSING_PRIOR_BAR"), 1)
        self.assertEqual(report.valid_points, 1)
        self.assertEqual(report.excluded_points, report.source_points - 1)

    def test_return_out_of_range_and_negative_equity(self):
        start = self.t0
        fold = self.fold(start, [100, 1200, 50], test_end=start + timedelta(hours=3))
        _v, result = self.make_result("oos_badret", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.valid_points, 2)
        self.assertEqual(report.excluded_reasons.get("RETURN_OUT_OF_RANGE"), 1)

        fold2 = self.fold(start, [100, -1, 50, 60],
                          test_end=start + timedelta(hours=4))
        _v2, result2 = self.make_result("oos_neg", [fold2])
        report2 = ingest_oos_observations(result2)
        self._assert_quarantined(report2)
        self.assertEqual(report2.excluded_reasons.get("NON_POSITIVE_EQUITY"), 1)
        self.assertEqual(report2.excluded_reasons.get("GAP_IN_OOS_CURVE"), 1)

    def test_is_data_in_oos_curve_excluded(self):
        start = self.t0
        fold = self.fold(start, None, test_end=start + timedelta(hours=3),
                         curve=[
                             [(start - timedelta(hours=2)).isoformat(), 90],
                             [(start - timedelta(hours=1)).isoformat(), 95],
                             [start.isoformat(), 101],
                             [(start + timedelta(hours=1)).isoformat(), 111],
                             [(start + timedelta(hours=2)).isoformat(), 99],
                             [(start + timedelta(hours=3)).isoformat(), 105],
                         ])
        _v, result = self.make_result("oos_is", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 6)
        self.assertEqual(report.valid_points, 3)
        self.assertEqual(report.excluded_reasons.get("OUTSIDE_FOLD_TEST_WINDOW"), 3)

    def test_gaps_do_not_create_fake_zero_or_multi_bar_returns(self):
        start = self.t0
        fold = self.fold(start, None, test_end=start + timedelta(hours=5),
                         curve=[
                             [start.isoformat(), 100],
                             [(start + timedelta(hours=1)).isoformat(), 110],
                             [(start + timedelta(hours=3)).isoformat(), 120],
                             [(start + timedelta(hours=4)).isoformat(), 130],
                         ])
        _v, result = self.make_result("oos_gap", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.source_points, 4)
        self.assertEqual(report.valid_points, 3)
        self.assertEqual(report.excluded_reasons.get("GAP_IN_OOS_CURVE"), 1)
        self.assertEqual(report.gaps_detected, 1)

    def test_late_curve_start_does_not_use_initial_equity(self):
        start = self.t0
        fold = self.fold(start, None, test_end=start + timedelta(hours=3),
                         curve=[
                             [(start + timedelta(hours=1)).isoformat(), 105],
                             [(start + timedelta(hours=2)).isoformat(), 115],
                         ])
        _v, result = self.make_result("oos_late", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.valid_points, 1)
        self.assertEqual(report.excluded_reasons.get("MISSING_PRIOR_BAR"), 1)

    def test_missing_initial_equity_excludes_first_bar_only(self):
        start = self.t0
        fold = self.fold(start, [101, 111, 99])
        _v, result = self.make_result("oos_noinit", [fold], metrics={})
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.excluded_reasons.get("MISSING_INITIAL_EQUITY"), 1)
        self.assertEqual(report.valid_points, 2)

    def test_overlapping_folds_fail_closed(self):
        start = self.t0
        f1 = self.fold(start, [101, 111], test_end=start + timedelta(hours=3))
        f2 = self.fold(start + timedelta(hours=2), [99, 105],
                       test_end=start + timedelta(hours=4))
        _v, result = self.make_result("oos_overlap", [f1, f2])
        report = ingest_oos_observations(result)
        self.assertFalse(report.ok)
        self.assertTrue(any(e.startswith("OVERLAPPING_FOLD_WINDOWS")
                            for e in report.fatal_errors))
        self.assertEqual(report.created, 0)
        self.assertEqual(StrategyReturnObservation.objects.count(), 0)
        self.assertGreater(report.source_points, 0)
        self.assertEqual(report.excluded_reasons.get(
            "OVERLAPPING_FOLD_WINDOWS"), report.source_points)

    def test_unsupported_timeframe_4h_fail_closed(self):
        start = self.t0
        fold = self.fold(start, [101, 111], step=timedelta(hours=4),
                         test_end=start + timedelta(hours=8))
        _v, result = self.make_result(
            "oos_4h", [fold], timeframe="4h",
            config_override={"timeframe": "4h", "study_pair": self.pair.symbol})
        self.assertEqual(result.validation_status, "FAILED")
        report = ingest_oos_observations(result)
        self.assertFalse(report.ok)
        self.assertTrue(any(e.startswith("UNSUPPORTED_TIMEFRAME")
                            for e in report.fatal_errors))
        self.assertEqual(report.created, 0)
        self.assertEqual(StrategyReturnObservation.objects.count(), 0)

    def test_mislabeled_cadence_4h_curve_as_1h_rejected(self):
        start = self.t0
        fold = self.fold(start, None, test_end=start + timedelta(hours=12),
                         curve=[
                             [start.isoformat(), 101],
                             [(start + timedelta(hours=4)).isoformat(), 111],
                             [(start + timedelta(hours=8)).isoformat(), 121],
                         ])
        _v, result = self.make_result("oos_badcadence", [fold])
        report = ingest_oos_observations(result)
        self._assert_quarantined(report)
        self.assertEqual(report.excluded_reasons.get(
            "TIMEFRAME_SPACING_MISMATCH"), 3)

    def test_config_timeframe_and_pair_mismatch(self):
        start = self.t0
        fold = self.fold(start, [101, 111])
        _v, r_tf = self.make_result(
            "oos_cfgtf", [fold],
            config_override={"timeframe": "4h", "study_pair": self.pair.symbol})
        rep = ingest_oos_observations(r_tf)
        self.assertFalse(rep.ok)
        self.assertTrue(any(e.startswith("TIMEFRAME_CONFIG_MISMATCH")
                            for e in rep.fatal_errors))
        self.assertEqual(rep.created, 0)
        self.assertEqual(StrategyReturnObservation.objects.count(), 0)

        _v2, r_pair = self.make_result(
            "oos_cfgpair", [fold],
            config_override={"timeframe": "1h",
                             "study_pair": "OTHER/USDT:USDT"})
        rep2 = ingest_oos_observations(r_pair)
        self.assertFalse(rep2.ok)
        self.assertTrue(any(e.startswith("PAIR_CONFIG_MISMATCH")
                            for e in rep2.fatal_errors))
        self.assertEqual(rep2.created, 0)

    def test_wrong_strategy_version_and_tampered_version_hash(self):
        start = self.t0
        fold = self.fold(start, [101, 111])
        _v, result = self.make_result("oos_wrongstrategy", [fold])
        BacktestResult.objects.filter(pk=result.pk).update(strategy="other")
        result.refresh_from_db()
        rep = ingest_oos_observations(result)
        self.assertFalse(rep.ok)
        self.assertTrue(any(e.startswith("STRATEGY_VERSION_MISMATCH")
                            for e in rep.fatal_errors))
        self.assertEqual(rep.created, 0)

        _v2, result2 = self.make_result("oos_tamperhash", [fold])
        StrategyVersion.objects.filter(pk=_v2.pk)._b1_internal().update(
            config_hash="0" * 64)
        rep2 = ingest_oos_observations(result2)
        self.assertFalse(rep2.ok)
        self.assertTrue(any(e.startswith("VERSION_CONFIG_HASH_MISMATCH")
                            for e in rep2.fatal_errors))
        self.assertEqual(rep2.created, 0)

    def test_legacy_passed_without_version_or_evidence_is_rejected(self):
        start = self.t0
        fold = self.fold(start, [101, 111, 99])
        _v, legacy = self.make_result(
            "oos_legacy", [fold], link=False, version_link=False,
            result_kwargs={"validation_status": "PASSED"})
        self.assertIsNone(legacy.version_id)
        rep = ingest_oos_observations(legacy)
        self.assertFalse(rep.ok)
        self.assertTrue(any(e.startswith("MISSING_VERSION_LINKAGE")
                            for e in rep.fatal_errors))
        self.assertEqual(rep.created, 0)
        self.assertEqual(StrategyReturnObservation.objects.count(), 0)

        strategy = Strategy.objects.create(key="oos_noev", name="oos_noev")
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1,
            config_snapshot={"timeframe": "1h",
                             "study_pair": self.pair.symbol})
        result = BacktestResult.objects.create(
            pair=self.pair, strategy="oos_noev", version=version,
            timeframe="1h", fold_results=[fold],
            metrics={"initial_equity": 100.0}, validation_status="PASSED",
        )
        rep2 = ingest_oos_observations(result)
        self.assertFalse(rep2.ok)
        self.assertTrue(any(e.startswith("MISSING_RESEARCH_GATE_EVIDENCE")
                            for e in rep2.fatal_errors))
        self.assertEqual(rep2.created, 0)

    def test_evidence_config_hash_mismatch_and_inconsistent_status(self):
        start = self.t0
        fold = self.fold(start, [101, 111])
        _v, result = self.make_result("oos_evhash", [fold])
        ev = dict(result.validation_evidence)
        ev["config_hash"] = "f" * 64
        result.validation_evidence = ev
        result.save(update_fields=["validation_evidence"])
        rep = ingest_oos_observations(result)
        self.assertFalse(rep.ok)
        self.assertTrue(any(e.startswith("CONFIG_HASH_MISMATCH")
                            for e in rep.fatal_errors))
        self.assertEqual(rep.created, 0)

        _v2, result2 = self.make_result("oos_status", [fold])
        result2.validation_status = "PASSED"
        result2.save(update_fields=["validation_status"])
        rep2 = ingest_oos_observations(result2)
        self.assertFalse(rep2.ok)
        self.assertTrue(any(e.startswith("VALIDATION_STATUS_INCONSISTENT")
                            for e in rep2.fatal_errors))
        self.assertEqual(rep2.created, 0)

        _v3, result3 = self.make_result("oos_params", [fold])
        result3.params = {"config_hash": "b" * 64}
        result3.save(update_fields=["params"])
        rep3 = ingest_oos_observations(result3)
        self.assertFalse(rep3.ok)
        self.assertTrue(any(e.startswith("PARAMS_CONFIG_HASH_MISMATCH")
                            for e in rep3.fatal_errors))
        self.assertEqual(rep3.created, 0)

    def test_gate_passed_result_is_still_research_artifact_only(self):
        start = self.t0
        fold = self.fold(start, [101, 111, 99])
        version, result = self.make_result(
            "oos_gatepassed", [fold], gate_passed=True)
        self.assertEqual(result.validation_status, "PASSED")
        self.assertEqual(version.status, "DRAFT")
        rep = ingest_oos_observations(result)
        self._assert_quarantined(rep)
        self.assertTrue(rep.research_gate_passed)
        version.refresh_from_db()
        self.assertEqual(version.status, "DRAFT")

    def test_conflicting_existing_observation_fails_closed_without_overwrite(self):
        end_ts = (dj_timezone.now().replace(minute=0, second=0, microsecond=0))
        start = end_ts - timedelta(hours=3)
        returns = [Decimal("0.01"), Decimal("0.01"), Decimal("0.01")]
        timestamps = [start + timedelta(hours=i + 1) for i in range(3)]
        version, sealed = make_sealed_source(
            pair=self.pair, strategy_key="oos_conflict",
            returns=returns, timestamps=timestamps, write_observations=False,
        )
        # Pre-existing legacy observation on one timestamp conflicts.
        StrategyReturnObservation.objects.create(
            strategy_version=version, backtest_result=sealed, pair=self.pair,
            timestamp=timestamps[0], period="1h",
            net_return=Decimal("0.5"), equity_before=Decimal("100"),
            equity_after=Decimal("150"),
        )
        rep = ingest_oos_observations(sealed)
        self.assertFalse(rep.ok)
        self.assertTrue(any(e.startswith("OBSERVATION_CONFLICT")
                            for e in rep.fatal_errors), rep.fatal_errors)
        self.assertEqual(rep.created, 0)
        self.assertEqual(StrategyReturnObservation.objects.count(), 1)
        row = StrategyReturnObservation.objects.get()
        self.assertEqual(row.equity_after, Decimal("150"))

    def test_append_only_protection_remains_enforced(self):
        end_ts = (dj_timezone.now().replace(minute=0, second=0, microsecond=0))
        start = end_ts - timedelta(hours=3)
        returns = [Decimal("0.01"), Decimal("0.01"), Decimal("0.01")]
        timestamps = [start + timedelta(hours=i + 1) for i in range(3)]
        _version, sealed = make_sealed_source(
            pair=self.pair, strategy_key="oos_appendonly",
            returns=returns, timestamps=timestamps,
        )
        self.assertEqual(StrategyReturnObservation.objects.count(), 3)
        obs = StrategyReturnObservation.objects.order_by("id").first()
        obs.net_return = Decimal("0.5")
        with self.assertRaises(ImmutableVersionError):
            obs.save()
        with self.assertRaises(ImmutableVersionError):
            obs.delete()
        with self.assertRaises(ImmutableVersionError):
            StrategyReturnObservation.objects.filter(pk=obs.pk).update(
                net_return=Decimal("0.5"))
        with self.assertRaises(ImmutableVersionError):
            StrategyReturnObservation.objects.filter(pk=obs.pk).delete()
        with self.assertRaises(ImmutableVersionError):
            StrategyReturnObservation.objects.bulk_update(
                [obs], ["net_return"])
        self.assertEqual(StrategyReturnObservation.objects.count(), 3)


class OOSB2CompatibilityTests(OOSBase):
    def _recent_base(self):
        return (dj_timezone.now().replace(minute=0, second=0, microsecond=0)
                - timedelta(hours=80))

    def _ingest_series(self, key, start, returns, *, gate_passed=False):
        timestamps = [
            start + timedelta(hours=i + 1) for i in range(len(returns))
        ]
        version, result = make_sealed_source(
            pair=self.pair,
            strategy_key=key,
            returns=returns,
            timestamps=timestamps,
            gate_passed=True,
        )
        self.assertEqual(
            StrategyReturnObservation.objects.filter(
                strategy_version=version,
            ).count(),
            len(returns),
        )
        return version, result

    def test_observation_windows_align_and_fail_closed(self):
        start = self._recent_base()
        values = [Decimal("0.02") if i % 2 == 0 else Decimal("-0.02")
                  for i in range(40)]
        v1, _ = self._ingest_series("oos_b2_a", start, values)
        returns, count = compute_series_for_strategy_pair(v1.pk, self.pair.pk)
        self.assertEqual(count, 40)
        self.assertEqual(len(returns), 40)
        # M2-style window is 1h closed bars: timestamps aligned hourly, UTC
        series = aligned_return_series(v1.pk)
        self.assertEqual(len(series), 40)
        self.assertEqual(
            [ts for ts, _ in series],
            [start + timedelta(hours=i + 1) for i in range(40)],
        )
        self.assertTrue(all(ts.tzinfo is not None for ts, _ in series))

        # insufficient overlap (< MIN_COMMON_OBSERVATIONS=30) fails closed
        v_small, _ = self._ingest_series(
            "oos_b2_small", start, values[:10])
        with self.assertRaises(OWInsufficientOverlap):
            compute_series_for_strategy_pair(v_small.pk, self.pair.pk)
        with self.assertRaises(InsufficientOverlapError):
            _ordered, aligned_rows = aligned_observation_matrix([v1, v_small])
            covariance_from_aligned(aligned_rows)

        # zero variance fails closed in B2; pipeline does not fake zeros
        v_flat, _ = self._ingest_series(
            "oos_b2_flat", start, [Decimal("0")] * 40)
        with self.assertRaises(OWZeroVariance):
            compute_series_for_strategy_pair(v_flat.pk, self.pair.pk)

    def test_m2_m3_m4_m5_calculable_from_pipeline_observations(self):
        start = self._recent_base()
        pa = [Decimal("0.020") if i % 2 == 0 else Decimal("-0.020")
              for i in range(40)]
        pb_cycle = [Decimal("0.020"), Decimal("0.020"),
                    Decimal("-0.020"), Decimal("-0.020")]
        pc_cycle = [Decimal("0.020"), Decimal("-0.020"),
                    Decimal("-0.020"), Decimal("0.020")]
        pb = [pb_cycle[i % 4] for i in range(40)]
        pc = [pc_cycle[i % 4] for i in range(40)]
        versions = [
            self._ingest_series("oos_m2_a", start, pa)[0],
            self._ingest_series("oos_m2_b", start, pb)[0],
            self._ingest_series("oos_m2_c", start, pc)[0],
        ]
        ordered, rows, timestamps = aligned_observation_matrix(
            versions, lookback_bars=720, with_timestamps=True)
        self.assertEqual(len(rows), 40)
        self.assertEqual(len(timestamps), 40)
        self.assertEqual([v.strategy.key for v in ordered],
                         ["oos_m2_a", "oos_m2_b", "oos_m2_c"])
        kwargs = dict(min_strategies=2, max_strategies=6,
                      min_weight=Decimal("0.05"), max_weight=Decimal("0.40"))
        _, m2 = m2_weights_from_versions(versions, **kwargs)[:2]
        _, m3 = m3_erc_from_versions(versions, **kwargs)
        _, m4 = m4_min_variance_from_versions(versions, **kwargs)
        m5 = m5_weights_from_versions(versions)
        for weights in (m2, m3, m4):
            self.assertEqual(sum(weights), Decimal("1.0000"))
            self.assertTrue(all(Decimal("0.05") <= w <= Decimal("0.40")
                                for w in weights))
        self.assertEqual(sum(m5.weights), Decimal("1.0000"))
        self.assertEqual(m5.common_observations, 40)
        self.assertEqual(len(m5.weights), 3)

    def test_insufficient_common_observations_m3(self):
        start = self._recent_base()
        pattern = [Decimal("0.02") if i % 2 == 0 else Decimal("-0.02")
                   for i in range(40)]
        v1, _ = self._ingest_series("oos_ov_a", start, pattern)
        v2, _ = self._ingest_series(
            "oos_ov_b", start - timedelta(hours=1000), pattern)
        with self.assertRaises(InsufficientOverlapError):
            m3_erc_from_versions(
                [v1, v2], min_strategies=2, max_strategies=6,
                min_weight=Decimal("0.05"), max_weight=Decimal("0.40"))
