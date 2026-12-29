"""Hardening tests: sealed field tamper, segments, obs-v2 hash, DB guards 0034."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth.models import User
from django.db import DatabaseError, connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import (
    BacktestResult, ResearchApprovalRecord, Strategy,
    StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_contract import (
    CURVE_NORMALIZED_INDEX, MULTIPLICITY_APPROVED_776, NUMERIC_D1,
    OBS_SCHEMA_VERSION, PROTOCOL_APPROVED_FOR_B2, PROTOCOL_P2,
    SEGMENT_AGGREGATION_POLICY, SEGMENTS_SCHEMA_VERSION,
    CanonicalCurveError, build_segmented_oos_result,
    compute_observation_source_hash_v2, validate_evidence_timestamps_v2,
)
from apps.strategies.oos_observations import compute_source_hash
from apps.strategies.oos_provenance import (
    ProvenanceError, seal_backtest_result, verify_sealed_result,
    write_canonical_observations,
)
from apps.strategies.oos_test_helpers import ensure_test_approvals


class SealedHardeningBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("hard_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="HARD", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="HARD/USDT:USDT", exchange=self.account, base_asset="HARD")
        self.other_pair = TradingPair.objects.create(
            symbol="HARD2/USDT:USDT", exchange=self.account, base_asset="HARD2")
        self.settings = SystemGlobalSettings.get_settings()
        self.now = (dj_timezone.now().replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=1))
        self.cutoff = self.now
        self.start = self.cutoff - timedelta(hours=12)

    def _make_result(self, key="hard_strategy"):
        strategy = Strategy.objects.create(key=key, name=key)
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1,
            config_snapshot={"timeframe": "1h", "study_pair": self.pair.symbol},
            status="PASSED",
        )
        points = []
        eq = Decimal("100")
        for i in range(12):
            ts = self.start + timedelta(hours=i)
            eq = (eq * (Decimal("1.005") if i % 2 == 0 else Decimal("0.999"))).quantize(
                Decimal("0.00000001"))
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
            "evaluated_at": (self.cutoff - timedelta(minutes=5)).isoformat(),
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
            data_manifest={"candles_hash": "a" * 64, "bars": 12},
            protocol_version=PROTOCOL_P2,
            curve_semantics=CURVE_NORMALIZED_INDEX,
            numeric_contract=NUMERIC_D1,
            multiplicity_contract=mc,
            gate_settings=self.settings,
        )


class SealedFieldTamperTests(SealedHardeningBase):
    def test_every_sealed_field_tamper_is_detected(self):
        version, result = self._make_result("tamper_fields")
        sealed = self._seal(result)
        other_strategy = Strategy.objects.create(key="other_strategy", name="other")
        other_version = StrategyVersion.objects.create(
            strategy=other_strategy, version_number=1, config_snapshot={})
        base_cases = [
            ("evidence_hash", "0" * 64),
            ("manifest_hash", "0" * 64),
            ("canonical_oos_hash", "0" * 64),
            ("fold_manifest_hash", "0" * 64),
            ("trades_manifest_hash", "0" * 64),
            ("full_params_hash", "0" * 64),
            ("data_manifest_hash", "0" * 64),
            ("coverage_manifest_hash", "0" * 64),
            ("experiment_config_hash", "0" * 64),
            ("gate_settings_hash", "0" * 64),
            ("data_end", self.cutoff + timedelta(hours=1)),
            ("sealed_at", self.now + timedelta(hours=1)),
            ("oos_net_return_pct", Decimal("99")),
            ("oos_max_drawdown_pct", Decimal("99")),
            ("oos_sharpe", Decimal("99")),
            ("oos_trades", 999),
            ("deflated_sharpe", Decimal("0.9999")),
            ("deflated_sharpe_multiplicity", Decimal("0.9999")),
            ("deflated_sharpe_trials", 777),
            ("protocol_version", "P3_SEQUENTIAL_DISJOINT_V2"),
            ("numeric_contract", "decimal_engine_v2"),
            ("curve_semantics", "EXECUTABLE_CONTINUOUS_ACCOUNT"),
            ("status", "FAILED"),
            ("is_oos_positive", False),
            ("approved_for_live", True),
            ("version_id", other_version.pk),
            ("strategy", "other_strategy"),
            ("timeframe", "4h"),
            ("data_fingerprint", "tampered"),
            ("params", {"tampered": True}),
            ("metrics", {"initial_equity": 100.0, "tampered": 1}),
            ("data_manifest", {"candles_hash": "b" * 64, "bars": 12}),
            ("coverage_manifest", {"status": "COMPLETE", "tampered": True}),
            ("experiment_config", {"tampered": True}),
            ("gate_settings_snapshot", {"min_deflated_sharpe": "0.1000"}),
            ("multiplicity_contract", {
                "protocol_eligibility_status": "PENDING_MATH_APPROVAL",
                "multiplicity_approval_status": MULTIPLICITY_APPROVED_776,
                "numeric_contract_approval_status": "APPROVED",
            }),
            ("validation_evidence", {
                "config_hash": version.config_hash, "dsr": "0.9682",
                "trials": 776, "min_dsr": "0.9500", "gate_passed": False,
                "gate_reason": "tampered",
            }),
            ("validation_status", "FAILED"),
        ]
        # Multiplicity_contract is JSON stored as a dict; mutate a fresh copy.
        for field, value in base_cases:
            with self.subTest(field=field):
                fresh = BacktestResult.objects.get(pk=sealed.pk)
                if field == "validation_evidence":
                    fresh.validation_evidence = value
                elif field in ("multiplicity_contract", "data_manifest",
                               "coverage_manifest", "experiment_config",
                               "gate_settings_snapshot", "metrics", "params"):
                    setattr(fresh, field, value)
                elif field == "sealed_at":
                    fresh.sealed_at = value
                elif field == "version_id":
                    fresh.version_id = value
                else:
                    setattr(fresh, field, value)
                ok, errors = verify_sealed_result(fresh)
                self.assertFalse(ok, f"{field} tamper was not detected")
                self.assertTrue(errors)

        # Sanity: untouched stored row verifies cleanly.
        fresh = BacktestResult.objects.get(pk=sealed.pk)
        ok, errors = verify_sealed_result(fresh)
        self.assertTrue(ok, errors)

    def test_self_attested_approvals_without_registry_are_rejected(self):
        _, result = self._make_result("approval_missing")
        mc_no_refs = {
            "protocol_eligibility_status": PROTOCOL_APPROVED_FOR_B2,
            "multiplicity_approval_status": MULTIPLICITY_APPROVED_776,
            "numeric_contract_approval_status": "APPROVED",
        }
        with self.assertRaises(ProvenanceError) as cm:
            seal_backtest_result(
                result,
                data_manifest={"candles_hash": "a" * 64, "bars": 12},
                protocol_version=PROTOCOL_P2,
                curve_semantics=CURVE_NORMALIZED_INDEX,
                numeric_contract=NUMERIC_D1,
                multiplicity_contract=mc_no_refs,
                gate_settings=self.settings,
            )
        self.assertEqual(cm.exception.code, "APPROVAL_RECORD_REQUIRED")
        self.assertFalse(BacktestResult.objects.get(pk=result.pk).sealed_at)

        _, result2 = self._make_result("approval_bad_payload")
        ResearchApprovalRecord.objects.create(
            approval_type="PROTOCOL", approval_ref="BAD-PROTO-REF",
            status="ACTIVE", payload={"tampered": True}, approved_by="x")
        mc_valid = ensure_test_approvals(PROTOCOL_P2, mc_no_refs, NUMERIC_D1)
        mc_valid["protocol_approval_ref"] = "BAD-PROTO-REF"
        with self.assertRaises(ProvenanceError) as cm2:
            seal_backtest_result(
                result2,
                data_manifest={"candles_hash": "a" * 64, "bars": 12},
                protocol_version=PROTOCOL_P2,
                curve_semantics=CURVE_NORMALIZED_INDEX,
                numeric_contract=NUMERIC_D1,
                multiplicity_contract=mc_valid,
                gate_settings=self.settings,
            )
        self.assertEqual(cm2.exception.code, "APPROVAL_RECORD_REQUIRED")

    def test_fold_results_tamper_detected(self):
        _, result = self._make_result("tamper_fold")
        sealed = self._seal(result)
        fresh = BacktestResult.objects.get(pk=sealed.pk)
        folds = [dict(f) for f in fresh.fold_results]
        folds[0]["oos_curve"] = [list(p) for p in folds[0]["oos_curve"]]
        folds[0]["oos_curve"][0][1] = float(
            Decimal(str(folds[0]["oos_curve"][0][1])) + Decimal("1"))
        fresh.fold_results = folds
        ok, errors = verify_sealed_result(fresh)
        self.assertFalse(ok)
        self.assertTrue(errors)

    def test_pair_tamper_detected(self):
        _, result = self._make_result("tamper_pair")
        sealed = self._seal(result)
        fresh = BacktestResult.objects.get(pk=sealed.pk)
        fresh.pair_id = self.other_pair.pk
        ok, errors = verify_sealed_result(fresh)
        self.assertFalse(ok)
        self.assertTrue(errors)


class SegmentsAndNumericHashTests(SealedHardeningBase):
    def test_segmented_schema_no_cross_gap_aggregation(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fold1 = {
            "test_start": t0, "test_end": t0 + timedelta(hours=3),
            "points": [(t0 + timedelta(hours=i), Decimal("100") + i)
                       for i in range(3)],
        }
        fold2 = {
            "test_start": t0 + timedelta(hours=5),
            "test_end": t0 + timedelta(hours=7),
            "points": [(t0 + timedelta(hours=5 + i), Decimal("105") + i)
                       for i in range(2)],
        }
        out = build_segmented_oos_result([fold1, fold2], initial_equity=100)
        self.assertEqual(out["schema_version"], SEGMENTS_SCHEMA_VERSION)
        self.assertEqual(out["coverage_status"], "SEGMENTED")
        self.assertFalse(out["gate_eligible"])
        self.assertEqual(len(out["segments"]), 2)
        self.assertEqual(out["aggregation_policy"], SEGMENT_AGGREGATION_POLICY)
        self.assertEqual(len(out["aggregation_policy_hash"]), 64)
        self.assertEqual(len(out["segments_manifest_hash"]), 64)
        for seg in out["segments"]:
            self.assertFalse(seg["gate_eligible"])
            self.assertEqual(len(seg["segment_hash"]), 64)
            self.assertIn("net_return_pct", seg["metrics"])
            self.assertIn("max_drawdown_pct", seg["metrics"])
        # No cross-gap return is fabricated: per-segment returns stay inside.
        all_ts = [r["timestamp"] for s in out["segments"] for r in s["returns"]]
        self.assertEqual(len(all_ts), 5)
        with self.assertRaises(CanonicalCurveError):
            build_segmented_oos_result(
                [fold1, fold2], initial_equity=100,
                aggregation_policy="CROSS_GAP_COMPOUND")

    def test_observation_source_hash_v2_is_canonical_and_deterministic(self):
        version, result = self._make_result("hash_v2")
        sealed = self._seal(result)
        write_canonical_observations(sealed)
        obs = StrategyReturnObservation.objects.filter(
            backtest_result=sealed, observation_schema_version=OBS_SCHEMA_VERSION,
        ).order_by("timestamp").first()
        expected = compute_observation_source_hash_v2(
            version_id=obs.strategy_version_id,
            backtest_result_id=obs.backtest_result_id,
            pair_id=obs.pair_id,
            timestamp=obs.timestamp,
            period=obs.period,
            equity_before=obs.equity_before,
            equity_after=obs.equity_after,
            net_return=obs.net_return,
            canonical_oos_hash=obs.canonical_oos_hash,
            fold_curve_hash=obs.fold_curve_hash,
            source_evidence_hash=obs.source_evidence_hash,
        )
        self.assertEqual(obs.source_hash, expected)
        self.assertEqual(len(expected), 64)
        self.assertNotEqual(obs.source_hash, compute_source_hash(
            obs.strategy_version_id, obs.backtest_result_id, obs.timestamp,
            obs.equity_before, obs.equity_after))
        # Scale-insensitive canonical representation.
        common = dict(
            version_id=obs.strategy_version_id,
            backtest_result_id=obs.backtest_result_id,
            pair_id=obs.pair_id,
            timestamp=obs.timestamp,
            period=obs.period,
            canonical_oos_hash=obs.canonical_oos_hash,
            fold_curve_hash=obs.fold_curve_hash,
            source_evidence_hash=obs.source_evidence_hash,
        )
        h1 = compute_observation_source_hash_v2(
            equity_before=Decimal("100"), equity_after=Decimal("101"),
            net_return=Decimal("0.01"), **common)
        h2 = compute_observation_source_hash_v2(
            equity_before=Decimal("100.000000000000"),
            equity_after=Decimal("101.000000000000"),
            net_return=Decimal("0.010000000000"), **common)
        self.assertEqual(h1, h2)

    def test_legacy_observation_source_hash_unchanged(self):
        version = StrategyVersion.objects.create(
            strategy=Strategy.objects.create(key="legacy_hash", name="legacy_hash"),
            version_number=1, config_snapshot={})
        result = BacktestResult.objects.create(
            pair=self.pair, strategy="legacy_hash", version=version,
            timeframe="1h")
        ts = self.cutoff
        obs = StrategyReturnObservation.objects.create(
            strategy_version=version, backtest_result=result, pair=self.pair,
            timestamp=ts, period="1h", net_return=Decimal("0.01"),
            equity_before=Decimal("100"), equity_after=Decimal("101"),
        )
        self.assertEqual(obs.source_hash, compute_source_hash(
            version.pk, result.pk, ts, Decimal("100"), Decimal("101")))

    def test_future_evidence_timestamp_helper(self):
        now = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
        ok, code, _ = validate_evidence_timestamps_v2(
            now - timedelta(minutes=1), now - timedelta(minutes=2), now)
        self.assertTrue(ok, code)
        ok, code, _ = validate_evidence_timestamps_v2(
            now + timedelta(seconds=1), None, now)
        self.assertFalse(ok)
        self.assertEqual(code, "FUTURE_SEALED_AT")
        ok, code, _ = validate_evidence_timestamps_v2(
            now - timedelta(hours=1), now + timedelta(seconds=1), now)
        self.assertFalse(ok)
        self.assertEqual(code, "FUTURE_EVALUATED_AT")


@skipUnless(connection.vendor == "sqlite", "SQLite trigger catalog check")
class Migration0034GuardTests(SealedHardeningBase):
    def _raw(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def test_0034_applied_and_triggers_present(self):
        self.assertTrue(MigrationRecorder.Migration.objects.filter(
            app="strategies", name="0034_oos_db_guards_hardening").exists())
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name IN "
                "('strategies_strategyreturnobservation','strategies_backtestresult')")
            names = {row[0] for row in cursor.fetchall()}
        for name in (
            "oos_obs_insert_validate", "oos_obs_v2_insert_validate",
            "oos_backtestresult_sealed_insert_guard",
        ):
            self.assertIn(name, names)

    def test_unknown_schema_and_non_hex_rejected(self):
        version, result = self._make_result("guard_schema")
        sealed = self._seal(result)
        ts = self.cutoff.strftime("%Y-%m-%d %H:%M:%S")
        base = {
            "strategy_version_id": version.pk.hex,
            "backtest_result_id": sealed.pk,
            "pair_id": self.pair.pk,
            "timestamp": ts,
            "period": "1h",
            "net_return": Decimal("0.01"),
            "equity_before": Decimal("100"),
            "equity_after": Decimal("101"),
            "source_hash": "a" * 64,
        }
        # Unknown schema version bypass attempt must fail.
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                values = {**base, "observation_schema_version": "obs-v3"}
                cols = ", ".join(values)
                ph = ", ".join(["%s"] * len(values))
                self._raw(
                    f"INSERT INTO strategies_strategyreturnobservation ({cols}) "
                    f"VALUES ({ph})", list(values.values()))
        # Non-hex source_hash must fail.
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                values = {**base, "source_hash": "z" * 64}
                cols = ", ".join(values)
                ph = ", ".join(["%s"] * len(values))
                self._raw(
                    f"INSERT INTO strategies_strategyreturnobservation ({cols}) "
                    f"VALUES ({ph})", list(values.values()))
        # Forged sealed BacktestResult insert without hashes must fail.
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self._raw(
                    "INSERT INTO strategies_backtestresult "
                    "(pair_id, strategy, engine_version, timeframe, data_start, "
                    "data_end, folds, params, metrics, fold_results, data_fingerprint, "
                    "status, failure_reason, oos_net_return_pct, oos_max_drawdown_pct, "
                    "oos_sharpe, oos_trades, deflated_sharpe, deflated_sharpe_trials, "
                    "is_oos_positive, approved_for_live, version_id, validation_status, "
                    "validation_evidence, evidence_schema_version, curve_semantics, "
                    "protocol_version, numeric_contract, multiplicity_contract, "
                    "experiment_config, experiment_config_hash, full_params_hash, "
                    "data_manifest, data_manifest_hash, coverage_manifest, "
                    "coverage_manifest_hash, canonical_oos_hash, fold_manifest_hash, "
                    "trades_manifest_hash, manifest_hash, gate_settings_snapshot, "
                    "gate_settings_hash, evidence_hash, sealed_at, created_at) "
                    "VALUES (%s,'x','wf-v1','1h',%s,%s,1,'{}','{}','[]','x',"
                    "'PASSED','',0,0,0,0,0,776,0,0,%s,'PASSED','{}',"
                    "'wf-oos-v2-evidence','NORMALIZED_WALK_FORWARD_RETURN_INDEX',"
                    "'P2_FROZEN_TRAIN_CONTIGUOUS_V2','x','{}','{}','','','{}','','{}',"
                    "'','','','','{}','','',%s,%s)",
                    [self.pair.pk, ts, ts, version.pk.hex, ts,
                     datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")])
