"""Tests for canonical OOS contract, provenance, trust tiers and strict B2 loader."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.b2_observations import (
    B2QueryError, load_b2_window, resolve_b2_scope,
)
from apps.strategies.models import (
    BacktestResult, Strategy, StrategyReturnObservation, StrategyVersion,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.oos_contract import (
    CURVE_EXECUTABLE_ACCOUNT, CURVE_NORMALIZED_INDEX, MULTIPLICITY_APPROVED_776,
    NUMERIC_D1, OBS_SCHEMA_VERSION, OOS_SCHEMA_VERSION,
    PROTOCOL_APPROVED_FOR_B2, PROTOCOL_NOT_ELIGIBLE, PROTOCOL_P1, PROTOCOL_P2,
    TRUST_B2, TRUST_PAPER_LAUNCH, TRUST_PAPER_RESEARCH, TRUST_RESEARCH,
    TRUST_VALIDATED, ContractError, MissingNowUtcError,
    build_canonical_oos, build_gate_settings_snapshot, build_fold_returns,
    canonical_decimal_str, canonical_hash_v2, canonical_json_v2,
    classify_tier, closed_candle_cutoff, compute_evidence_hash,
    compute_experiment_config_hash, compute_fold_curve_hash,
    curve_returns_strict, expected_grid, protocol_b2_eligible,
    validate_canonical_curve, validate_equity_return_v2, validate_fold_curve,
    validate_freshness_v2, validate_timestamps_not_future,
)


class CanonicalContractTests(TestCase):
    def test_canonical_json_and_hash_deterministic(self):
        p1 = {"b": Decimal("1.23000000"), "a": "e\u0301", "z": [1, None, True]}
        p2 = {"z": [1, None, True], "a": "\u00e9", "b": Decimal("1.23000000")}
        self.assertEqual(canonical_json_v2(p1), canonical_json_v2(p2))
        self.assertEqual(canonical_hash_v2("test", p1),
                         canonical_hash_v2("test", p2))
        with self.assertRaises(ContractError):
            canonical_json_v2({"x": 1.5})  # binary float forbidden
        # UUID/datetime canonical formatting
        from uuid import UUID
        out = canonical_json_v2({
            "dt": datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc),
            "id": UUID("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"),
        })
        self.assertIn("2026-01-01T00:00:00.000000Z", out)
        self.assertIn("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", out)

    def test_decimal_boundary_edges(self):
        ok = validate_equity_return_v2(100, 101)
        self.assertTrue(ok.ok)
        self.assertEqual(ok.net_return, Decimal("0.01000000"))
        ok = validate_equity_return_v2(100, 101, Decimal("0.01"))
        self.assertTrue(ok.ok)
        # default: exact equality, no fixed return-scale tolerance
        mismatch = validate_equity_return_v2(100, 101, Decimal("0.01000001"))
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.code, "EQUITY_RETURN_MISMATCH")
        # boundary exact -1/10 fail closed
        self.assertEqual(validate_equity_return_v2(100, 1200).code,
                         "RETURN_OUT_OF_RANGE")
        self.assertEqual(validate_equity_return_v2(100, 0).code,
                         "NON_POSITIVE_EQUITY")
        # huge finite values must be structured error, not uncaught InvalidOperation
        huge = validate_equity_return_v2(Decimal("1e1000000"), Decimal("2e1000000"))
        self.assertFalse(huge.ok)
        self.assertIn(huge.code, ("DECIMAL_OUT_OF_RANGE",
                                  "DECIMAL_INVALID_OR_QUANTIZE_ERROR"))
        # NaN/Inf/bool/str
        for bad in (float("nan"), float("inf"), Decimal("NaN"),
                    Decimal("Infinity"), True, "100"):
            self.assertFalse(validate_equity_return_v2(bad, 100).ok)
        self.assertEqual(canonical_decimal_str(Decimal("-0.0000000001")),
                         "0.00000000")
        ok = validate_equity_return_v2(Decimal("1000000000"),
                                       Decimal("1000000001"))
        self.assertTrue(ok.ok)

    def test_fold_coverage_contract(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        points = [(t0 + timedelta(hours=i), Decimal("100") + i)
                  for i in range(3)]
        ok = validate_fold_curve(t0, t0 + timedelta(hours=3), points)
        self.assertEqual(ok.status, "COMPLETE", ok.reasons)
        self.assertEqual(ok.expected_bars, 3)
        # leading gap
        bad = validate_fold_curve(t0, t0 + timedelta(hours=3), points[1:])
        self.assertEqual(bad.status, "INCOMPLETE")
        self.assertIn("LEADING_GAP", bad.reasons)
        # trailing gap
        bad = validate_fold_curve(t0, t0 + timedelta(hours=4), points)
        self.assertIn("TRAILING_GAP", bad.reasons)
        # internal gap
        bad = validate_fold_curve(t0, t0 + timedelta(hours=3),
                                  [points[0], points[2]])
        self.assertIn("INTERNAL_GAP", bad.reasons)
        # out-of-window (IS point)
        bad = validate_fold_curve(t0, t0 + timedelta(hours=3),
                                  [(t0 - timedelta(hours=1), 100)] + points)
        self.assertIn("OUT_OF_WINDOW", bad.reasons)
        # duplicate
        bad = validate_fold_curve(t0, t0 + timedelta(hours=3),
                                  [points[0], points[0], points[1]])
        self.assertIn("DUPLICATE_TIMESTAMP", bad.reasons)

    def test_canonical_curve_contiguous_and_gap_aware(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fold = {
            "test_start": t0, "test_end": t0 + timedelta(hours=3),
            "points": [(t0 + timedelta(hours=i), Decimal("100") + i)
                       for i in range(3)],
        }
        res = build_canonical_oos([fold], initial_equity=100)
        self.assertEqual(res.coverage_status, "COMPLETE")
        self.assertTrue(res.gate_eligible)
        self.assertEqual(len(res.canonical_returns), 3)
        self.assertEqual(len(res.canonical_curve), 4)  # boundary + 3 bars
        # boundary equity = initial_equity; first return preserves first bar
        self.assertEqual(res.canonical_curve[0][1], Decimal("100.00000000"))
        self.assertEqual(res.canonical_returns[0][1], Decimal("0.00000000"))
        # curve_returns_strict rejects any gap
        with self.assertRaises(ContractError):
            curve_returns_strict([
                (t0, Decimal("100")),
                (t0 + timedelta(hours=1), Decimal("101")),
                (t0 + timedelta(hours=3), Decimal("102")),
            ])
        # gap between folds -> segmented research, no cross-gap returns/gate
        fold2 = {
            "test_start": t0 + timedelta(hours=5),
            "test_end": t0 + timedelta(hours=6),
            "points": [(t0 + timedelta(hours=5), Decimal("105"))],
        }
        res2 = build_canonical_oos([fold, fold2], initial_equity=100)
        self.assertEqual(res2.coverage_status, "SEGMENTED")
        self.assertFalse(res2.gate_eligible)
        self.assertEqual(len(res2.segments), 2)
        self.assertIsNone(res2.canonical_curve)
        # incomplete fold -> no trusted canonical result
        bad_fold = {
            "test_start": t0, "test_end": t0 + timedelta(hours=3),
            "points": [(t0, Decimal("100")), (t0 + timedelta(hours=2), Decimal("102"))],
        }
        res3 = build_canonical_oos([bad_fold], initial_equity=100)
        self.assertNotEqual(res3.coverage_status, "COMPLETE")
        self.assertFalse(res3.gate_eligible)

    def test_provenance_hash_helpers(self):
        h = compute_experiment_config_hash({"strategy": "x", "timeframe": "1h"})
        self.assertEqual(len(h), 64)
        self.assertEqual(h, compute_experiment_config_hash(
            {"timeframe": "1h", "strategy": "x"}))
        ev = {"schema_version": "wf-oos-v2-evidence", "x": 1}
        self.assertEqual(compute_evidence_hash(ev), compute_evidence_hash(
            {"x": 1, "schema_version": "wf-oos-v2-evidence"}))
        snap = build_gate_settings_snapshot(None)
        self.assertEqual(snap, {})
        gs = SystemGlobalSettings.get_settings()
        snap = build_gate_settings_snapshot(gs)
        self.assertIn("min_deflated_sharpe", snap)
        self.assertEqual(snap["min_deflated_sharpe"], "0.9500")

    def test_freshness_future_and_protocol_eligibility(self):
        now = datetime(2026, 12, 27, 18, 26, tzinfo=timezone.utc)
        cutoff = closed_candle_cutoff(now)
        self.assertEqual(cutoff, datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc))
        ok, code = validate_freshness_v2(cutoff, now, 180)
        self.assertTrue(ok, code)
        # future data end beyond closed cutoff rejected
        ok, code = validate_freshness_v2(now, now, 180)
        self.assertFalse(ok)
        self.assertEqual(code, "FUTURE_DATA")
        ok, code = validate_freshness_v2(now + timedelta(hours=1), now, 180)
        self.assertFalse(ok)
        self.assertEqual(code, "FUTURE_DATA")
        # stale
        ok, code = validate_freshness_v2(now - timedelta(days=181), now, 180)
        self.assertFalse(ok)
        self.assertEqual(code, "STALE_DATA")
        with self.assertRaises(MissingNowUtcError):
            validate_freshness_v2(cutoff, None, 180)
        # future observation timestamps rejected
        ok, code = validate_timestamps_not_future([now + timedelta(hours=1)], now)
        self.assertFalse(ok)
        self.assertEqual(code, "FUTURE_OBSERVATION")
        # protocol: P1 default fail-closed; P2 approved allowed
        self.assertFalse(protocol_b2_eligible(
            PROTOCOL_P1, PROTOCOL_APPROVED_FOR_B2, MULTIPLICITY_APPROVED_776,
            approved_protocols={PROTOCOL_P2})[0])
        self.assertFalse(protocol_b2_eligible(
            PROTOCOL_P1, PROTOCOL_APPROVED_FOR_B2, MULTIPLICITY_APPROVED_776)[0])
        self.assertTrue(protocol_b2_eligible(
            PROTOCOL_P2, PROTOCOL_APPROVED_FOR_B2, MULTIPLICITY_APPROVED_776,
            approved_protocols={PROTOCOL_P2})[0])
        self.assertFalse(protocol_b2_eligible(
            PROTOCOL_P2, PROTOCOL_APPROVED_FOR_B2, "PENDING_MATH_APPROVAL",
            approved_protocols={PROTOCOL_P2})[0])

    def test_tier_precedence_and_paper_semantics(self):
        now = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
        data_end = now - timedelta(hours=1)
        common = dict(
            integrity_ok=True, legacy_or_quarantined=False,
            canonical_complete=True, sealed_evidence_valid=True,
            gate_passed=True, version_passed_or_active=True,
            protocol_version=PROTOCOL_P2,
            protocol_eligibility_status=PROTOCOL_APPROVED_FOR_B2,
            multiplicity_approval_status=MULTIPLICITY_APPROVED_776,
            numeric_contract=NUMERIC_D1,
            numeric_contract_approval_status="APPROVED",
            curve_semantics=CURVE_NORMALIZED_INDEX,
            data_end=data_end, now_utc=now, max_age_days=180,
            approved_protocols={PROTOCOL_P2},
        )
        self.assertEqual(classify_tier(**common)[0], TRUST_B2)
        # legacy/quarantine always RESEARCH_ARTIFACT_ONLY
        self.assertEqual(classify_tier(**{**common, "legacy_or_quarantined": True})[0],
                         TRUST_RESEARCH)
        # P1 never B2/PAPER even with gate passed
        self.assertEqual(classify_tier(**{**common, "protocol_version": PROTOCOL_P1})[0],
                         TRUST_VALIDATED)
        # future data downgraded
        self.assertEqual(classify_tier(**{**common,
                                          "data_end": now + timedelta(hours=1)})[0],
                         TRUST_VALIDATED)
        # numeric approval missing -> validated only
        self.assertEqual(classify_tier(**{**common,
                                          "numeric_contract_approval_status": "PENDING"})[0],
                         TRUST_VALIDATED)
        # normalized index only non-executable PAPER research simulation
        self.assertEqual(classify_tier(**{**common, "paper_mode": "RESEARCH_ONLY",
                                          "window_contiguous_720": True})[0],
                         TRUST_PAPER_RESEARCH)
        self.assertEqual(classify_tier(**{**common, "paper_mode": "LAUNCH",
                                          "window_contiguous_720": True,
                                          "portfolio_ready": True})[0],
                         TRUST_VALIDATED)
        # executable account may be launch eligible
        self.assertEqual(classify_tier(**{**common,
                                          "curve_semantics": CURVE_EXECUTABLE_ACCOUNT,
                                          "paper_mode": "LAUNCH",
                                          "window_contiguous_720": True,
                                          "portfolio_ready": True})[0],
                         TRUST_PAPER_LAUNCH)


class B2LoaderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("b2c_user", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="B2C", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="B2C/USDT:USDT", exchange=self.account, base_asset="B2C")
        self.settings = SystemGlobalSettings.get_settings()
        self.now = (dj_timezone.now().replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=2))
        self.cutoff = self.now.replace(minute=0, second=0, microsecond=0)
        self.returns = [Decimal("0.01") if i % 2 == 0 else Decimal("-0.005")
                        for i in range(30)]
        self.version, self.result = make_sealed_source(
            pair=self.pair, strategy_key="b2c_main",
            returns=self.returns, end_ts=self.cutoff,
        )

    def test_loader_valid_short_window_contract(self):
        win = load_b2_window(
            strategy_version_id=self.version.pk, pair_id=self.pair.pk,
            period="1h", window_hours=30, allow_research_window=True,
            now_utc=self.now, settings=self.settings,
            approved_protocols={PROTOCOL_P2},
        )
        self.assertEqual(win.window_hours, 30)
        self.assertFalse(win.full_720)
        self.assertEqual(len(win.values), 30)
        self.assertEqual(win.timestamps[-1], self.cutoff)
        self.assertEqual(win.source_result_id, self.result.pk)
        self.assertEqual(win.tier, TRUST_B2)
        self.assertEqual(win.timestamps, sorted(win.timestamps))
        # auto default mode also yields actual contiguous window
        auto = load_b2_window(
            strategy_version_id=self.version.pk, pair_id=self.pair.pk,
            period="1h", now_utc=self.now, settings=self.settings,
            approved_protocols={PROTOCOL_P2},
        )
        self.assertEqual(auto.window_hours, 30)
        self.assertFalse(auto.full_720)

    def test_loader_pair_period_required_and_gap_reject(self):
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=self.version.pk, pair_id=None,
                           window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertEqual(cm.exception.code, "PAIR_ID_REQUIRED")
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=self.version.pk, pair_id=self.pair.pk,
                           period="4h", window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertEqual(cm.exception.code, "UNSUPPORTED_PERIOD")
        # Explicit 720h request against short contiguous history fails closed.
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=self.version.pk, pair_id=self.pair.pk,
                           window_hours=720, now_utc=self.now,
                           settings=self.settings, approved_protocols={PROTOCOL_P2})
        self.assertEqual(cm.exception.code, "INCOMPLETE_720_WINDOW")
        # 29 hourly rows < MIN 30 fails closed (no row-count/zero-fill).
        vg, _rg = make_sealed_source(
            pair=self.pair, strategy_key="b2c_gap",
            returns=self.returns[:29], end_ts=self.cutoff,
        )
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=vg.pk, pair_id=self.pair.pk,
                           window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertIn(cm.exception.code, (
            "INSUFFICIENT_WINDOW", "INCOMPLETE_WINDOW", "INVALID_WINDOW"))

    def test_loader_rejects_future_missing_now_p1_and_legacy(self):
        with self.assertRaises(MissingNowUtcError):
            load_b2_window(strategy_version_id=self.version.pk, pair_id=self.pair.pk,
                           window_hours=30, allow_research_window=True,
                           now_utc=None, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        # end_ts in future
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(
                strategy_version_id=self.version.pk, pair_id=self.pair.pk,
                window_hours=30, allow_research_window=True,
                end_ts=self.cutoff + timedelta(hours=1), now_utc=self.now,
                settings=self.settings, approved_protocols={PROTOCOL_P2})
        self.assertIn(cm.exception.code, ("END_TS_IN_FUTURE", "INCOMPLETE_WINDOW"))
        # P1 result fail-closed even with sealed gate_passed=True
        v1, _r1 = make_sealed_source(
            pair=self.pair, strategy_key="b2c_p1",
            returns=self.returns, end_ts=self.cutoff,
            protocol_version=PROTOCOL_P1,
        )
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=v1.pk, pair_id=self.pair.pk,
                           window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertEqual(cm.exception.code, PROTOCOL_NOT_ELIGIBLE)
        # legacy observation/quarantine (no obs-v2) rejected by loader
        vl, rl = make_sealed_source(
            pair=self.pair, strategy_key="b2c_legacy", returns=[],
            end_ts=self.cutoff, seal=False,
        )
        StrategyReturnObservation.objects.create(
            strategy_version=vl, backtest_result=rl, pair=self.pair,
            timestamp=self.cutoff, period="1h",
            net_return=Decimal("0.01"), equity_before=Decimal("100"),
            equity_after=Decimal("101"),
        )
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=vl.pk, pair_id=self.pair.pk,
                           window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertEqual(cm.exception.code, "NO_VALIDATED_OBSERVATIONS")
        # unsealed source cannot create obs-v2 rows (DB guard fail-closed)
        vague, r_unsealed = make_sealed_source(
            pair=self.pair, strategy_key="b2c_unsealed", returns=[],
            end_ts=self.cutoff, seal=False,
        )
        from django.db import DatabaseError, transaction
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                StrategyReturnObservation.objects.create(
                    strategy_version=vague, backtest_result=r_unsealed, pair=self.pair,
                    timestamp=self.cutoff, period="1h", net_return=Decimal("0.01"),
                    equity_before=Decimal("100"), equity_after=Decimal("101"),
                    observation_schema_version=OBS_SCHEMA_VERSION,
                    canonical_oos_hash="a" * 64,
                    fold_curve_hash="d" * 64,
                    source_evidence_hash="b" * 64,
                )
        with self.assertRaises(B2QueryError) as cm:
            load_b2_window(strategy_version_id=vague.pk, pair_id=self.pair.pk,
                           window_hours=30, allow_research_window=True,
                           now_utc=self.now, settings=self.settings,
                           approved_protocols={PROTOCOL_P2})
        self.assertIn(cm.exception.code, (
            "LEGACY_OR_UNSEALED_SOURCE", "NO_VALIDATED_OBSERVATIONS"))

    def test_resolve_scope_single_and_ambiguous_pair(self):
        scope = resolve_b2_scope(self.version.pk, pair_id=None)
        self.assertEqual(scope.pair_id, self.pair.pk)
        self.assertEqual(scope.period, "1h")
        self.assertEqual(scope.source_result_id, self.result.pk)
        other_pair = TradingPair.objects.create(
            symbol="B2C2/USDT:USDT", exchange=self.account, base_asset="B2C2")
        make_sealed_source(
            pair=other_pair, strategy_key="b2c_main",
            version=self.version, returns=self.returns, end_ts=self.cutoff,
        )
        with self.assertRaises(B2QueryError) as cm:
            resolve_b2_scope(self.version.pk, pair_id=None)
        self.assertEqual(cm.exception.code, "PAIR_ID_AMBIGUOUS")
