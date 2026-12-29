import re

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import SignalPlanLink, Strategy, StudioStrategy

URL = "/strategy-management/"
ENGINE = [
    "trend_breakout", "volatility_squeeze", "mean_reversion",
    "triple_supertrend", "moderate_trend", "funding_squeeze",
    "wave_reversal", "ema_supertrend", "studio_rules",
]


class StrategyManagementAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("sm_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("sm_user", password="x")
        self.superuser = User.objects.create_superuser("sm_super", "s@e.com", "x")

    def test_anonymous_redirects_to_login(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_regular_user_forbidden(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_staff_and_superuser_get_200(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_non_get_methods_not_allowed(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(URL).status_code, 405)
        self.assertEqual(self.client.put(URL).status_code, 405)
        self.assertEqual(self.client.patch(URL).status_code, 405)
        self.assertEqual(self.client.delete(URL).status_code, 405)


class StrategyManagementContentTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "sm_staff_content", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def test_engine_catalog(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        rows = {r["name"]: r for r in resp.context["engine_rows"]}
        self.assertEqual(sorted(rows), sorted(ENGINE))
        tb = rows["trend_breakout"]
        self.assertTrue(tb["in_all"])
        self.assertEqual(tb["warmup"], 220)
        self.assertEqual(tb["grid"], 16)
        mr = rows["mean_reversion"]
        self.assertEqual(mr["warmup"], 50)
        self.assertEqual(mr["grid"], 8)
        self.assertFalse(rows["wave_reversal"]["in_all"])
        self.assertIsNone(rows["studio_rules"]["grid"])
        fs = rows["funding_squeeze"]
        self.assertEqual(fs["grid"], 256)
        self.assertIn("108", fs["note"])

    def test_studio_rows_without_import_side_effects(self):
        self.assertEqual(StudioStrategy.objects.count(), 0)
        resp = self.client.get(URL)
        # GET must not import default Studio presets (ORM-only read)
        self.assertEqual(StudioStrategy.objects.count(), 0)
        self.assertEqual(resp.context["studio_rows"], [])
        StudioStrategy.objects.create(
            id="custom_x",
            config={"name": "Test Recipe", "timeframe": "4h",
                    "rules": {"ema_trend": {"enabled": True},
                              "rsi": {"enabled": False}}},
            config_hash="a" * 64, builtin=False, is_active=True, version=2)
        resp = self.client.get(URL)
        rows = resp.context["studio_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Test Recipe")
        self.assertTrue(rows[0]["active"])
        self.assertEqual(rows[0]["timeframe"], "4h")
        self.assertEqual(rows[0]["rules_total"], 2)
        self.assertEqual(rows[0]["rules_enabled"], 1)
        self.assertEqual(resp.context["studio_active"], 1)

    def test_b1_and_watchlist(self):
        acc = ExchangeAccount.objects.create(
            user=self.staff, name="Test", exchange_id="bybit")
        pair = TradingPair.objects.create(
            exchange=acc, symbol="AAA/USDT:USDT", base_asset="AAA",
            quote_asset="USDT", is_active=True)
        Strategy.objects.create(key="demo_strategy", name="Demo")
        SignalPlanLink.objects.create(
            pair=pair, strategy="trend_breakout", timeframe="1d",
            priority=1, is_enabled=True, note="n")
        resp = self.client.get(URL)
        b1 = resp.context["b1"]
        self.assertEqual(b1["count_strategy"], 1)
        self.assertEqual(b1["count_version"], 0)
        self.assertEqual(b1["versions"], [])
        wl = resp.context["watchlist"]
        self.assertEqual(wl["total"], 1)
        self.assertEqual(wl["enabled"], 1)
        self.assertEqual(wl["rows"][0]["pair"], "AAA/USDT:USDT")
        self.assertEqual(wl["rows"][0]["strategy"], "trend_breakout")

    def test_read_only(self):
        before = (StudioStrategy.objects.count(), Strategy.objects.count(),
                  SignalPlanLink.objects.count(),
                  SystemGlobalSettings.objects.count())
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        after = (StudioStrategy.objects.count(), Strategy.objects.count(),
                 SignalPlanLink.objects.count(),
                 SystemGlobalSettings.objects.count())
        self.assertEqual(before, after)

    def test_internal_links_resolve(self):
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                 if not h.startswith("/static/")}
        self.assertTrue(hrefs)
        for href in hrefs:
            resolve(href.split("?", 1)[0].split("#", 1)[0])
