"""Tests for Stage 3 SPA-1 read-only shell and API envelope."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve, reverse

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.core.spa_shell import SPA_CONTRACT_VERSION, SPA_MODES
from apps.exchanges.models import ExchangeAccount, TradingPair


class SpaShellAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "spa_staff", password="x", is_staff=True,
        )
        self.user = User.objects.create_user("spa_user", password="x")

    def test_anonymous_redirects_to_login(self):
        for path in (
            "/app/",
            "/api/spa/bootstrap/",
            "/api/spa/mode/market/",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login/", response["Location"])

    def test_non_get_methods_rejected_with_405(self):
        self.client.force_login(self.staff)
        paths = (
            "/app/",
            "/app/market/",
            "/api/spa/bootstrap/",
            "/api/spa/mode/market/",
        )
        for path in paths:
            for method in ("post", "put", "delete"):
                with self.subTest(path=path, method=method):
                    response = getattr(self.client, method)(path)
                    self.assertEqual(response.status_code, 405)

    def test_shell_views_all_modes_and_invalid_404(self):
        self.client.force_login(self.user)
        home = self.client.get("/app/")
        self.assertEqual(home.status_code, 200)
        self.assertTemplateUsed(home, "spa_shell.html")
        self.assertContains(home, 'id="spaConfig"')
        self.assertContains(home, 'id="spaContentRoot"')
        for mode in SPA_MODES:
            with self.subTest(mode=mode):
                response = self.client.get("/app/%s/" % mode)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["initial_mode"], mode)
                self.assertContains(response, 'data-spa-mode="%s"' % mode)
        invalid = self.client.get("/app/invalid/")
        self.assertEqual(invalid.status_code, 404)

    def test_url_names_resolve(self):
        self.assertEqual(reverse("spa_shell"), "/app/")
        self.assertEqual(reverse("spa_shell_mode", args=["desk"]), "/app/desk/")
        self.assertEqual(reverse("api_spa_bootstrap"), "/api/spa/bootstrap/")
        self.assertEqual(
            reverse("api_spa_mode_data", args=["market"]),
            "/api/spa/mode/market/",
        )
        self.assertEqual(resolve("/app/system/").url_name, "spa_shell_mode")


class SpaShellApiTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "spa_api_staff", password="x", is_staff=True,
        )
        self.other = User.objects.create_user("spa_api_other", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA Staff Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.other_account = ExchangeAccount.objects.create(
            user=self.other,
            name="SPA Other Secret Account",
            exchange_id="binance",
            balance_usdt=Decimal("500"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()

    def _assert_envelope(self, response, *, expected_ok=True):
        self.assertEqual(response["Content-Type"].split(";")[0], "application/json")
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertIn("data", payload)
        meta = payload["meta"]
        for key in (
            "contract_version", "system_state", "ranking_is_current",
            "data_state", "signal_state", "evaluation_time", "reasons",
        ):
            self.assertIn(key, meta)
        self.assertEqual(meta["contract_version"], SPA_CONTRACT_VERSION)
        self.assertIsInstance(meta["system_state"], str)
        self.assertIsInstance(meta["ranking_is_current"], bool)
        self.assertIsInstance(meta["data_state"], str)
        self.assertIsInstance(meta["signal_state"], str)
        self.assertTrue(meta["evaluation_time"])
        self.assertIsInstance(meta["reasons"], list)
        body = response.content.decode("utf-8")
        for forbidden in (
            "api_key", "api_secret", "api_password", "telegram_bot_token",
        ):
            self.assertNotIn(forbidden, body)
        return payload

    def test_bootstrap_and_mode_api_envelopes_account_scope_and_invalid_mode(self):
        self.client.force_login(self.staff)
        boot = self.client.get("/api/spa/bootstrap/")
        self.assertEqual(boot.status_code, 200)
        payload = self._assert_envelope(boot)
        data = payload["data"]
        self.assertEqual(data["initial_mode"], "market")
        self.assertEqual(
            [mode["id"] for mode in data["modes"]], list(SPA_MODES),
        )
        self.assertEqual(data["account_id"], self.account.id)
        self.assertEqual(
            [acc["id"] for acc in data["accounts"]], [self.account.id],
        )
        self.assertNotIn("SPA Other Secret Account", boot.content.decode("utf-8"))
        self.assertIn("mode_summary", data)
        self.assertIn("is_staff", data)
        self.assertTrue(data["is_staff"])

        # Foreign account_id is ignored; only owned accounts may be selected.
        foreign = self.client.get(
            "/api/spa/bootstrap/?account_id=%d" % self.other_account.id,
        )
        self.assertEqual(foreign.status_code, 200)
        foreign_payload = self._assert_envelope(foreign)
        self.assertEqual(foreign_payload["data"]["account_id"], self.account.id)
        self.assertNotIn(
            "SPA Other Secret Account", foreign.content.decode("utf-8"),
        )

        bad_boot = self.client.get("/api/spa/bootstrap/?mode=invalid")
        self.assertEqual(bad_boot.status_code, 400)
        self._assert_envelope(bad_boot, expected_ok=False)

        for mode in SPA_MODES:
            with self.subTest(mode=mode):
                response = self.client.get("/api/spa/mode/%s/" % mode)
                self.assertEqual(response.status_code, 200)
                mode_payload = self._assert_envelope(response)
                mode_data = mode_payload["data"]
                self.assertEqual(mode_data["mode"], mode)
                self.assertEqual(mode_data["account"]["id"], self.account.id)
                self.assertIn("pairs", mode_data)
                self.assertIn("open_positions", mode_data)
                self.assertIn("closed_positions", mode_data)
                self.assertIn("pending_proposals", mode_data)
                self.assertIn("portfolio_count", mode_data)
                self.assertIn("lab_jobs", mode_data)
                self.assertIn("execution", mode_data)
                self.assertIn("research_gate", mode_data)
                self.assertTrue(mode_data["read_only"])
                self.assertTrue(mode_data["live_blocked"])
                if mode == "market":
                    self.assertIn("overview", mode_data)
                if mode == "research":
                    self.assertIn("ranking_summary", mode_data)

        invalid = self.client.get("/api/spa/mode/invalid/")
        self.assertEqual(invalid.status_code, 404)
        invalid_payload = self._assert_envelope(invalid, expected_ok=False)
        self.assertIn("Неизвестный режим SPA.", invalid_payload["data"]["error"])

    def test_non_staff_does_not_receive_staff_only_ranking_or_overview(self):
        self.client.force_login(self.other)
        boot = self.client.get("/api/spa/bootstrap/")
        self.assertEqual(boot.status_code, 200)
        self._assert_envelope(boot)
        for mode in SPA_MODES:
            with self.subTest(mode=mode):
                response = self.client.get("/api/spa/mode/%s/" % mode)
                self.assertEqual(response.status_code, 200)
                payload = self._assert_envelope(response)
                data = payload["data"]
                self.assertFalse(data["is_staff"])
                self.assertNotIn("overview", data)
                self.assertNotIn("ranking_summary", data)
                self.assertFalse(data["ranking_available"])
                self.assertNotIn("components", data.get("system_health", {}))

    def test_read_only_db_guarantee_counts_unchanged(self):
        def counts():
            return {
                "SystemGlobalSettings": SystemGlobalSettings.objects.count(),
                "UserTradingProfile": UserTradingProfile.objects.count(),
                "TradingPair": TradingPair.objects.count(),
                "ExchangeAccount": ExchangeAccount.objects.count(),
            }

        before = counts()
        self.assertEqual(before["SystemGlobalSettings"], 1)
        self.assertEqual(before["UserTradingProfile"], 0)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/api/spa/bootstrap/").status_code, 200)
        for mode in SPA_MODES:
            with self.subTest(role="staff", mode=mode):
                response = self.client.get("/api/spa/mode/%s/" % mode)
                self.assertEqual(response.status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get("/api/spa/bootstrap/").status_code, 200)
        for mode in SPA_MODES:
            with self.subTest(role="regular", mode=mode):
                response = self.client.get("/api/spa/mode/%s/" % mode)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(counts(), before)


class SpaShellStaticTests(TestCase):
    def test_static_js_and_template_security_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        template = (root / "templates" / "spa_shell.html").read_text(
            encoding="utf-8",
        )
        for token in (
            "AbortController", "requestToken", "pushState", "textContent",
            "popstate", "Map", "STALE", "NOT_APPLICABLE", "UNAVAILABLE",
        ):
            self.assertIn(token, js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("innerHTML", template)
        for token in (
            "spaConfig", "spaContentRoot", "spaSystemState",
            "spaRankingFreshness", "spaAccountSelect",
            "spaLoadingBanner", "spaErrorBanner", "spaStaleBanner",
            "LIVE BLOCKED", "js/spa/shell.js",
        ):
            self.assertIn(token, template)
        for mode in SPA_MODES:
            self.assertIn('data-spa-mode="%s"' % mode, template)


class SpaShellMiApiTests(TestCase):
    """Stage 3 SPA-2 Market Intelligence read-only endpoints."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa_mi_staff", password="x", is_staff=True,
        )
        self.other = User.objects.create_user("spa_mi_other", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA MI Staff Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()

    def _assert_envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertIn("data", payload)
        meta = payload["meta"]
        for key in (
            "contract_version", "system_state", "ranking_is_current",
            "data_state", "signal_state", "evaluation_time", "reasons",
        ):
            self.assertIn(key, meta)
        self.assertEqual(meta["contract_version"], SPA_CONTRACT_VERSION)
        self.assertIsInstance(meta["system_state"], str)
        self.assertIsInstance(meta["ranking_is_current"], bool)
        self.assertIsInstance(meta["data_state"], str)
        self.assertIsInstance(meta["signal_state"], str)
        self.assertTrue(meta["evaluation_time"])
        self.assertIsInstance(meta["reasons"], list)
        body = response.content.decode("utf-8")
        for forbidden in (
            "api_key", "api_secret", "api_password", "telegram_bot_token",
        ):
            self.assertNotIn(forbidden, body)
        return payload

    def test_mi_endpoints_anonymous_redirect_and_non_get_405(self):
        paths = (
            "/api/spa/mi/overview/",
            "/api/spa/mi/opportunities/",
            "/api/spa/mi/asset-risk/",
            "/api/spa/mi/regime/",
        )
        for path in paths:
            with self.subTest(path=path, method="anonymous"):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/login/", response["Location"])
            self.client.force_login(self.staff)
            for method in ("post", "put", "delete"):
                with self.subTest(path=path, method=method):
                    response = getattr(self.client, method)(path)
                    self.assertEqual(response.status_code, 405)
            self.client.logout()

    def test_mi_overview_and_opportunities_staff_gate(self):
        self.client.force_login(self.other)
        for path in (
            "/api/spa/mi/overview/",
            "/api/spa/mi/opportunities/",
        ):
            with self.subTest(path=path, role="non_staff"):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 403)
                payload = self._assert_envelope(response, expected_ok=False)
                self.assertIn("error", payload["data"])

        self.client.force_login(self.staff)
        overview = self.client.get("/api/spa/mi/overview/")
        self.assertEqual(overview.status_code, 200)
        overview_payload = self._assert_envelope(overview)
        overview_data = overview_payload["data"]
        for key in (
            "system_health", "candle_count", "candle_last",
            "funding_diagnostics", "oi_diagnostics",
            "derivatives_diagnostics", "exchanges", "timeframes",
            "overview_available", "read_only", "live_blocked",
        ):
            self.assertIn(key, overview_data)
        self.assertTrue(overview_data["read_only"])
        self.assertTrue(overview_data["live_blocked"])

        opportunities = self.client.get("/api/spa/mi/opportunities/")
        self.assertEqual(opportunities.status_code, 200)
        opportunities_payload = self._assert_envelope(opportunities)
        opportunities_data = opportunities_payload["data"]
        for key in (
            "formula_version", "v1_contract", "ranking_is_current",
            "system_health", "classes", "rows", "candidates_total",
            "active_total", "historical_total", "read_only", "live_blocked",
        ):
            self.assertIn(key, opportunities_data)
        self.assertIsInstance(opportunities_data["rows"], list)
        self.assertIsInstance(opportunities_data["classes"], list)
        self.assertTrue(opportunities_data["read_only"])
        self.assertTrue(opportunities_data["live_blocked"])

    def test_mi_asset_risk_validation_and_payload(self):
        self.client.force_login(self.staff)
        missing = self.client.get("/api/spa/mi/asset-risk/")
        self.assertEqual(missing.status_code, 400)
        self._assert_envelope(missing, expected_ok=False)

        unknown = self.client.get(
            "/api/spa/mi/asset-risk/", {"symbol": "NOT/REAL:USDT"},
        )
        self.assertEqual(unknown.status_code, 404)
        unknown_payload = self._assert_envelope(unknown, expected_ok=False)
        self.assertIn("Инструмент не найден.", unknown_payload["data"]["error"])

        valid = self.client.get(
            "/api/spa/mi/asset-risk/",
            {"symbol": self.pair.symbol, "account_id": self.account.id},
        )
        self.assertEqual(valid.status_code, 200)
        payload = self._assert_envelope(valid)
        data = payload["data"]
        self.assertEqual(data["symbol"], self.pair.symbol)
        self.assertEqual(data["pair_id"], self.pair.id)
        self.assertTrue(data["assessment_available"])
        self.assertTrue(data["read_only"])
        self.assertTrue(data["live_blocked"])
        assessment = data["assessment"]
        self.assertIs(assessment["unknown_is_not_safe"], True)
        self.assertIn("risk_level", assessment)
        self.assertIn("safe_claimed", assessment)
        self.assertIn("flags", assessment)
        self.assertIn("source_states", assessment)
        self.assertIn("external_channels", assessment)

    def test_mi_regime_validation_and_payload(self):
        self.client.force_login(self.staff)
        missing = self.client.get("/api/spa/mi/regime/")
        self.assertEqual(missing.status_code, 400)
        self._assert_envelope(missing, expected_ok=False)

        bad_tf = self.client.get(
            "/api/spa/mi/regime/",
            {"symbol": self.pair.symbol, "timeframe": "7m"},
        )
        self.assertEqual(bad_tf.status_code, 400)
        self._assert_envelope(bad_tf, expected_ok=False)

        unknown = self.client.get(
            "/api/spa/mi/regime/", {"symbol": "NOT/REAL:USDT"},
        )
        self.assertEqual(unknown.status_code, 404)
        self._assert_envelope(unknown, expected_ok=False)

        valid = self.client.get(
            "/api/spa/mi/regime/",
            {"symbol": self.pair.symbol, "timeframe": "1h"},
        )
        self.assertEqual(valid.status_code, 200)
        payload = self._assert_envelope(valid)
        data = payload["data"]
        self.assertEqual(data["symbol"], self.pair.symbol)
        self.assertEqual(data["timeframe"], "1h")
        self.assertTrue(data["assessment_available"])
        self.assertTrue(data["read_only"])
        self.assertTrue(data["live_blocked"])
        assessment = data["assessment"]
        self.assertIs(assessment["non_single_judge"], True)
        self.assertIn("state", assessment)
        self.assertIn("probabilities", assessment)
        self.assertIn("entropy", assessment)
        self.assertIn("drift_status", assessment)
        self.assertIn("source_states", assessment)

    def test_mi_read_only_db_counts_unchanged(self):
        def counts():
            return {
                "SystemGlobalSettings": SystemGlobalSettings.objects.count(),
                "UserTradingProfile": UserTradingProfile.objects.count(),
                "TradingPair": TradingPair.objects.count(),
                "ExchangeAccount": ExchangeAccount.objects.count(),
            }

        before = counts()
        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.get("/api/spa/mi/overview/").status_code, 200,
        )
        self.assertEqual(
            self.client.get("/api/spa/mi/opportunities/").status_code, 200,
        )
        self.assertEqual(
            self.client.get(
                "/api/spa/mi/asset-risk/", {"symbol": self.pair.symbol},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/api/spa/mi/regime/",
                {"symbol": self.pair.symbol, "timeframe": "4h"},
            ).status_code,
            200,
        )
        self.assertEqual(counts(), before)


class SpaShellSpa2StaticTests(TestCase):
    def test_market_intelligence_desk_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        template = (root / "templates" / "spa_shell.html").read_text(
            encoding="utf-8",
        )
        for token in (
            "LightweightCharts", "miOverviewUrl", "miOpportunitiesUrl",
            "miAssetRiskUrl", "miRegimeUrl", "terminalChartUrl",
            "AbortController", "requestToken", "textContent",
            "pushState", "popstate", "UNAVAILABLE", "NOT_APPLICABLE",
            "STALE", "UNKNOWN != SAFE", "createChart",
        ):
            self.assertIn(token, js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("innerHTML", template)
        for token in (
            "spaSymbolSelect", "spaTimeframeSelect", "spaChartContainer",
            "js/lightweight-charts.js", "js/spa/shell.js",
        ):
            self.assertIn(token, template)
        user = User.objects.create_user(
            "spa_static_user", password="x", is_staff=True,
        )
        self.client.force_login(user)
        rendered = self.client.get("/app/desk/")
        self.assertEqual(rendered.status_code, 200)
        body = rendered.content.decode("utf-8")
        for token in (
            "miOverviewUrl", "miOpportunitiesUrl", "miAssetRiskUrl",
            "miRegimeUrl", "terminalChartUrl", "spaConfig",
        ):
            self.assertIn(token, body)
        for timeframe in ("5m", "15m", "1h", "4h", "1d"):
            self.assertIn('value="%s"' % timeframe, template)


class SpaShellSpa3ModeTests(TestCase):
    """SPA-3 enriched research/portfolio/system read-only payloads."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa3_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA3 Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()

    def _get_mode(self, mode):
        self.client.force_login(self.staff)
        response = self.client.get("/api/spa/mode/%s/" % mode)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], True)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        body = response.content.decode("utf-8")
        for forbidden in (
            "api_key", "api_secret", "api_password", "telegram_bot_token",
        ):
            self.assertNotIn(forbidden, body)
        return payload["data"]

    def test_research_mode_payload(self):
        data = self._get_mode("research")
        for key in (
            "studio_strategies", "strategy_counts", "research_gate",
            "carry_snapshots", "arb_scans", "lab_jobs",
        ):
            self.assertIn(key, data)
        self.assertIsInstance(data["studio_strategies"], list)
        self.assertIsInstance(data["carry_snapshots"], list)
        self.assertIsInstance(data["strategy_counts"], dict)
        for key in (
            "strategies_total", "versions_total", "versions_active",
            "versions_passed", "versions_draft",
        ):
            self.assertIn(key, data["strategy_counts"])
        gate = data["research_gate"]
        self.assertIn("engine_version", gate)
        self.assertIn("strategies", gate)
        self.assertIsInstance(gate["strategies"], list)
        self.assertIn("total", data["arb_scans"])

    def test_portfolio_mode_payload(self):
        data = self._get_mode("portfolio")
        for key in (
            "portfolios", "open_positions_summary",
            "closed_positions_summary", "risk_policy",
        ):
            self.assertIn(key, data)
        self.assertIsInstance(data["portfolios"], list)
        for summary_key in (
            "open_positions_summary", "closed_positions_summary",
        ):
            summary = data[summary_key]
            self.assertIn("count", summary)
            self.assertIn("rows", summary)
            self.assertIsInstance(summary["rows"], list)
        policy = data["risk_policy"]
        for key in (
            "available", "max_risk_per_trade_pct", "max_position_pct",
            "max_leverage", "max_open_positions",
        ):
            self.assertIn(key, policy)

    def test_system_mode_payload(self):
        data = self._get_mode("system")
        for key in (
            "knowledge_summary", "profiles_summary", "settings_summary",
            "accounts", "system_health",
        ):
            self.assertIn(key, data)
        knowledge = data["knowledge_summary"]
        for key in ("chunks_total", "jobs_total", "jobs_running", "latest_job"):
            self.assertIn(key, knowledge)
        self.assertIn("total", data["profiles_summary"])
        self.assertIn("active", data["profiles_summary"])
        settings = data["settings_summary"]
        for key in (
            "strategy_mode", "execution_mode", "allow_live_trading",
            "require_research_approval",
        ):
            self.assertIn(key, settings)
        for account in data["accounts"]:
            for forbidden in ("api_key", "api_secret", "api_password"):
                self.assertNotIn(forbidden, account)

    def test_enriched_mode_payloads_read_only_counts(self):
        from apps.risk.models import RiskSettings

        def counts():
            return {
                "SystemGlobalSettings": SystemGlobalSettings.objects.count(),
                "UserTradingProfile": UserTradingProfile.objects.count(),
                "TradingPair": TradingPair.objects.count(),
                "ExchangeAccount": ExchangeAccount.objects.count(),
                "RiskSettings": RiskSettings.objects.count(),
            }

        before = counts()
        for mode in ("research", "portfolio", "system"):
            self._get_mode(mode)
        self.assertEqual(counts(), before)


class SpaShellAgentContextTests(TestCase):
    """SPA-3 read-only Chart-Agent range context endpoint."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa3_agent_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA3 Agent Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()
        self.url = "/api/spa/desk/agent-context/"

    def _assert_envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        meta = payload["meta"]
        for key in (
            "contract_version", "system_state", "ranking_is_current",
            "data_state", "signal_state", "evaluation_time", "reasons",
        ):
            self.assertIn(key, meta)
        self.assertEqual(meta["contract_version"], SPA_CONTRACT_VERSION)
        body = response.content.decode("utf-8")
        for forbidden in (
            "api_key", "api_secret", "api_password", "telegram_bot_token",
        ):
            self.assertNotIn(forbidden, body)
        return payload

    def test_agent_context_anonymous_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_agent_context_validation_errors(self):
        self.client.force_login(self.staff)
        missing = self.client.get(self.url)
        self.assertEqual(missing.status_code, 400)
        self._assert_envelope(missing, expected_ok=False)

        bad_tf = self.client.get(
            self.url, {"symbol": self.pair.symbol, "timeframe": "7m"},
        )
        self.assertEqual(bad_tf.status_code, 400)
        self._assert_envelope(bad_tf, expected_ok=False)

        bad_range = self.client.get(
            self.url,
            {
                "symbol": self.pair.symbol,
                "from_ts": "2000000000",
                "to_ts": "1000000000",
            },
        )
        self.assertEqual(bad_range.status_code, 400)
        self._assert_envelope(bad_range, expected_ok=False)

        unknown = self.client.get(
            self.url, {"symbol": "NOT/REAL:USDT"},
        )
        self.assertEqual(unknown.status_code, 404)
        self._assert_envelope(unknown, expected_ok=False)

    def test_agent_context_valid_pair_fail_closed_without_admitted_bars(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url,
            {
                "symbol": self.pair.symbol,
                "timeframe": "1h",
                "from_ts": "1700000000",
                "to_ts": "1800000000",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = self._assert_envelope(response)
        data = payload["data"]
        self.assertEqual(data["symbol"], self.pair.symbol)
        self.assertEqual(data["timeframe"], "1h")
        self.assertEqual(data["bars_count"], 0)
        self.assertEqual(data["proposed_levels"], [])
        self.assertIs(data["unknown_is_not_safe"], True)
        self.assertTrue(data["read_only"])
        self.assertTrue(data["live_blocked"])
        self.assertIsInstance(data["summary_text"], str)
        self.assertEqual(payload["meta"]["data_state"], "UNAVAILABLE")
        self.assertEqual(payload["meta"]["signal_state"], "UNAVAILABLE")

    def test_agent_context_rejects_legacy_only_candles(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.market_data.models import Candle

        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        for offset in (3, 2, 1):
            Candle.objects.create(
                pair=self.pair,
                timeframe="1h",
                timestamp=now - timedelta(hours=offset),
                open=Decimal("100"),
                high=Decimal("110"),
                low=Decimal("90"),
                close=Decimal("105"),
                volume=Decimal("10"),
                source_exchange="bybit",
                status="OK",
                schema_ingestion_version=None,
            )
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url, {"symbol": self.pair.symbol, "timeframe": "1h"},
        )
        self.assertEqual(response.status_code, 200)
        payload = self._assert_envelope(response)
        data = payload["data"]
        self.assertEqual(data["bars_count"], 0)
        self.assertEqual(data["proposed_levels"], [])
        self.assertEqual(payload["meta"]["data_state"], "UNAVAILABLE")


class SpaShellSpa3StaticTests(TestCase):
    def test_replay_and_agent_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        template = (root / "templates" / "spa_shell.html").read_text(
            encoding="utf-8",
        )
        for token in (
            "deskAgentContextUrl", "spaReplayToggleBtn", "spaAgentAskBtn",
            "Оставить", "Убрать", "Replay", "replayActive", "replayIndex",
            "slice(0", "currentAgentToken", "reqSymbol", "reqTimeframe",
            "createPriceLine", "applyReplayData", "AbortController",
            "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("document.write", js)
        self.assertNotIn("innerHTML", template)
        for token in (
            "spaReplayToggleBtn", "spaReplayBackBtn",
            "spaReplayForwardBtn", "spaReplayResetBtn", "spaReplayStatus",
            "spaAgentFromInput", "spaAgentToInput", "spaAgentAskBtn",
            "spaAgentResultBox", "spaAgentProposalsList",
            "spaSavedLevelsList", "REPLAY MODE (NO LOOK-AHEAD)",
        ):
            self.assertIn(token, template)


class SpaShellDeskEventsTests(TestCase):
    """SPA-4 read-only desk events endpoint."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa4_events_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA4 Events Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()
        self.url = "/api/spa/desk/events/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def test_events_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_events_validation(self):
        self.client.force_login(self.staff)
        missing = self.client.get(self.url)
        self.assertEqual(missing.status_code, 400)
        self._envelope(missing, expected_ok=False)

        bad_ts = self.client.get(
            self.url, {"symbol": self.pair.symbol, "from_ts": "not-a-date"},
        )
        self.assertEqual(bad_ts.status_code, 400)

        bad_range = self.client.get(
            self.url,
            {
                "symbol": self.pair.symbol,
                "from_ts": "2000000000",
                "to_ts": "1000000000",
            },
        )
        self.assertEqual(bad_range.status_code, 400)

        unknown = self.client.get(
            self.url, {"symbol": "NOT/REAL:USDT"},
        )
        self.assertEqual(unknown.status_code, 404)
        self._envelope(unknown, expected_ok=False)

    def test_events_empty_is_no_signal(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url, {"symbol": self.pair.symbol},
        )
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["data"]["events"], [])
        self.assertEqual(payload["data"]["events_count"], 0)
        self.assertIn(payload["meta"]["data_state"], ("NO_SIGNAL", "UNAVAILABLE"))

    def test_events_with_knowledge_chunk_and_db_stability(self):
        from apps.decision.models import KnowledgeChunk
        from django.utils import timezone

        now = timezone.now()
        KnowledgeChunk.objects.create(
            doc_id="spa4-doc-1",
            chunk_index=0,
            source="rss",
            category="news",
            title="BTC macro update",
            text="Fed CPI inflation commentary",
            published_at=now,
            content_hash="a" * 64,
        )
        before = KnowledgeChunk.objects.count()
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url, {"symbol": self.pair.symbol, "limit": 50},
        )
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        events = payload["data"]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["title"], "BTC macro update")
        self.assertEqual(events[0]["source_type"], "news")
        self.assertEqual(events[0]["symbol"], self.pair.symbol)
        self.assertTrue(events[0]["id"])
        self.assertEqual(KnowledgeChunk.objects.count(), before)


class SpaShellRiskCalcTests(TestCase):
    """SPA-4 read-only server risk / R:R calculator."""

    def setUp(self):
        from apps.risk.models import RiskSettings

        self.staff = User.objects.create_user(
            "spa4_risk_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA4 Risk Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()
        self.url = "/api/spa/desk/risk-calc/"
        self.risk_settings_count = RiskSettings.objects.count()
        self.assertEqual(self.risk_settings_count, 0)

    def _get(self, **params):
        payload = {"symbol": self.pair.symbol}
        payload.update(params)
        return self.client.get(self.url, payload)

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        return payload

    def test_risk_calc_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_risk_calc_invalid_params(self):
        self.client.force_login(self.staff)
        no_symbol = self.client.get(
            self.url,
            {"side": "LONG", "entry_price": "100", "stop_loss": "95"},
        )
        self.assertEqual(no_symbol.status_code, 400)
        self._envelope(no_symbol, expected_ok=False)
        cases = (
            {"entry_price": "100", "stop_loss": "95"},  # missing side
            {"side": "SIDEWAYS", "entry_price": "100", "stop_loss": "95"},
            {"side": "LONG", "entry_price": "0", "stop_loss": "95"},
            {"side": "LONG", "entry_price": "100", "stop_loss": "-1"},
            {"side": "LONG", "entry_price": "100", "stop_loss": "95", "take_profit": "0"},
            {"side": "LONG", "entry_price": "100", "stop_loss": "95", "risk_pct": "101"},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self._get(**params)
                self.assertEqual(response.status_code, 400)
                self._envelope(response, expected_ok=False)

    def test_risk_calc_zero_stop_distance_no_nan(self):
        self.client.force_login(self.staff)
        response = self._get(
            side="LONG", entry_price="100", stop_loss="100", risk_pct="1",
        )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertNotIn("NaN", body)
        self.assertNotIn("Infinity", body)
        payload = self._envelope(response)
        data = payload["data"]
        self.assertIs(data["valid"], False)
        self.assertEqual(data["reason"], "ZERO_STOP_DISTANCE")
        self.assertIsNone(data["position_notional_usd"])
        self.assertIsNone(data["position_qty"])
        self.assertIsNone(data["rr_ratio"])

    def test_risk_calc_directional_stop_validation(self):
        self.client.force_login(self.staff)
        long_bad = self._get(
            side="LONG", entry_price="100", stop_loss="105", risk_pct="1",
        )
        self.assertEqual(long_bad.status_code, 200)
        self.assertEqual(
            self._envelope(long_bad)["data"]["reason"],
            "INVALID_LONG_STOP",
        )
        short_bad = self._get(
            side="SHORT", entry_price="100", stop_loss="95", risk_pct="1",
        )
        self.assertEqual(short_bad.status_code, 200)
        self.assertEqual(
            self._envelope(short_bad)["data"]["reason"],
            "INVALID_SHORT_STOP",
        )

    def test_risk_calc_valid_long_and_short_math(self):
        self.client.force_login(self.staff)
        long_response = self._get(
            side="LONG", entry_price="100", stop_loss="95",
            take_profit="110", risk_pct="1",
        )
        self.assertEqual(long_response.status_code, 200)
        long_data = self._envelope(long_response)["data"]
        self.assertIs(long_data["valid"], True)
        self.assertAlmostEqual(long_data["risk_usd"], 10.0, places=6)
        self.assertAlmostEqual(long_data["stop_distance_pct"], 5.0, places=6)
        self.assertAlmostEqual(
            long_data["position_notional_usd"], 200.0, places=6,
        )
        self.assertAlmostEqual(long_data["position_qty"], 2.0, places=6)
        self.assertAlmostEqual(long_data["rr_ratio"], 2.0, places=6)
        self.assertEqual(long_data["fees_usd"], 0.0)
        self.assertEqual(long_data["fees_pct"], 0.0)
        self.assertIs(long_data["entry_locked_for_open_positions"], True)

        short_response = self._get(
            side="SHORT", entry_price="100", stop_loss="105",
            take_profit="90", risk_pct="2",
        )
        self.assertEqual(short_response.status_code, 200)
        short_data = self._envelope(short_response)["data"]
        self.assertIs(short_data["valid"], True)
        self.assertAlmostEqual(short_data["risk_usd"], 20.0, places=6)
        self.assertAlmostEqual(
            short_data["position_notional_usd"], 400.0, places=6,
        )
        self.assertAlmostEqual(short_data["position_qty"], 4.0, places=6)
        self.assertAlmostEqual(short_data["rr_ratio"], 2.0, places=6)

    def test_risk_calc_does_not_create_risk_settings(self):
        from apps.risk.models import RiskSettings

        self.client.force_login(self.staff)
        self._get(side="LONG", entry_price="100", stop_loss="95")
        self._get(side="LONG", entry_price="100", stop_loss="95", risk_pct="1")
        self.assertEqual(RiskSettings.objects.count(), 0)


class SpaShellMorningBriefTests(TestCase):
    """SPA-4 staff-gated morning brief."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa4_brief_staff", password="x", is_staff=True,
        )
        self.other = User.objects.create_user("spa4_brief_other", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.staff,
            name="SPA4 Brief Account",
            exchange_id="bybit",
            balance_usdt=Decimal("1000"),
            is_testnet=True,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()
        self.url = "/api/spa/mi/morning-brief/"

    def test_morning_brief_staff_gate(self):
        self.client.force_login(self.other)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], False)

        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], True)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        self.assertIn("age_seconds", payload["meta"])
        data = payload["data"]
        self.assertIs(data["unknown_is_not_safe"], True)
        self.assertIn("system_health", data)
        self.assertIn("top_opportunities", data)
        self.assertIn("knowledge_chunks_total", data)

    def test_morning_brief_invalid_timeframe(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url, {"timeframe": "7m"})
        self.assertEqual(response.status_code, 400)


class SpaShellSpa4StaticTests(TestCase):
    def test_range_events_risk_brief_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        template = (root / "templates" / "spa_shell.html").read_text(
            encoding="utf-8",
        )
        for token in (
            "deskEventsUrl", "deskRiskCalcUrl", "miMorningBriefUrl",
            "visibilitychange", "setMarkers", "subscribeClick",
            "setInterval", "POLLING ACTIVE",
            "PAUSED (HIDDEN)", "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        self.assertNotIn("innerHTML", js)
        self.assertNotIn("insertAdjacentHTML", js)
        self.assertNotIn("outerHTML", js)
        self.assertNotIn("document.write", js)
        self.assertNotIn("innerHTML", template)
        for token in (
            "spaChartRangePickBtn", "spaChartRangeBadge",
            "spaDeskEventsList", "spaRiskCalcPanel", "spaRiskSideSelect",
            "spaRiskEntryInput", "spaRiskStopInput", "spaRiskTpInput",
            "spaRiskPctInput", "spaRiskCalcBtn", "spaRiskCalcResult",
            "spaMorningBriefBox", "spaPollingStatus",
        ):
            self.assertIn(token, template)


class _FakeHealthResult:
    def __init__(self, state):
        self.state = state

    def to_dict(self):
        return {
            "state": self.state,
            "ranking_is_current": False,
            "reasons": [self.state],
        }


class SpaShellMutationGateTests(TestCase):
    """SPA-5 check_mutation_gate + terminal action / portfolio allocate."""

    def setUp(self):
        from django.contrib.auth.models import Permission
        from django.core.cache import cache
        from apps.accounts.models import SystemGlobalSettings

        cache.clear()
        self.staff = User.objects.create_user(
            "spa5_gate_staff", password="x", is_staff=True,
        )
        permission = Permission.objects.get(codename="add_portfolio")
        self.staff.user_permissions.add(permission)
        SystemGlobalSettings.objects.create()
        self.terminal_url = "/api/terminal/action/"
        self.alloc_url = "/api/portfolios/allocate/"

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    def _post(self, url, payload, **headers):
        return self.client.post(
            url, data=json.dumps(payload),
            content_type="application/json", **headers,
        )

    def test_terminal_action_halted_returns_423(self):
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HALTED"),
        ):
            response = self._post(self.terminal_url, {"action": "unknown_action"})
        self.assertEqual(response.status_code, 423)
        data = json.loads(response.content.decode("utf-8"))
        self.assertIs(data["ok"], False)
        self.assertEqual(data["code"], "SYSTEM_HALTED")
        self.assertEqual(data["system_state"], "HALTED")

    def test_terminal_action_read_only_gate_returns_423(self):
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("READ_ONLY"),
        ):
            header_response = self._post(self.terminal_url, {"action": "unknown_action"}, HTTP_X_SPA_GATE="1")
            payload_response = self._post(
                self.terminal_url,
                {"action": "unknown_action", "enforce_spa_gate": True},
            )
        self.assertEqual(header_response.status_code, 423)
        self.assertEqual(payload_response.status_code, 423)
        self.assertEqual(
            json.loads(header_response.content.decode("utf-8"))["code"],
            "SYSTEM_READ_ONLY",
        )

    def test_terminal_action_read_only_settings_mode_returns_423(self):
        from apps.accounts.models import SystemGlobalSettings

        SystemGlobalSettings.objects.update(execution_mode="READ_ONLY")
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("READ_ONLY"),
        ):
            response = self._post(self.terminal_url, {"action": "unknown_action"})
        self.assertEqual(response.status_code, 423)

    def test_terminal_action_duplicate_idempotency_key_returns_409(self):
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HEALTHY"),
        ):
            first = self._post(
                self.terminal_url,
                {"action": "unknown_action", "idempotency_key": "idem-1"},
            )
            second = self._post(
                self.terminal_url,
                {"action": "unknown_action", "idempotency_key": "idem-1"},
            )
            unique = self._post(
                self.terminal_url,
                {"action": "unknown_action", "idempotency_key": "idem-2"},
            )
        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 409)
        data = json.loads(second.content.decode("utf-8"))
        self.assertEqual(data["code"], "DUPLICATE_IDEMPOTENCY_KEY")
        self.assertEqual(unique.status_code, 400)

    def test_terminal_action_entry_lock_on_open_position(self):
        from decimal import Decimal
        from apps.exchanges.models import ExchangeAccount, TradingPair
        from apps.execution.models import Position

        account = ExchangeAccount.objects.create(
            user=self.staff, name="SPA5 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        pair = TradingPair.objects.create(
            exchange=account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        position = Position.objects.create(
            account=account, pair=pair, mode="MANUAL", side="LONG",
            status="OPEN", entry_price=Decimal("100"),
            size=Decimal("1"), stop_loss_price=Decimal("95"),
        )
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HEALTHY"),
        ):
            response = self._post(
                self.terminal_url,
                {
                    "action": "update_position",
                    "position_id": position.id,
                    "entry_price": "101",
                },
            )
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content.decode("utf-8"))
        self.assertEqual(data["code"], "OPEN_POSITION_ENTRY_LOCKED")
        position.refresh_from_db()
        self.assertEqual(position.entry_price, Decimal("100"))

    def test_portfolios_allocate_halted_returns_423(self):
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HALTED"),
        ):
            response = self._post(
                self.alloc_url,
                {"confirm": True, "portfolio_id": 1, "version_ids": []},
            )
        self.assertEqual(response.status_code, 423)
        data = json.loads(response.content.decode("utf-8"))
        self.assertEqual(data["code"], "SYSTEM_HALTED")

    def test_portfolios_allocate_duplicate_idempotency_key_returns_409(self):
        self.client.force_login(self.staff)
        payload = {
            "confirm": True,
            "portfolio_id": 999999,
            "version_ids": [],
            "idempotency_key": "alloc-1",
        }
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HEALTHY"),
        ):
            first = self._post(self.alloc_url, payload)
            second = self._post(self.alloc_url, payload)
        self.assertEqual(first.status_code, 404)
        self.assertEqual(second.status_code, 409)
        data = json.loads(second.content.decode("utf-8"))
        self.assertEqual(data["code"], "DUPLICATE_IDEMPOTENCY_KEY")


class SpaShellBarMergeTests(TestCase):
    """SPA-5 mergeChartBars invariant verification via node."""

    def test_merge_chart_bars_invariants(self):
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        root = Path(__file__).resolve().parents[2]
        js_path = root / "static" / "js" / "spa" / "shell.js"
        script = (
            "const {mergeChartBars}=require(process.argv[1]);"
            "const bar=(t,o)=>({time:t,open:o,high:o+1,low:o-1,close:o});"
            "const out={"
            "aligned:mergeChartBars([bar(3600,1)],[bar(7200,2)],'1h').map(b=>b.time),"
            "backward:mergeChartBars([bar(3600,1)],[bar(1800,9)],'1h').map(b=>b.time),"
            "misaligned:mergeChartBars([bar(3600,1)],[bar(3700,9)],'1h').map(b=>b.time),"
            "sameBucket:mergeChartBars([bar(3600,1)],[bar(3600,5)],'1h'),"
            "gap:mergeChartBars([],[bar(3600,1),bar(10800,2)],'1h').map(b=>b.time)"
            "};console.log(JSON.stringify(out));"
        )
        result = subprocess.run(
            [node, "-e", script, str(js_path)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout.strip())
        self.assertEqual(data["aligned"], [3600, 7200])
        self.assertEqual(data["backward"], [3600])
        self.assertEqual(data["misaligned"], [3600])
        self.assertEqual(len(data["sameBucket"]), 1)
        self.assertEqual(data["sameBucket"][0]["open"], 5)
        self.assertEqual(data["gap"], [3600, 10800])


class SpaShellContractSweepTests(TestCase):
    """SPA-5 full 5-mode + /api/spa/* contract and invariants sweep."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "spa5_sweep_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="SPA5 Sweep Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        self.settings = SystemGlobalSettings.objects.create()

    def test_full_modes_and_spa_contract_sweep(self):
        self.client.force_login(self.staff)
        paths = ["/app/"] + ["/app/%s/" % m for m in SPA_MODES]
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
        api_paths = [
            "/api/spa/bootstrap/",
            "/api/spa/mode/market/",
            "/api/spa/mode/desk/",
            "/api/spa/mode/research/",
            "/api/spa/mode/portfolio/",
            "/api/spa/mode/system/",
            "/api/spa/mi/overview/",
            "/api/spa/mi/opportunities/",
            "/api/spa/mi/asset-risk/?symbol=%s" % self.pair.symbol,
            "/api/spa/mi/regime/?symbol=%s&timeframe=1h" % self.pair.symbol,
            "/api/spa/mi/morning-brief/",
            "/api/spa/desk/agent-context/?symbol=%s" % self.pair.symbol,
            "/api/spa/desk/events/?symbol=%s" % self.pair.symbol,
        ]
        for path in api_paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                payload = json.loads(response.content.decode("utf-8"))
                self.assertIs(payload["ok"], True)
                meta = payload["meta"]
                self.assertEqual(
                    meta["contract_version"], SPA_CONTRACT_VERSION,
                )
                for key in (
                    "system_state", "ranking_is_current", "data_state",
                    "signal_state", "evaluation_time", "reasons",
                ):
                    self.assertIn(key, meta)
                body = response.content.decode("utf-8")
                for forbidden in (
                    "api_key", "api_secret", "api_password",
                    "telegram_bot_token",
                ):
                    self.assertNotIn(forbidden, body)
        risk = self.client.get(
            "/api/spa/desk/risk-calc/",
            {
                "symbol": self.pair.symbol, "side": "LONG",
                "entry_price": "100", "stop_loss": "95", "risk_pct": "1",
            },
        )
        self.assertEqual(risk.status_code, 200)
        risk_data = json.loads(risk.content.decode("utf-8"))["data"]
        self.assertTrue(risk_data["read_only"])
        self.assertTrue(risk_data["live_blocked"])
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in ("mergeChartBars", "__SPA_HELPERS__", "TF_STEP_SECONDS"):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellRecipePreviewTests(TestCase):
    """S4-1 deterministic 'strategy in words' -> strict JSON recipe preview."""

    def setUp(self):
        self.staff = User.objects.create_user(
            "s41_recipe_staff", password="x", is_staff=True,
        )
        self.settings = SystemGlobalSettings.objects.create()
        self.url = "/api/spa/research/recipe-preview/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def test_recipe_preview_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_recipe_preview_validation_errors(self):
        self.client.force_login(self.staff)
        missing = self.client.get(self.url)
        self.assertEqual(missing.status_code, 400)
        self._envelope(missing, expected_ok=False)

        empty = self.client.get(self.url, {"text": "   "})
        self.assertEqual(empty.status_code, 400)

        too_long = self.client.get(self.url, {"text": "x" * 1001})
        self.assertEqual(too_long.status_code, 400)

        bad_tf = self.client.get(
            self.url, {"text": "RSI < 30", "timeframe": "7m"},
        )
        self.assertEqual(bad_tf.status_code, 400)

    def test_recipe_preview_ambiguous_is_fail_closed(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url, {"text": "купи красиво"})
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        self.assertIs(data["valid"], False)
        self.assertEqual(
            data["reason"], "UNSUPPORTED_OR_AMBIGUOUS_RECIPE",
        )
        self.assertIsNone(data["recipe"])
        self.assertIs(data["research_gate_passed"], False)
        self.assertIs(data["code_self_modification_allowed"], False)
        self.assertIs(data["requires_oos_dsr_validation"], True)
        self.assertEqual(payload["meta"]["data_state"], "UNAVAILABLE")
        self.assertEqual(payload["meta"]["signal_state"], "NO_SIGNAL")

    def test_recipe_preview_valid_russian(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url,
            {
                "text": "RSI < 30, EMA 20/50, стоп 2%, тейк 4%, лонг",
                "timeframe": "4h",
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        self.assertIs(data["valid"], True)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        self.assertEqual(payload["meta"]["signal_state"], "NO_SIGNAL")
        self.assertEqual(data["side"], "LONG")
        self.assertEqual(data["timeframe"], "4h")
        self.assertGreaterEqual(len(data["indicators"]), 2)
        self.assertGreaterEqual(len(data["entry_rules"]), 2)
        names = [item["name"] for item in data["indicators"]]
        self.assertIn("RSI", names)
        self.assertIn("EMA", names)
        self.assertEqual(data["risk_params"]["stop_loss_pct"], 2.0)
        self.assertEqual(data["risk_params"]["take_profit_pct"], 4.0)
        recipe = data["recipe"]
        self.assertEqual(recipe["side"], "LONG")
        self.assertEqual(recipe["timeframe"], "4h")
        self.assertIs(recipe["research"]["research_gate_passed"], False)
        self.assertIs(
            recipe["safety"]["code_self_modification_allowed"], False,
        )
        self.assertIs(recipe["execution"]["live_allowed"], False)
        self.assertIs(data["research_gate_passed"], False)
        self.assertIs(data["code_self_modification_allowed"], False)

    def test_recipe_preview_valid_english_short(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url,
            {
                "text": "short when RSI > 70 and MACD cross, stop loss 1.5%, take profit 3%",
                "timeframe": "1h",
            },
        )
        self.assertEqual(response.status_code, 200)
        data = self._envelope(response)["data"]
        self.assertIs(data["valid"], True)
        self.assertEqual(data["side"], "SHORT")
        names = [item["name"] for item in data["indicators"]]
        self.assertIn("RSI", names)
        self.assertIn("MACD", names)
        self.assertEqual(data["risk_params"]["stop_loss_pct"], 1.5)
        self.assertEqual(data["risk_params"]["take_profit_pct"], 3.0)

    def test_recipe_preview_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        template = (root / "templates" / "spa_shell.html").read_text(
            encoding="utf-8",
        )
        for token in (
            "researchRecipePreviewUrl", "recipeController",
            "currentRecipeToken", "JSON.stringify", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)
        for token in (
            "spaRecipePanel", "spaRecipeTextInput",
            "spaRecipeTimeframeSelect", "spaRecipePreviewBtn",
            "spaRecipeResultBox", "spaRecipeJsonPreview",
        ):
            self.assertIn(token, template)


class SpaShellLabInspectorTests(TestCase):
    """S4-2 read-only LabJob / OOS / DSR / ResearchGate inspector."""

    def setUp(self):
        from apps.accounts.models import SystemGlobalSettings

        self.staff = User.objects.create_user(
            "s42_lab_staff", password="x", is_staff=True,
        )
        self.other = User.objects.create_user("s42_lab_other", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="S42 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/spa/research/lab-inspector/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def test_lab_inspector_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_lab_inspector_job_id_validation(self):
        self.client.force_login(self.staff)
        invalid = self.client.get(self.url, {"job_id": "not-a-uuid"})
        self.assertEqual(invalid.status_code, 400)
        self._envelope(invalid, expected_ok=False)

        missing = self.client.get(
            self.url, {"job_id": "11111111-1111-4111-8111-111111111111"},
        )
        self.assertEqual(missing.status_code, 404)
        self._envelope(missing, expected_ok=False)

    def test_lab_inspector_empty_db_is_no_signal(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "NO_SIGNAL")
        self.assertEqual(payload["data"]["jobs"], [])
        self.assertEqual(payload["data"]["strategy_versions"], [])
        self.assertIsNone(payload["data"]["selected_job"])
        self.assertIn("engine_version", payload["data"]["research_gate_constants"])

    def test_lab_inspector_populated_and_isolation(self):
        from apps.strategies.models import LabJob, Strategy, StrategyVersion

        result_json = {
            "oos_sharpe": 1.42,
            "oos_return_pct": 12.5,
            "dsr": 1.15,
            "pbo": 0.12,
            "folds_count": 6,
            "research_gate_passed": True,
            "gate_reasons": ["PASS"],
            "evidence_schema_version": "wf-oos-v2-evidence",
        }
        job = LabJob.objects.create(
            kind="research_wf",
            account=self.account,
            pair=self.pair,
            params_hash="a" * 64,
            status="DONE",
            stage="finished",
            progress_pct=100,
            result_json=result_json,
            error_text="x" * 300,
        )
        strategy = Strategy.objects.create(key="trend_breakout", name="Trend")
        StrategyVersion.objects.create(
            strategy=strategy,
            version_number=1,
            status=StrategyVersion.STATUS_ACTIVE,
            config_hash="b" * 64,
            dsr_score=Decimal("1.1500"),
        )
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        data = payload["data"]
        self.assertEqual(len(data["jobs"]), 1)
        row = data["jobs"][0]
        self.assertEqual(row["id"], str(job.pk))
        self.assertEqual(row["pair_symbol"], self.pair.symbol)
        self.assertEqual(len(row["error_text"]), 240)
        summary = row["oos_dsr_summary"]
        for key, expected in result_json.items():
            self.assertEqual(summary[key], expected)
        self.assertEqual(len(data["strategy_versions"]), 1)
        version_row = data["strategy_versions"][0]
        self.assertEqual(version_row["strategy_key"], "trend_breakout")
        self.assertEqual(version_row["status"], "ACTIVE")
        self.assertEqual(version_row["dsr"], 1.15)

        detail = self.client.get(self.url, {"job_id": str(job.pk)})
        self.assertEqual(detail.status_code, 200)
        detail_payload = self._envelope(detail)
        self.assertEqual(detail_payload["data"]["selected_job"]["id"], str(job.pk))
        self.assertEqual(
            detail_payload["data"]["selected_job"]["oos_dsr_summary"],
            summary,
        )

        self.client.force_login(self.other)
        isolated = self.client.get(self.url, {"job_id": str(job.pk)})
        self.assertEqual(isolated.status_code, 404)
        other_list = self.client.get(self.url)
        self.assertEqual(other_list.status_code, 200)
        other_data = json.loads(other_list.content.decode("utf-8"))["data"]
        self.assertEqual(other_data["jobs"], [])
        self.assertIsNone(other_data["selected_job"])

    def test_lab_inspector_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in (
            "spaLabInspectorPanel", "/api/spa/research/lab-inspector/",
            "oos_dsr_summary", "researchLabInspectorUrl", "loadLabInspector",
            "AbortController", "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellStudioRunGateTests(TestCase):
    """S4-2 api_studio_run mutation gate."""

    def setUp(self):
        from django.core.cache import cache
        from apps.accounts.models import SystemGlobalSettings

        cache.clear()
        self.staff = User.objects.create_user(
            "s42_studio_staff", password="x", is_staff=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/studio/run/"

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    def _post(self, payload, **headers):
        return self.client.post(
            self.url, data=json.dumps(payload),
            content_type="application/json", **headers,
        )

    def test_studio_run_halted_returns_423(self):
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HALTED"),
        ):
            response = self._post({})
        self.assertEqual(response.status_code, 423)
        self.assertEqual(
            json.loads(response.content.decode("utf-8"))["code"],
            "SYSTEM_HALTED",
        )

    def test_studio_run_read_only_gate_returns_423(self):
        from apps.accounts.models import SystemGlobalSettings

        SystemGlobalSettings.objects.update(execution_mode="READ_ONLY")
        self.client.force_login(self.staff)
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("READ_ONLY"),
        ):
            header_response = self._post({}, HTTP_X_SPA_GATE="1")
            mode_response = self._post({})
        self.assertEqual(header_response.status_code, 423)
        self.assertEqual(mode_response.status_code, 423)
        self.assertEqual(
            json.loads(header_response.content.decode("utf-8"))["code"],
            "SYSTEM_READ_ONLY",
        )

    def test_studio_run_duplicate_idempotency_key_returns_409(self):
        self.client.force_login(self.staff)
        payload = {"idempotency_key": "studio-idem-1"}
        with patch(
            "apps.core.spa_shell.collect_system_health",
            return_value=_FakeHealthResult("HEALTHY"),
        ), patch(
            "apps.execution.mvp_views._resolve_user_account",
            return_value=(None, None),
        ), patch(
            "apps.execution.mvp_views._ensure_default_pairs",
            return_value=TradingPair.objects.none(),
        ):
            first = self._post(payload)
            second = self._post(payload)
        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            json.loads(second.content.decode("utf-8"))["code"],
            "DUPLICATE_IDEMPOTENCY_KEY",
        )


class SpaShellMonteCarloTests(TestCase):
    """S4-3 deterministic seeded server Monte Carlo simulation."""

    def setUp(self):
        from apps.accounts.models import SystemGlobalSettings

        self.staff = User.objects.create_user(
            "s43_mc_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="S43 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/spa/portfolio/monte-carlo/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def _seed_observations(self, count=25):
        from datetime import timedelta
        from django.utils import timezone
        from apps.strategies.models import (
            BacktestResult,
            Strategy,
            StrategyReturnObservation,
            StrategyVersion,
        )

        strategy = Strategy.objects.create(key="trend_breakout", name="Trend")
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1,
            status=StrategyVersion.STATUS_ACTIVE, config_hash="c" * 64,
        )
        backtest = BacktestResult.objects.create(
            pair=self.pair, strategy="trend_breakout",
            version=version, timeframe="1h",
        )
        start = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=count)
        for index in range(count):
            net_return = Decimal("0.0100") if index % 2 == 0 else Decimal("-0.0050")
            equity_before = Decimal("100") + Decimal(index)
            equity_after = equity_before * (Decimal("1") + net_return)
            StrategyReturnObservation.objects.create(
                strategy_version=version,
                backtest_result=backtest,
                pair=self.pair,
                timestamp=start + timedelta(hours=index),
                period="1h",
                net_return=net_return,
                equity_before=equity_before,
                equity_after=equity_after,
            )
        return count

    def test_monte_carlo_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_monte_carlo_validation(self):
        self.client.force_login(self.staff)
        cases = (
            {"simulations": "500"},
            {"simulations": "bad"},
            {"simulations": "5001"},
            {"horizon": "5"},
            {"horizon": "501"},
            {"ruin_drawdown_pct": "100"},
            {"ruin_drawdown_pct": "0"},
            {"ruin_drawdown_pct": "abc"},
            {"seed": "not-int"},
            {"portfolio_id": "bad"},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 400)
                self._envelope(response, expected_ok=False)
        missing = self.client.get(self.url, {"portfolio_id": "999999"})
        self.assertEqual(missing.status_code, 404)

    def test_monte_carlo_insufficient_observations_fail_closed(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        self.assertIs(data["available"], False)
        self.assertEqual(data["reason"], "INSUFFICIENT_OBSERVATIONS")
        self.assertEqual(data["simulations"], 0)
        self.assertEqual(data["min_samples"], 20)
        self.assertEqual(payload["meta"]["data_state"], "UNAVAILABLE")
        self.assertEqual(payload["meta"]["signal_state"], "INCOMPLETE_DATA")

    def test_monte_carlo_deterministic_with_seeded_observations(self):
        sample_size = self._seed_observations(25)
        self.client.force_login(self.staff)
        params = {"simulations": "1000", "horizon": "100", "seed": "42"}
        first = self.client.get(self.url, params)
        self.assertEqual(first.status_code, 200)
        payload = self._envelope(first)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        self.assertEqual(payload["meta"]["signal_state"], "NO_SIGNAL")
        data = payload["data"]
        self.assertIs(data["available"], True)
        self.assertEqual(data["simulations"], 1000)
        self.assertEqual(data["horizon"], 100)
        self.assertEqual(data["sample_size"], sample_size)
        self.assertEqual(data["seed"], 42)
        for key in (
            "final_return_p5_pct", "final_return_p50_pct",
            "final_return_p95_pct", "max_drawdown_p5_pct",
            "max_drawdown_p50_pct", "max_drawdown_p95_pct",
            "var_95_pct", "cvar_95_pct", "ruin_probability_pct",
        ):
            self.assertIn(key, data)
        self.assertLessEqual(data["final_return_p5_pct"], data["final_return_p50_pct"])
        self.assertLessEqual(data["final_return_p50_pct"], data["final_return_p95_pct"])
        self.assertLessEqual(data["cvar_95_pct"], data["var_95_pct"])
        self.assertGreaterEqual(data["ruin_probability_pct"], 0.0)
        self.assertLessEqual(data["ruin_probability_pct"], 100.0)
        second = self.client.get(self.url, params)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            json.loads(second.content.decode("utf-8"))["data"],
            data,
        )

    def test_monte_carlo_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in (
            "spaMonteCarloPanel", "/api/spa/portfolio/monte-carlo/",
            "spaMcSimsInput", "spaMcHorizonInput", "spaMcRunBtn",
            "spaMcResultBox", "INSUFFICIENT_OBSERVATIONS",
            "AbortController", "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellPortfolioAnalyticsTests(TestCase):
    """S5-1 exposure, admitted-candle correlations & PAPER postmortem."""

    def setUp(self):
        from apps.accounts.models import SystemGlobalSettings

        self.staff = User.objects.create_user(
            "s51_analytics_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="S51 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair_a = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        self.pair_b = TradingPair.objects.create(
            exchange=self.account, symbol="ETH/USDT:USDT",
            base_asset="ETH", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/spa/portfolio/analytics/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def _seed_candles(self, canonical=True, count=30):
        from datetime import timedelta
        from django.utils import timezone
        from apps.market_data.models import Candle

        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        exchange = "bybit"
        for pair, multiplier in ((self.pair_a, Decimal("1")), (self.pair_b, Decimal("2"))):
            for index in range(count):
                ts = now - timedelta(hours=count + 10 - index)
                close = Decimal(100 + index) * multiplier
                Candle.objects.create(
                    pair=pair,
                    timeframe="1h",
                    timestamp=ts,
                    event_timestamp=ts,
                    collection_timestamp=ts,
                    open=close,
                    high=close * Decimal("1.01"),
                    low=close * Decimal("0.99"),
                    close=close,
                    volume=Decimal("10"),
                    source_exchange=exchange,
                    status="OK",
                    schema_ingestion_version=(
                        "candle-contract-v1" if canonical else None
                    ),
                )

    def test_analytics_auth_and_method_guard(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_analytics_validation(self):
        self.client.force_login(self.staff)
        for params in ({"account_id": "bad"}, {"mode": "INVALID"}):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 400)
                self._envelope(response, expected_ok=False)

    def test_analytics_empty_db_is_no_signal(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "NO_SIGNAL")
        data = payload["data"]
        self.assertEqual(data["exposure"]["open_count"], 0)
        self.assertEqual(data["postmortem"]["closed_count"], 0)
        self.assertEqual(data["correlation_matrix"]["valid_pairs_count"], 0)

    def test_analytics_populated_exposure_correlation_postmortem(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.execution.models import Order, Position

        self._seed_candles(canonical=True, count=30)
        now = timezone.now()
        Position.objects.create(
            account=self.account, pair=self.pair_a, mode="PAPER", side="LONG",
            status="OPEN", entry_price=Decimal("100"), current_price=Decimal("110"),
            size=Decimal("2"), unrealized_pnl=Decimal("20"),
        )
        Position.objects.create(
            account=self.account, pair=self.pair_b, mode="MANUAL", side="SHORT",
            status="OPEN", entry_price=Decimal("200"), current_price=Decimal("200"),
            size=Decimal("1"), unrealized_pnl=Decimal("0"),
        )
        closed_specs = (
            (Decimal("20"), now - timedelta(days=4)),
            (Decimal("-10"), now - timedelta(days=3)),
            (Decimal("-5"), now - timedelta(days=2)),
            (Decimal("0"), now - timedelta(days=1)),
        )
        for pnl, closed_at in closed_specs:
            position = Position.objects.create(
                account=self.account, pair=self.pair_a, mode="PAPER",
                side="LONG", status="CLOSED", entry_price=Decimal("100"),
                size=Decimal("10"), realized_pnl=pnl,
                closed_at=closed_at,
            )
            Order.objects.create(
                position=position, account=self.account,
                symbol=self.pair_a.symbol, side="LONG", status="FILLED",
                price=Decimal("100"), amount=Decimal("10"),
                fee=Decimal("1"),
            )
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        data = payload["data"]
        exposure = data["exposure"]
        self.assertEqual(exposure["open_count"], 2)
        self.assertAlmostEqual(exposure["gross_notional_usd"], 420.0, places=4)
        self.assertAlmostEqual(exposure["net_notional_usd"], 20.0, places=4)
        self.assertAlmostEqual(exposure["gross_exposure_pct"], 42.0, places=4)
        self.assertAlmostEqual(exposure["net_exposure_pct"], 2.0, places=4)
        self.assertEqual(len(exposure["by_symbol"]), 2)

        correlation = data["correlation_matrix"]
        self.assertEqual(
            set(correlation["symbols"]),
            {self.pair_a.symbol, self.pair_b.symbol},
        )
        self.assertEqual(correlation["valid_pairs_count"], 1)
        cell = correlation["matrix"][self.pair_a.symbol][self.pair_b.symbol]
        self.assertEqual(cell["status"], "TRUSTED")
        self.assertIsNotNone(cell["correlation"])
        self.assertGreaterEqual(cell["correlation"], 0.99)
        self.assertGreaterEqual(cell["overlap_bars"], 20)

        postmortem = data["postmortem"]
        self.assertEqual(postmortem["closed_count"], 4)
        self.assertEqual(postmortem["wins_count"], 1)
        self.assertEqual(postmortem["losses_count"], 2)
        self.assertEqual(postmortem["breakeven_count"], 1)
        self.assertAlmostEqual(postmortem["winrate_pct"], 25.0, places=4)
        self.assertAlmostEqual(postmortem["profit_factor"], 1.3333, places=3)
        self.assertAlmostEqual(postmortem["expectancy_usd"], 1.25, places=4)
        self.assertEqual(postmortem["total_realized_pnl_usd"], 5.0)
        self.assertEqual(postmortem["total_fees_usd"], 4.0)
        self.assertAlmostEqual(postmortem["avg_fees_pct"], 0.1, places=4)
        self.assertEqual(postmortem["max_consecutive_losses"], 2)
        self.assertEqual(len(postmortem["recent_postmortems"]), 4)
        recent = postmortem["recent_postmortems"][0]
        for key in (
            "id", "symbol", "side", "mode", "realized_pnl_usd",
            "fees_usd", "fees_pct", "hold_minutes", "outcome", "closed_at",
        ):
            self.assertIn(key, recent)

        filtered = self.client.get(self.url, {"mode": "MANUAL"})
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(
            self._envelope(filtered)["data"]["postmortem"]["closed_count"], 0,
        )

    def test_analytics_legacy_only_candles_fail_closed(self):
        self._seed_candles(canonical=False, count=30)
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        correlation = payload["data"]["correlation_matrix"]
        self.assertEqual(correlation["valid_pairs_count"], 0)
        for sym_a in correlation["symbols"]:
            for sym_b in correlation["symbols"]:
                cell = correlation["matrix"][sym_a][sym_b]
                self.assertIsNone(cell["correlation"])
                self.assertEqual(cell["status"], "UNAVAILABLE")

    def test_analytics_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in (
            "spaPortfolioAnalyticsPanel", "portfolioAnalyticsUrl",
            "/api/spa/portfolio/analytics/", "correlation_matrix",
            "recent_postmortems", "UNAVAILABLE", "AbortController",
            "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellLearningTests(TestCase):
    """S6-1 recursive learning ledger / error memory / decay killer."""

    def setUp(self):
        from apps.accounts.models import SystemGlobalSettings

        self.staff = User.objects.create_user(
            "s61_learn_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="S61 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/spa/research/learning/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def _closed_positions(self, pnls):
        from datetime import timedelta
        from django.utils import timezone
        from apps.execution.models import Position

        now = timezone.now()
        for index, pnl in enumerate(pnls):
            Position.objects.create(
                account=self.account, pair=self.pair, mode="PAPER",
                side="LONG", status="CLOSED", entry_price=Decimal("100"),
                size=Decimal("1"), realized_pnl=Decimal(pnl),
                closed_at=now - timedelta(hours=len(pnls) - index),
            )

    def test_learning_auth_method_and_validation(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)
        for value in ("abc", "9", "101"):
            with self.subTest(value=value):
                response = self.client.get(
                    self.url, {"min_decay_sample": value},
                )
                self.assertEqual(response.status_code, 400)
                self._envelope(response, expected_ok=False)

    def test_learning_empty_db_no_signal(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "NO_SIGNAL")
        data = payload["data"]
        decay = data["decay_killer"]
        self.assertEqual(decay["status"], "INSUFFICIENT_SAMPLE")
        self.assertEqual(decay["reaction_level"], "NONE")
        self.assertIsNone(decay["t_stat"])
        self.assertIs(decay["auto_disabled"], False)
        self.assertIs(decay["code_self_modification_allowed"], False)
        self.assertIs(data["auto_disabled"], False)
        self.assertIs(data["code_self_modification_allowed"], False)

    def test_learning_short_losing_streak_does_not_overreact(self):
        self._closed_positions(["-100"] * 5)
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        decay = payload["data"]["decay_killer"]
        self.assertEqual(decay["status"], "INSUFFICIENT_SAMPLE")
        self.assertEqual(decay["reaction_level"], "NONE")
        self.assertEqual(decay["sample_size"], 5)
        self.assertIsNone(decay["t_stat"])
        self.assertIsNone(decay["mean_pnl"])
        self.assertIsNone(decay["std_pnl"])

    def test_learning_statistical_decay_detection(self):
        pnls = ["-100"] * 20 + ["-50"] * 5
        self._closed_positions(pnls)
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        decay = payload["data"]["decay_killer"]
        self.assertEqual(decay["status"], "EVALUATED")
        self.assertIn(decay["reaction_level"], ("REDUCE_CONFIDENCE", "PROPOSE_DISABLE"))
        self.assertLess(decay["t_stat"], -1.96)
        self.assertEqual(decay["sample_size"], 25)
        self.assertIs(decay["auto_disabled"], False)
        self.assertIs(decay["code_self_modification_allowed"], False)
        self.assertIs(decay["requires_operator_decision"], True)

    def test_learning_ledger_error_memory_version_comparison(self):
        from apps.strategies.models import LabJob, Strategy, StrategyVersion

        StrategyVersion.objects.create(
            strategy=Strategy.objects.create(key="trend_breakout", name="Trend"),
            version_number=1,
            status=StrategyVersion.STATUS_ACTIVE,
            config_hash="a" * 64,
            dsr_score=Decimal("1.2000"),
        )
        StrategyVersion.objects.create(
            strategy=Strategy.objects.get(key="trend_breakout"),
            version_number=2,
            status=StrategyVersion.STATUS_PASSED,
            config_hash="b" * 64,
            dsr_score=Decimal("0.8000"),
        )
        LabJob.objects.create(
            kind="research_wf", account=self.account, pair=self.pair,
            params_hash="c" * 64, status="FAILED",
            error_text="OOS fold failed",
            result_json={"gate_reasons": ["DSR_BELOW_MIN"]},
        )
        LabJob.objects.create(
            kind="research_wf", account=self.account, pair=self.pair,
            params_hash="d" * 64, status="DONE",
            result_json={"research_gate_passed": True},
        )
        self._closed_positions(["-25", "-25"])
        self.client.force_login(self.staff)
        response = self.client.get(self.url, {"min_decay_sample": "10"})
        self.assertEqual(response.status_code, 200)
        data = self._envelope(response)["data"]
        ledger = data["hypothesis_ledger"]
        self.assertEqual(ledger["versions"]["total"], 2)
        self.assertEqual(ledger["versions"]["active"], 1)
        self.assertEqual(ledger["versions"]["passed"], 1)
        self.assertEqual(ledger["lab_jobs"]["total"], 2)
        self.assertEqual(ledger["lab_jobs"]["failed"], 1)
        self.assertEqual(ledger["lab_jobs"]["done"], 1)
        self.assertTrue(
            any(item["status"] == "FAILED" for item in ledger["recent_hypotheses"])
        )
        reasons = [
            item["reason"] for item in data["error_memory"]["top_reasons"]
        ]
        self.assertIn("OOS fold failed", reasons)
        self.assertIn("DSR_BELOW_MIN", reasons)
        self.assertTrue(data["error_memory"]["losing_positions_by_symbol_side"])
        comparison = data["version_comparison"]["rows"]
        self.assertEqual(len(comparison), 1)
        self.assertEqual(comparison[0]["strategy_key"], "trend_breakout")
        self.assertEqual(comparison[0]["active"]["version_number"], 1)
        self.assertEqual(comparison[0]["candidate"]["version_number"], 2)
        self.assertEqual(comparison[0]["delta_dsr"], -0.4)

    def test_learning_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in (
            "spaLearningPanel", "researchLearningUrl",
            "/api/spa/research/learning/", "decay_killer",
            "hypothesis_ledger", "error_memory", "version_comparison",
            "AbortController", "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellMicrostructureTests(TestCase):
    """S7-1 admitted-candle CVD proxy, pump anomaly & explicit L2 UNAVAILABLE."""

    def setUp(self):
        from apps.accounts.models import SystemGlobalSettings

        self.staff = User.objects.create_user(
            "s71_micro_staff", password="x", is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.staff, name="S71 Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()
        self.url = "/api/spa/desk/microstructure/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def _seed_candles(self, canonical=True, count=20, spike=True):
        from datetime import timedelta
        from django.utils import timezone
        from apps.market_data.models import Candle

        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        for index in range(count):
            ts = now - timedelta(hours=count + 5 - index)
            is_last = spike and index == count - 1
            volume = Decimal("100") if is_last else Decimal("10" if index % 2 == 0 else "12")
            half_range = Decimal("3") if is_last else Decimal("1")
            open_p = Decimal("100")
            close_p = Decimal("102") if is_last else Decimal("100")
            Candle.objects.create(
                pair=self.pair,
                timeframe="1h",
                timestamp=ts,
                event_timestamp=ts,
                collection_timestamp=ts,
                open=open_p,
                high=open_p + half_range,
                low=open_p - half_range,
                close=close_p,
                volume=volume,
                source_exchange="bybit",
                status="OK",
                schema_ingestion_version=(
                    "candle-contract-v1" if canonical else None
                ),
            )

    def test_microstructure_auth_method_and_validation(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response["Location"])
        self.client.force_login(self.staff)
        for method in ("post", "put", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)
        cases = (
            {},
            {"symbol": self.pair.symbol, "timeframe": "7m"},
            {"symbol": self.pair.symbol, "lookback": "5"},
            {"symbol": self.pair.symbol, "lookback": "241"},
            {"symbol": self.pair.symbol, "lookback": "bad"},
        )
        for params in cases:
            with self.subTest(params=params):
                response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 400)
                self._envelope(response, expected_ok=False)
        unknown = self.client.get(self.url, {"symbol": "NOT/REAL:USDT"})
        self.assertEqual(unknown.status_code, 404)

    def test_microstructure_empty_and_legacy_fail_closed(self):
        self.client.force_login(self.staff)
        empty = self.client.get(self.url, {"symbol": self.pair.symbol})
        self.assertEqual(empty.status_code, 200)
        payload = self._envelope(empty)
        self.assertEqual(payload["meta"]["data_state"], "UNAVAILABLE")
        self.assertEqual(payload["meta"]["signal_state"], "UNAVAILABLE")
        self.assertFalse(payload["data"]["cvd_proxy"]["available"])
        self.assertEqual(payload["data"]["cvd_proxy"]["points"], [])
        self.assertEqual(payload["data"]["orderbook_l2"]["status"], "UNAVAILABLE")
        self.assertEqual(
            payload["data"]["orderbook_l2"]["reason"],
            "WS_STREAM_NOT_CONNECTED",
        )
        self.assertEqual(payload["data"]["pump_anomaly"]["level"], "UNAVAILABLE")

        self._seed_candles(canonical=False, count=20)
        legacy = self.client.get(self.url, {"symbol": self.pair.symbol})
        self.assertEqual(legacy.status_code, 200)
        legacy_payload = self._envelope(legacy)
        self.assertEqual(legacy_payload["meta"]["data_state"], "UNAVAILABLE")
        self.assertFalse(legacy_payload["data"]["cvd_proxy"]["available"])
        self.assertEqual(
            legacy_payload["data"]["pump_anomaly"]["level"], "UNAVAILABLE",
        )

    def test_microstructure_admitted_candles_cvd_and_pump(self):
        self._seed_candles(canonical=True, count=20, spike=True)
        self.client.force_login(self.staff)
        response = self.client.get(
            self.url, {"symbol": self.pair.symbol, "timeframe": "1h"},
        )
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        self.assertEqual(payload["meta"]["data_state"], "TRUSTED")
        data = payload["data"]
        l2 = data["orderbook_l2"]
        self.assertFalse(l2["available"])
        self.assertEqual(l2["status"], "UNAVAILABLE")
        self.assertFalse(l2["stream_connected"])
        self.assertEqual(l2["transport"], "POLLING_FALLBACK")
        self.assertEqual(l2["reason"], "WS_STREAM_NOT_CONNECTED")
        self.assertNotIn("bids", l2)
        self.assertNotIn("asks", l2)

        cvd = data["cvd_proxy"]
        self.assertTrue(cvd["available"])
        self.assertEqual(cvd["source"], "ADMITTED_CANDLE_PROXY")
        self.assertLessEqual(len(cvd["points"]), 30)
        self.assertGreater(cvd["latest_delta"], 0)
        self.assertIsNotNone(cvd["cumulative_cvd"])

        pump = data["pump_anomaly"]
        self.assertIn(pump["level"], ("ELEVATED", "EXTREME"))
        self.assertGreater(pump["volume_zscore"], 2.0)
        self.assertGreaterEqual(pump["range_expansion_ratio"], 2.0)
        self.assertEqual(payload["meta"]["signal_state"], "SIGNAL_PRESENT")

    def test_microstructure_static_invariants(self):
        root = Path(__file__).resolve().parents[2]
        js = (root / "static" / "js" / "spa" / "shell.js").read_text(
            encoding="utf-8",
        )
        for token in (
            "spaMicrostructurePanel", "deskMicrostructureUrl",
            "/api/spa/desk/microstructure/", "orderbook_l2", "cvd_proxy",
            "WS_STREAM_NOT_CONNECTED", "currentMicroToken",
            "AbortController", "requestToken", "textContent",
        ):
            self.assertIn(token, js)
        for sink in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(sink, js)


class SpaShellPortfolioOwnerScopeTests(TestCase):
    """M-10 Phase B1a: SPA Portfolio owner scoping regressions."""

    def setUp(self):
        from apps.strategies.models import (
            BacktestResult,
            Portfolio,
            PortfolioMembership,
            Strategy,
            StrategyReturnObservation,
            StrategyVersion,
        )
        self.staff = User.objects.create_user(
            "b1a_staff", password="x", is_staff=True,
        )
        self.user = User.objects.create_user("b1a_user", password="x")
        self.other = User.objects.create_user("b1a_other", password="x")
        self.account = ExchangeAccount.objects.create(
            user=self.user, name="B1A Account", exchange_id="bybit",
            balance_usdt=Decimal("1000"), is_testnet=True, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol="BTC/USDT:USDT",
            base_asset="BTC", quote_asset="USDT", is_active=True,
        )
        SystemGlobalSettings.objects.create()

        # Portfolios: one owned by self.user, one by self.other, one legacy NULL
        self.own_portfolio = Portfolio.objects.create(
            name="B1A Own Portfolio", owner=self.user,
            status="ACTIVE", const_weight_max=Decimal("0.40"),
            min_strategies=1,
        )
        self.other_portfolio = Portfolio.objects.create(
            name="B1A Other Portfolio", owner=self.other,
            status="ACTIVE", const_weight_max=Decimal("0.40"),
            min_strategies=1,
        )
        self.legacy_portfolio = Portfolio.objects.create(
            name="B1A Legacy Portfolio", owner=None,
            status="ACTIVE", const_weight_max=Decimal("0.40"),
            min_strategies=1,
        )

        # Strategy + version + membership for own portfolio
        self.strategy = Strategy.objects.create(
            key="b1a_strategy", name="B1A Strategy",
        )
        self.version = StrategyVersion.objects.create(
            strategy=self.strategy, version_number=1,
            status=StrategyVersion.STATUS_ACTIVE, config_hash="a" * 64,
        )
        PortfolioMembership.objects.create(
            portfolio=self.own_portfolio,
            strategy_version=self.version,
            weight_pct=Decimal("40.00"),
        )
        # Strategy + version + membership for other portfolio
        self.other_strategy = Strategy.objects.create(
            key="b1a_other_strategy", name="B1A Other Strategy",
        )
        self.other_version = StrategyVersion.objects.create(
            strategy=self.other_strategy, version_number=1,
            status=StrategyVersion.STATUS_ACTIVE, config_hash="b" * 64,
        )
        PortfolioMembership.objects.create(
            portfolio=self.other_portfolio,
            strategy_version=self.other_version,
            weight_pct=Decimal("40.00"),
        )
        self.url_mode = "/api/spa/mode/portfolio/"
        self.url_mc = "/api/spa/portfolio/monte-carlo/"

    def _envelope(self, response, *, expected_ok=True):
        self.assertEqual(
            response["Content-Type"].split(";")[0], "application/json",
        )
        payload = json.loads(response.content.decode("utf-8"))
        self.assertIs(payload["ok"], expected_ok)
        self.assertEqual(
            payload["meta"]["contract_version"], SPA_CONTRACT_VERSION,
        )
        return payload

    def _seed_observations(self, version, count=25):
        from datetime import timedelta
        from django.utils import timezone
        from apps.strategies.models import (
            BacktestResult,
            StrategyReturnObservation,
        )
        backtest = BacktestResult.objects.create(
            pair=self.pair, strategy=version.strategy.key,
            version=version, timeframe="1h",
        )
        start = timezone.now().replace(
            minute=0, second=0, microsecond=0,
        ) - timedelta(hours=count)
        for index in range(count):
            net_return = (
                Decimal("0.0100") if index % 2 == 0
                else Decimal("-0.0050")
            )
            equity_before = Decimal("100") + Decimal(index)
            equity_after = equity_before * (Decimal("1") + net_return)
            StrategyReturnObservation.objects.create(
                strategy_version=version,
                backtest_result=backtest,
                pair=self.pair,
                timestamp=start + timedelta(hours=index),
                period="1h",
                net_return=net_return,
                equity_before=equity_before,
                equity_after=equity_after,
            )
        return count

    def test_portfolio_list_count_owner_scoping(self):
        # Non-staff: only own portfolio visible
        self.client.force_login(self.user)
        response = self.client.get(self.url_mode)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        portfolio_names = [p["name"] for p in data["portfolios"]]
        self.assertIn("B1A Own Portfolio", portfolio_names)
        self.assertNotIn("B1A Other Portfolio", portfolio_names)
        self.assertNotIn("B1A Legacy Portfolio", portfolio_names)
        # portfolio_count should be 1 (only own)
        self.assertEqual(data["portfolio_count"], 1)

        # Staff: all portfolios visible
        self.client.force_login(self.staff)
        response = self.client.get(self.url_mode)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        portfolio_names = [p["name"] for p in data["portfolios"]]
        self.assertIn("B1A Own Portfolio", portfolio_names)
        self.assertIn("B1A Other Portfolio", portfolio_names)
        self.assertIn("B1A Legacy Portfolio", portfolio_names)
        self.assertEqual(data["portfolio_count"], 3)

    def test_monte_carlo_portfolio_id_owner_scoping(self):
        # Non-staff accessing another user's portfolio -> 404
        self.client.force_login(self.user)
        response = self.client.get(
            self.url_mc, {"portfolio_id": str(self.other_portfolio.pk)},
        )
        self.assertEqual(response.status_code, 404)
        payload = self._envelope(response, expected_ok=False)
        self.assertEqual(payload["data"]["error"], "Портфель не найден.")

        # Non-staff accessing legacy NULL portfolio -> 404
        response = self.client.get(
            self.url_mc, {"portfolio_id": str(self.legacy_portfolio.pk)},
        )
        self.assertEqual(response.status_code, 404)
        payload = self._envelope(response, expected_ok=False)
        self.assertEqual(payload["data"]["error"], "Портфель не найден.")

        # Non-staff accessing own portfolio -> not 404 (may be 200 with insufficient data)
        response = self.client.get(
            self.url_mc, {"portfolio_id": str(self.own_portfolio.pk)},
        )
        self.assertEqual(response.status_code, 200)

        # Staff accessing any portfolio -> not owner-rejected
        self.client.force_login(self.staff)
        for pid in (
            self.own_portfolio.pk, self.other_portfolio.pk,
            self.legacy_portfolio.pk,
        ):
            response = self.client.get(self.url_mc, {"portfolio_id": str(pid)})
            self.assertEqual(response.status_code, 200)

    def test_monte_carlo_no_portfolio_id_owner_scoping(self):
        # Seed observations for own portfolio's version
        self._seed_observations(self.version, count=25)
        # Seed observations for other portfolio's version (should NOT be visible to self.user)
        self._seed_observations(self.other_version, count=25)

        # Non-staff without portfolio_id: only own observations visible
        self.client.force_login(self.user)
        response = self.client.get(self.url_mc)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        # Should have 25 samples (only own), not 50 (own + other)
        self.assertEqual(data["sample_size"], 25)
        self.assertIs(data["available"], True)

        # Staff without portfolio_id: global observations visible (50 samples)
        self.client.force_login(self.staff)
        response = self.client.get(self.url_mc)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        self.assertEqual(data["sample_size"], 50)
        self.assertIs(data["available"], True)

    def test_monte_carlo_nonstaff_no_accessible_portfolios_fail_closed(self):
        # Create a user with no portfolios
        self.no_portfolio_user = User.objects.create_user(
            "b1a_no_portfolio", password="x",
        )
        # Seed observations for other users' portfolios
        self._seed_observations(self.other_version, count=25)

        self.client.force_login(self.no_portfolio_user)
        response = self.client.get(self.url_mc)
        self.assertEqual(response.status_code, 200)
        payload = self._envelope(response)
        data = payload["data"]
        # Should be fail-closed: no accessible portfolios -> no observations
        self.assertIs(data["available"], False)
        self.assertEqual(data["reason"], "INSUFFICIENT_OBSERVATIONS")
        self.assertEqual(data["sample_size"], 0)

    def test_unsaved_user_fail_closed_no_exception(self):
        """M-10 B1a correction: unsaved user (id=None) must fail closed."""
        from django.test import RequestFactory
        from apps.core.spa_shell import (
            _accessible_portfolios_queryset,
            _monte_carlo_returns,
        )

        factory = RequestFactory()

        # Unsaved non-staff user
        unsaved_user = User(username="unsaved", password="x")
        self.assertIsNone(unsaved_user.id)
        self.assertTrue(unsaved_user.is_authenticated)
        self.assertFalse(unsaved_user.is_staff)

        request = factory.get("/api/spa/portfolio/monte-carlo/")
        request.user = unsaved_user

        # _accessible_portfolios_queryset must return empty, not raise
        qs = _accessible_portfolios_queryset(request)
        self.assertEqual(list(qs), [])

        # _monte_carlo_returns must not raise, must return empty/fail-closed
        returns, source_kind, observation_error = _monte_carlo_returns(
            request, None,
        )
        self.assertEqual(returns, [])
        self.assertEqual(source_kind, "STRATEGY_RETURN_OBSERVATION")

        # Unsaved staff user must also fail closed (no global access)
        unsaved_staff = User(username="unsaved_staff", password="x", is_staff=True)
        self.assertIsNone(unsaved_staff.id)
        self.assertTrue(unsaved_staff.is_authenticated)
        self.assertTrue(unsaved_staff.is_staff)

        request.user = unsaved_staff
        qs = _accessible_portfolios_queryset(request)
        self.assertEqual(list(qs), [])

        returns, source_kind, observation_error = _monte_carlo_returns(
            request, None,
        )
        self.assertEqual(returns, [])

    def test_anonymous_user_fail_closed(self):
        """M-10 B1a correction: anonymous user must fail closed."""
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory
        from apps.core.spa_shell import (
            _accessible_portfolios_queryset,
            _monte_carlo_returns,
        )

        factory = RequestFactory()
        request = factory.get("/api/spa/portfolio/monte-carlo/")
        request.user = AnonymousUser()

        qs = _accessible_portfolios_queryset(request)
        self.assertEqual(list(qs), [])

        returns, source_kind, observation_error = _monte_carlo_returns(
            request, None,
        )
        self.assertEqual(returns, [])

    def test_none_user_fail_closed(self):
        """M-10 B1a correction: request with no user attribute must fail closed."""
        from django.test import RequestFactory
        from apps.core.spa_shell import (
            _accessible_portfolios_queryset,
            _monte_carlo_returns,
        )

        factory = RequestFactory()
        request = factory.get("/api/spa/portfolio/monte-carlo/")
        # Simulate a request with no user set at all
        if hasattr(request, "user"):
            del request.user

        qs = _accessible_portfolios_queryset(request)
        self.assertEqual(list(qs), [])

        returns, source_kind, observation_error = _monte_carlo_returns(
            request, None,
        )
        self.assertEqual(returns, [])
