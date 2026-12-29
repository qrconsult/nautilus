"""PAPER research-simulation vs launch semantics tests (R-03/§8.2)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import Portfolio, PortfolioMembership
from apps.strategies.oos_contract import (
    CURVE_EXECUTABLE_ACCOUNT, CURVE_NORMALIZED_INDEX,
    PAPER_MODE_LAUNCH, PAPER_MODE_RESEARCH,
    TRUST_PAPER_LAUNCH, TRUST_PAPER_RESEARCH,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.portfolio_paper import (
    PortfolioPaperError, portfolio_paper_snapshot,
)


class PaperSemanticsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("paper_sem", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="PSEM", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True)
        self.pair = TradingPair.objects.create(
            symbol="PSEM/USDT:USDT", exchange=self.account, base_asset="PSEM")
        self.settings = SystemGlobalSettings.get_settings()
        self.now = (dj_timezone.now().replace(minute=0, second=0, microsecond=0)
                    + timedelta(hours=2))
        self.cutoff = self.now
        self.timestamps = [self.cutoff - timedelta(hours=29 - i)
                           for i in range(30)]

    def _portfolio(self, name, *, curve_semantics=CURVE_NORMALIZED_INDEX):
        portfolio = Portfolio.objects.create(
            name=name, const_weight_max=Decimal("0.40"),
            min_strategies=2, max_strategies=3)
        versions = []
        patterns = [
            ([Decimal("0.02"), Decimal("-0.01")] * 15),
            ([Decimal("-0.02"), Decimal("0.01")] * 15),
            ([Decimal("0.01"), Decimal("0.02"), Decimal("-0.01"),
              Decimal("-0.02")] * 7 + [Decimal("0.01"), Decimal("-0.01")]),
        ]
        for idx, returns in enumerate(patterns):
            version, _ = make_sealed_source(
                pair=self.pair, strategy_key=f"{name}_{idx}",
                returns=returns, timestamps=self.timestamps,
                curve_semantics=curve_semantics,
            )
            versions.append(version)
            PortfolioMembership.objects.create(
                portfolio=portfolio, strategy_version=version,
                weight_pct=Decimal("33.33"))
        portfolio.total_allocated_pct = Decimal("99.99")
        portfolio.save(update_fields=["total_allocated_pct"])
        return portfolio

    def test_normalized_index_research_snapshot_is_non_executable(self):
        portfolio = self._portfolio("sem_research")
        snapshot = portfolio_paper_snapshot(
            portfolio, now_utc=self.now, settings=self.settings,
            approved_protocols={"P2_FROZEN_TRAIN_CONTIGUOUS_V2"},
        )
        self.assertEqual(snapshot["tier"], TRUST_PAPER_RESEARCH)
        self.assertEqual(snapshot["paper_mode"], PAPER_MODE_RESEARCH)
        self.assertEqual(snapshot["curve_semantics"], CURVE_NORMALIZED_INDEX)
        self.assertFalse(snapshot["executable"])
        self.assertFalse(snapshot["launch_evidence"])
        self.assertFalse(snapshot["launch_eligible"])
        self.assertFalse(snapshot["full_720"])

    def test_normalized_index_launch_is_rejected(self):
        portfolio = self._portfolio("sem_launch_norm")
        with self.assertRaises(PortfolioPaperError) as cm:
            portfolio_paper_snapshot(
                portfolio, now_utc=self.now, settings=self.settings,
                approved_protocols={"P2_FROZEN_TRAIN_CONTIGUOUS_V2"},
                paper_mode=PAPER_MODE_LAUNCH,
            )
        self.assertIn("EXECUTABLE_CONTINUOUS_ACCOUNT", str(cm.exception))

    def test_executable_account_launch_requires_full_720h(self):
        portfolio = self._portfolio(
            "sem_launch_exec", curve_semantics=CURVE_EXECUTABLE_ACCOUNT)
        with self.assertRaises(PortfolioPaperError) as cm:
            portfolio_paper_snapshot(
                portfolio, now_utc=self.now, settings=self.settings,
                approved_protocols={"P2_FROZEN_TRAIN_CONTIGUOUS_V2"},
                paper_mode=PAPER_MODE_LAUNCH,
            )
        self.assertIn("full 720h", str(cm.exception))
        # Research snapshot with executable account still non-executable.
        snap = portfolio_paper_snapshot(
            portfolio, now_utc=self.now, settings=self.settings,
            approved_protocols={"P2_FROZEN_TRAIN_CONTIGUOUS_V2"},
            paper_mode=PAPER_MODE_RESEARCH,
        )
        self.assertEqual(snap["tier"], TRUST_PAPER_RESEARCH)
        self.assertEqual(snap["curve_semantics"], CURVE_EXECUTABLE_ACCOUNT)
        self.assertFalse(snap["executable"])
        self.assertFalse(snap["launch_evidence"])
        self.assertNotEqual(snap["tier"], TRUST_PAPER_LAUNCH)
