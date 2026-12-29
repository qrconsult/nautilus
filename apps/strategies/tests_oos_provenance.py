"""Tests for canonical provenance sealing and end-to-end strict B2 path."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.b2_observations import B2QueryError, load_b2_window
from apps.strategies.models import (
    BacktestResult, Strategy, StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_contract import (
    CURVE_NORMALIZED_INDEX, MULTIPLICITY_APPROVED_776, NUMERIC_D1, OBS_SCHEMA_VERSION,
    PROTOCOL_APPROVED_FOR_B2, PROTOCOL_P2, TRUST_B2,
    build_canonical_oos,
)
from apps.strategies.oos_provenance import (
    ProvenanceError, build_canonical_from_result, seal_backtest_result,
    verify_sealed_result, write_canonical_observations,
)
from apps.strategies.oos_test_helpers import ensure_test_approvals


class SealAndB2EndToEndTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("seal_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="SEAL", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="SEAL/USDT:USDT", exchange=self.account, base_asset="SEAL")
        self.settings = SystemGlobalSettings.get_settings()
        self.now = (dj_timezone.now().replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=1))
        self.cutoff = self.now.replace(minute=0, second=0, microsecond=0)
        self.start = self.cutoff - timedelta(hours=30)

    def _make_result(self, key="seal_strategy"):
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
            # deterministic positive equity path, non-zero variance
            eq = (eq * (Decimal("1.01") if i % 2 == 0 else Decimal("0.995"))).quantize(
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
            "gate_reason": "Research gate пройден",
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

    def _write_observations(self, result):
        return write_canonical_observations(result)

    def test_seal_is_complete_verifiable_and_immutable(self):
        version, result = self._make_result()
        sealed = self._seal(result)
        self.assertIsNotNone(sealed.sealed_at)
        self.assertEqual(sealed.evidence_schema_version, "wf-oos-v2-evidence")
        self.assertEqual(sealed.protocol_version, PROTOCOL_P2)
        self.assertEqual(len(sealed.canonical_oos_hash), 64)
        self.assertEqual(len(sealed.evidence_hash), 64)
        self.assertEqual(len(sealed.manifest_hash), 64)
        self.assertEqual(sealed.data_end, self.cutoff)
        ok, errors = verify_sealed_result(sealed)
        self.assertTrue(ok, errors)
        with self.assertRaises(ProvenanceError):
            self._seal(sealed)  # already sealed

    def test_seal_rejects_missing_evidence_and_incomplete_curve(self):
        version, result = self._make_result()
        result.validation_evidence = {}
        result.save(update_fields=["validation_evidence"])
        with self.assertRaises(ProvenanceError) as cm:
            self._seal(result)
        self.assertEqual(cm.exception.code, "MISSING_RESEARCH_GATE_EVIDENCE")

        version2, result2 = self._make_result("seal_strategy_2")
        # remove a middle curve point -> incomplete
        curve = result2.fold_results[0]["oos_curve"]
        result2.fold_results[0]["oos_curve"] = curve[:10] + curve[11:]
        result2.save(update_fields=["fold_results"])
        with self.assertRaises(ProvenanceError) as cm:
            self._seal(result2)
        self.assertIn(cm.exception.code,
                      ("INCOMPLETE_CANONICAL_COVERAGE", "INCOMPLETE_FOLD"))

    def test_end_to_end_sealed_result_loads_via_strict_b2(self):
        version, result = self._make_result()
        sealed = self._seal(result)
        rep1 = self._write_observations(sealed)
        self.assertEqual(rep1["created"], 30)
        self.assertEqual(rep1["existing"], 0)
        rep2 = self._write_observations(sealed)
        self.assertEqual(rep2["created"], 0)
        self.assertEqual(rep2["existing"], 30)
        window = load_b2_window(
            strategy_version_id=version.pk, pair_id=self.pair.pk,
            period="1h", window_hours=30, allow_research_window=True,
            now_utc=self.now, settings=self.settings,
            approved_protocols={PROTOCOL_P2},
        )
        self.assertEqual(window.window_hours, 30)
        self.assertEqual(len(window.values), 30)
        self.assertEqual(window.timestamps, sorted(window.timestamps))
        self.assertEqual(window.canonical_oos_hash, sealed.canonical_oos_hash)
        self.assertEqual(window.tier, TRUST_B2)
        self.assertEqual(window.timestamps[-1], self.cutoff)

    def test_sealed_result_gate_verification_and_tamper_reject(self):
        from apps.strategies.gate import ResearchGate
        version, result = self._make_result()
        sealed = self._seal(result)
        decision = ResearchGate.evaluate_evidence(sealed, self.settings, now=self.now)
        self.assertTrue(decision.allowed, decision.reason)
        # Directly created sealed row with mismatched evidence hash must fail gate.
        strategy2 = Strategy.objects.create(key="seal_tampered", name="seal_tampered")
        version2 = StrategyVersion.objects.create(
            strategy=strategy2, version_number=1,
            config_snapshot={"timeframe": "1h"}, status="PASSED")
        tampered = BacktestResult.objects.create(
            pair=self.pair, strategy="seal_tampered", version=version2,
            timeframe="1h", status="PASSED", is_oos_positive=True,
            oos_trades=50, oos_net_return_pct=Decimal("3"),
            oos_max_drawdown_pct=Decimal("5"),
            deflated_sharpe=Decimal("0.9682"),
            deflated_sharpe_multiplicity=Decimal("0.9682"),
            deflated_sharpe_trials=776,
            validation_status="PASSED",
            validation_evidence={"gate_passed": True},
            sealed_at=self.now, evidence_schema_version="wf-oos-v2-evidence",
            evidence_hash="0" * 64, canonical_oos_hash="1" * 64,
            manifest_hash="2" * 64,
        )
        decision2 = ResearchGate.evaluate_evidence(tampered, self.settings)
        self.assertFalse(decision2.allowed)
        self.assertIn("Sealed evidence invalid", decision2.reason)

    def test_future_observation_fails_closed(self):
        version, result = self._make_result()
        sealed = self._seal(result)
        self._write_observations(sealed)
        # future observation beyond cutoff must reject the whole query
        StrategyReturnObservation.objects.create(
            strategy_version=version, backtest_result=sealed,
            pair=self.pair, timestamp=self.cutoff + timedelta(hours=2),
            period="1h", net_return=Decimal("0.01"),
            equity_before=Decimal("100"), equity_after=Decimal("101"),
            observation_schema_version=OBS_SCHEMA_VERSION,
            canonical_oos_hash=sealed.canonical_oos_hash,
            fold_curve_hash="d" * 64,
            source_evidence_hash=sealed.evidence_hash,
        )
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(
                strategy_version_id=version.pk, pair_id=self.pair.pk,
                period="1h", window_hours=30, allow_research_window=True,
                now_utc=self.now, settings=self.settings,
                approved_protocols={PROTOCOL_P2},
            )
        self.assertEqual(cm.exception.code, "FUTURE_OBSERVATION")
