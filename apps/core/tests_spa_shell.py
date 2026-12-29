"""Tests for Stage 3 SPA-1 read-only shell and API envelope."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path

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

