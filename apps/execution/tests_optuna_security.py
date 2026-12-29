"""Security tests for the Optuna optimizer trigger in dashboard_view.

M-02: non-staff users must not be able to activate run_optuna, which calls
StrategyOptimizer.optimize_thresholds and mutates StrategyParams rows
(deactivates old ones, creates a new active row).
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import StrategyParams


class OptunaSecurityTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            username="opt_staff", password="pw", is_staff=True,
        )
        UserTradingProfile.objects.create(
            user=self.staff_user, has_completed_onboarding=True, trading_mode='PAPER',
        )
        self.nonstaff_user = User.objects.create_user(
            username="opt_nonstaff", password="pw", is_staff=False,
        )
        UserTradingProfile.objects.create(
            user=self.nonstaff_user, has_completed_onboarding=True, trading_mode='PAPER',
        )

        self.staff_account = ExchangeAccount.objects.create(
            user=self.staff_user, name="Staff Bybit", exchange_id="bybit",
            balance_usdt=Decimal("4000.00"), is_testnet=True, is_active=True,
        )
        self.staff_pair = TradingPair.objects.create(
            exchange=self.staff_account, symbol="BTC/USDT:USDT", base_asset="BTC",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )

        self.nonstaff_account = ExchangeAccount.objects.create(
            user=self.nonstaff_user, name="Trader Bybit", exchange_id="bybit",
            balance_usdt=Decimal("1500.00"), is_testnet=True, is_active=True,
        )
        self.nonstaff_pair = TradingPair.objects.create(
            exchange=self.nonstaff_account, symbol="ETH/USDT:USDT", base_asset="ETH",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )

    def test_nonstaff_run_optuna_is_rejected(self):
        """Non-staff POST action=run_optuna must NOT call the optimizer
        and must NOT create/deactivate StrategyParams rows."""
        self.client.force_login(self.nonstaff_user)

        # Seed an existing active StrategyParams row to prove it is not deactivated.
        existing = StrategyParams.objects.create(
            pair=self.nonstaff_pair,
            high_funding_threshold=Decimal("0.0003"),
            is_active=True,
        )

        with patch("apps.strategies.optimizer.StrategyOptimizer.optimize_thresholds") as mock_opt:
            response = self.client.post(
                "/overview/",
                data={
                    "action": "run_optuna",
                    "account_id": self.nonstaff_account.id,
                    "symbol": self.nonstaff_pair.symbol,
                    "trials": "20",
                },
            )

        mock_opt.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/overview/?account_id={self.nonstaff_account.id}", response.url)

        # No new StrategyParams rows created, existing row still active.
        self.assertEqual(StrategyParams.objects.filter(pair=self.nonstaff_pair).count(), 1)
        existing.refresh_from_db()
        self.assertTrue(existing.is_active)

        # The error message about staff-only access should be in the messages.
        messages_list = list(response.context["messages"]) if response.context else []
        # Follow the redirect to check messages
        follow_resp = self.client.post(
            "/overview/",
            data={
                "action": "run_optuna",
                "account_id": self.nonstaff_account.id,
                "symbol": self.nonstaff_pair.symbol,
                "trials": "20",
            },
            follow=True,
        )
        msgs = [str(m) for m in follow_resp.context["messages"]]
        self.assertTrue(
            any("staff" in m.lower() or "администратору" in m for m in msgs),
            f"Expected staff-only error message, got: {msgs}",
        )

    def test_staff_run_optuna_calls_optimizer(self):
        """Staff POST action=run_optuna calls the optimizer exactly once
        and preserves the existing redirect behavior."""
        self.client.force_login(self.staff_user)

        mock_result = {
            "best_params": {
                "high_funding_threshold": 0.0005,
                "low_funding_threshold": -0.0002,
                "stop_loss_pct": 0.015,
                "take_profit_pct": 0.045,
            },
            "simulated_trades": 42,
        }

        with patch(
            "apps.strategies.optimizer.StrategyOptimizer.optimize_thresholds",
            return_value=mock_result,
        ) as mock_opt:
            response = self.client.post(
                "/overview/",
                data={
                    "action": "run_optuna",
                    "account_id": self.staff_account.id,
                    "symbol": self.staff_pair.symbol,
                    "trials": "20",
                },
            )

        mock_opt.assert_called_once()
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/overview/?account_id={self.staff_account.id}", response.url)
        self.assertIn(f"symbol={self.staff_pair.symbol}", response.url)

    def test_staff_run_optuna_error_result_preserved(self):
        """Staff POST with optimizer returning an error preserves the
        error redirect behavior."""
        self.client.force_login(self.staff_user)

        mock_result = {"error": "Not enough candles"}

        with patch(
            "apps.strategies.optimizer.StrategyOptimizer.optimize_thresholds",
            return_value=mock_result,
        ) as mock_opt:
            response = self.client.post(
                "/overview/",
                data={
                    "action": "run_optuna",
                    "account_id": self.staff_account.id,
                    "symbol": self.staff_pair.symbol,
                    "trials": "20",
                },
            )

        mock_opt.assert_called_once()
        self.assertEqual(response.status_code, 302)
        self.assertIn(f"/overview/?account_id={self.staff_account.id}", response.url)

    def test_nonstaff_run_optuna_no_symbol_still_rejected(self):
        """Even without a symbol, non-staff is rejected before any processing."""
        self.client.force_login(self.nonstaff_user)

        with patch("apps.strategies.optimizer.StrategyOptimizer.optimize_thresholds") as mock_opt:
            response = self.client.post(
                "/overview/",
                data={
                    "action": "run_optuna",
                    "account_id": self.nonstaff_account.id,
                },
            )

        mock_opt.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(StrategyParams.objects.count(), 0)
