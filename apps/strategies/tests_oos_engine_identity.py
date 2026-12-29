"""Block A A3 disposable tests: OOS engine identity binding.

No production DB/network/runtime access. Tests use Django TestCase with a
disposable test database only.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.strategies.backtest import BacktestEngine
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult
from apps.strategies.oos_contract import EVIDENCE_SCHEMA_VERSION, PROTOCOL_P2
from apps.strategies.oos_provenance import verify_sealed_result
from apps.strategies.oos_test_helpers import make_sealed_source


class OOSEngineIdentityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("engine-id", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="EngineID", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol="ENGID/USDT", exchange=self.account,
            base_asset="ENGID", quote_asset="USDT",
        )
        self.now = timezone.now().replace(microsecond=0)
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.require_research_approval = True
        self.settings.min_oos_trades = 3
        self.settings.max_oos_drawdown_pct = Decimal("25")
        self.settings.min_deflated_sharpe = Decimal("0.9500")
        self.settings.research_max_age_days = 180
        self.settings.save()
        self.oos_engine = "wf-oos-v2-p2"

    def _seed_bars(self, count=220):
        start = self.now.replace(minute=0, second=0) - timedelta(hours=300)
        for i in range(count):
            price = Decimal("100") + Decimal(i % 20)
            Candle.objects.create(
                pair=self.pair, timeframe="1h",
                timestamp=start + timedelta(hours=i),
                open=price, high=price + 1, low=price - 1,
                close=price + Decimal("0.5"), volume=Decimal("1000"),
            )

    def _unsealed_result(self, **overrides):
        defaults = dict(
            pair=self.pair,
            strategy="engine_identity_strategy",
            timeframe="1h",
            engine_version="wf-v1",
            status="PASSED",
            data_end=self.now,
            oos_net_return_pct=Decimal("5"),
            oos_max_drawdown_pct=Decimal("5"),
            oos_trades=10,
            deflated_sharpe=Decimal("0.9900"),
            deflated_sharpe_multiplicity=Decimal("0.9900"),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            is_oos_positive=True,
        )
        defaults.update(overrides)
        return BacktestResult.objects.create(**defaults)

    def test_legacy_walk_forward_keeps_wf_v1_and_canonical_v2_stamps_explicit_identity(self):
        self.assertEqual(BacktestEngine.ENGINE_VERSION, "wf-v1")
        self.assertEqual(BacktestEngine.OOS_ENGINE_VERSION, self.oos_engine)
        self.assertEqual(ResearchGate.ENGINE_VERSION, "wf-v1")
        self.assertEqual(
            ResearchGate.OOS_V2_P2_ENGINE_VERSION, self.oos_engine,
        )
        self._seed_bars()
        grid = BacktestEngine._default_grid(
            "volatility_squeeze", has_oi=False,
        )[:1]
        v2 = BacktestEngine.run_walk_forward_v2(
            self.pair, strategy="volatility_squeeze", timeframe="1h",
            train_days=3, grid=grid, min_test_bars=10,
        )
        self.assertEqual(v2.engine_version, self.oos_engine)
        legacy = BacktestEngine.run_walk_forward(
            self.pair, strategy="volatility_squeeze", timeframe="1h",
            train_days=3, test_days=1, step_days=1,
            min_train_bars=50, min_test_bars=10, grid=grid, persist=True,
        )
        self.assertIsInstance(legacy, BacktestResult)
        self.assertEqual(legacy.engine_version, "wf-v1")
        self.assertNotEqual(v2.engine_version, legacy.engine_version)

    def test_sealing_preserves_canonical_engine_version_and_p2_evidence_schema(self):
        _version, sealed = make_sealed_source(
            pair=self.pair,
            strategy_key="engine_seal",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
            result_kwargs={"engine_version": self.oos_engine},
        )
        self.assertEqual(sealed.engine_version, self.oos_engine)
        self.assertEqual(sealed.protocol_version, PROTOCOL_P2)
        self.assertEqual(sealed.evidence_schema_version, EVIDENCE_SCHEMA_VERSION)
        self.assertEqual(len(sealed.canonical_oos_hash), 64)
        self.assertEqual(len(sealed.evidence_hash), 64)
        ok, errors = verify_sealed_result(sealed)
        self.assertTrue(ok, errors)
        decision = ResearchGate.evaluate_evidence(
            sealed, self.settings, now=timezone.now(),
        )
        self.assertTrue(decision.allowed, decision.reason)

    def test_gate_accepts_only_documented_engine_identity_combinations(self):
        self.assertEqual(
            ResearchGate.ENGINE_IDENTITY_MAP[
                ("wf-v1", "", "")
            ],
            "LEGACY_UNSEALED_WF_V1",
        )
        self.assertEqual(
            ResearchGate.ENGINE_IDENTITY_MAP[
                (self.oos_engine, PROTOCOL_P2, EVIDENCE_SCHEMA_VERSION)
            ],
            "OOS_V2_P2_CANONICAL",
        )
        self.assertEqual(
            ResearchGate.ENGINE_IDENTITY_MAP[
                ("wf-v1", PROTOCOL_P2, EVIDENCE_SCHEMA_VERSION)
            ],
            "OOS_V2_P2_LEGACY_STAMP_COMPAT",
        )
        sealed_at = timezone.now()
        valid_cases = [
            SimpleNamespace(
                sealed_at=None, evidence_schema_version="",
                engine_version="wf-v1", protocol_version="",
            ),
            SimpleNamespace(
                sealed_at=sealed_at,
                evidence_schema_version=EVIDENCE_SCHEMA_VERSION,
                engine_version=self.oos_engine,
                protocol_version=PROTOCOL_P2,
            ),
            SimpleNamespace(
                sealed_at=sealed_at,
                evidence_schema_version=EVIDENCE_SCHEMA_VERSION,
                engine_version="wf-v1",
                protocol_version=PROTOCOL_P2,
            ),
        ]
        for case in valid_cases:
            self.assertIsNone(
                ResearchGate.engine_identity_error(case),
                vars(case),
            )

        legacy = self._unsealed_result()
        allowed = ResearchGate.evaluate_result(
            legacy, self.settings, now=timezone.now(),
        )
        self.assertTrue(allowed.allowed, allowed.reason)

        _v, compat = make_sealed_source(
            pair=self.pair,
            strategy_key="engine_compat_gate",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
        )
        compat_decision = ResearchGate.evaluate_evidence(
            compat, self.settings, now=timezone.now(),
        )
        self.assertTrue(compat_decision.allowed, compat_decision.reason)

        _v2, canonical = make_sealed_source(
            pair=self.pair,
            strategy_key="engine_canonical_gate",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
            result_kwargs={"engine_version": self.oos_engine},
        )
        canonical_decision = ResearchGate.evaluate_evidence(
            canonical, self.settings, now=timezone.now(),
        )
        self.assertTrue(canonical_decision.allowed, canonical_decision.reason)

    def test_gate_rejects_unknown_mismatched_and_unsealed_canonical_identities(self):
        invalid_cases = [
            SimpleNamespace(
                sealed_at=None, evidence_schema_version="",
                engine_version=self.oos_engine, protocol_version="",
            ),
            SimpleNamespace(
                sealed_at=None, evidence_schema_version="",
                engine_version="wf-unknown", protocol_version="",
            ),
            SimpleNamespace(
                sealed_at=None,
                evidence_schema_version=EVIDENCE_SCHEMA_VERSION,
                engine_version="wf-v1", protocol_version=PROTOCOL_P2,
            ),
            SimpleNamespace(
                sealed_at=timezone.now(),
                evidence_schema_version=EVIDENCE_SCHEMA_VERSION,
                engine_version=self.oos_engine,
                protocol_version="P1_ROLLING_ADAPTIVE",
            ),
            SimpleNamespace(
                sealed_at=timezone.now(),
                evidence_schema_version="wf-oos-v1-evidence",
                engine_version=self.oos_engine,
                protocol_version=PROTOCOL_P2,
            ),
            SimpleNamespace(
                sealed_at=timezone.now(),
                evidence_schema_version=EVIDENCE_SCHEMA_VERSION,
                engine_version="wf-unknown",
                protocol_version=PROTOCOL_P2,
            ),
        ]
        for case in invalid_cases:
            error = ResearchGate.engine_identity_error(case)
            self.assertIsNotNone(error, vars(case))
            self.assertIn("engine identity", error.lower())

        unsealed_canonical = self._unsealed_result(
            strategy="canonical_unsealed",
            engine_version=self.oos_engine,
        )
        decision = ResearchGate.evaluate_result(
            unsealed_canonical, self.settings, now=timezone.now(),
        )
        self.assertFalse(decision.allowed)
        self.assertIn("engine identity", decision.reason.lower())
        self.assertIn("sealed", decision.reason.lower())

        unsealed_unknown = self._unsealed_result(
            strategy="unknown_engine",
            engine_version="wf-unknown",
        )
        unknown_decision = ResearchGate.evaluate_result(
            unsealed_unknown, self.settings, now=timezone.now(),
        )
        self.assertFalse(unknown_decision.allowed)
        self.assertIn("engine identity", unknown_decision.reason.lower())

        _version, sealed_canonical = make_sealed_source(
            pair=self.pair,
            strategy_key="engine_mismatch_tamper",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
            result_kwargs={"engine_version": self.oos_engine},
        )
        sealed_canonical.protocol_version = "P1_ROLLING_ADAPTIVE"
        mismatch = ResearchGate.evaluate_evidence(
            sealed_canonical, self.settings, now=timezone.now(),
        )
        self.assertFalse(mismatch.allowed)
