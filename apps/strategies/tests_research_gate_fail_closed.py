"""Block A A2 disposable tests: ResearchGate fail-closed admin override.

No production DB/network/runtime access. Tests use Django TestCase with a
disposable test database only.
"""
from copy import copy
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult
from apps.strategies.oos_test_helpers import make_sealed_source


class ResearchGateFailClosedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("gate-fc", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="GateFC", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol="GATEFC/USDT:USDT", exchange=self.account,
            base_asset="GATEFC", quote_asset="USDT",
        )
        self.now = timezone.now().replace(microsecond=0)
        self.settings = SystemGlobalSettings.get_settings()
        self.settings.require_research_approval = True
        self.settings.min_oos_trades = 3
        self.settings.max_oos_drawdown_pct = Decimal("25")
        self.settings.min_deflated_sharpe = Decimal("0.9500")
        self.settings.research_max_age_days = 180
        self.settings.save()

    def _result(self, **overrides):
        defaults = dict(
            pair=self.pair,
            strategy="funding_squeeze",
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

    def test_disabled_admin_override_evaluate_is_fail_closed(self):
        self._result()
        self.settings.require_research_approval = False
        self.settings.save(update_fields=["require_research_approval"])
        single = ResearchGate.evaluate(
            self.pair, self.settings, strategy="funding_squeeze",
        )
        self.assertFalse(single.allowed)
        self.assertIn("fail-closed", single.reason.lower())
        all_mode = ResearchGate.evaluate(
            self.pair, self.settings, strategy="all",
        )
        self.assertFalse(all_mode.allowed)
        self.assertIn("fail-closed", all_mode.reason.lower())

    def test_disabled_admin_override_evaluate_result_fail_closed_preserves_result(self):
        result = self._result()
        self.settings.require_research_approval = False
        self.settings.save(update_fields=["require_research_approval"])
        decision = ResearchGate.evaluate_result(result, self.settings)
        self.assertFalse(decision.allowed)
        self.assertIs(decision.result, result)
        self.assertIn("fail-closed", decision.reason.lower())
        self.assertFalse(decision.allowed and result.approved_for_live)

    def test_evaluate_evidence_stays_independent_diagnostic_when_gate_disabled(self):
        result = self._result()
        self.settings.require_research_approval = False
        self.settings.save(update_fields=["require_research_approval"])
        evidence = ResearchGate.evaluate_evidence(
            result, self.settings, now=timezone.now(),
        )
        self.assertTrue(evidence.allowed, evidence.reason)
        self.assertFalse(
            ResearchGate.evaluate_result(result, self.settings).allowed
        )
        stale = self._result(
            strategy="mean_reversion",
            data_end=self.now - timedelta(days=365),
        )
        stale_evidence = ResearchGate.evaluate_evidence(
            stale, self.settings, now=timezone.now(),
        )
        self.assertFalse(stale_evidence.allowed)

    def test_enabled_gate_preserves_fresh_positive_and_blocks_stale_or_dsr(self):
        result = self._result()
        allowed = ResearchGate.evaluate_result(
            result, self.settings, now=timezone.now(),
        )
        self.assertTrue(allowed.allowed, allowed.reason)

        result.data_end = self.now - timedelta(days=365)
        result.save(update_fields=["data_end"])
        stale = ResearchGate.evaluate_result(
            result, self.settings, now=timezone.now(),
        )
        self.assertFalse(stale.allowed)
        self.assertIn("устарел", stale.reason.lower())

        missing_dsr = self._result(
            strategy="moderate_trend",
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
        )
        blocked = ResearchGate.evaluate_result(
            missing_dsr, self.settings, now=timezone.now(),
        )
        self.assertFalse(blocked.allowed)
        self.assertIn("dsr", blocked.reason.lower())

    def test_sealed_evidence_regression_and_tamper_fail_closed(self):
        _version, sealed = make_sealed_source(
            pair=self.pair,
            strategy_key="gate_fc_sealed",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
        )
        allowed = ResearchGate.evaluate_evidence(
            sealed, self.settings, now=timezone.now(),
        )
        self.assertTrue(allowed.allowed, allowed.reason)
        tampered = copy(sealed)
        tampered.evidence_hash = "0" * 64
        blocked = ResearchGate.evaluate_evidence(
            tampered, self.settings, now=timezone.now(),
        )
        self.assertFalse(blocked.allowed)
        self.assertIn("sealed evidence invalid", blocked.reason.lower())

    def test_disabled_override_blocks_even_sealed_passing_result(self):
        _version, sealed = make_sealed_source(
            pair=self.pair,
            strategy_key="gate_fc_sealed_disabled",
            returns=[Decimal("0.01")] * 4,
            end_ts=self.now - timedelta(hours=1),
            settings=self.settings,
            write_observations=False,
        )
        self.settings.require_research_approval = False
        self.settings.save(update_fields=["require_research_approval"])
        decision = ResearchGate.evaluate_result(sealed, self.settings)
        self.assertFalse(decision.allowed)
        self.assertIs(decision.result, sealed)
        self.assertIn("fail-closed", decision.reason.lower())
