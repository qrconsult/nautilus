import re
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.core import config_profiles as cp
from apps.core.models import ResearchConfigAudit, ResearchConfigProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import CarrySnapshot

URL = "/config-profiles/"


def _custom_weights(edge=0.30, confirmation=0.05):
    w = dict(cp.DEFAULT_RANKING_WEIGHTS)
    w["edge"] = edge
    w["confirmation"] = confirmation
    return w


class ConfigProfileValidationTests(TestCase):
    def test_default_weights_valid(self):
        clean, errors = cp.validate_ranking_config(
            {"weights": cp.DEFAULT_RANKING_WEIGHTS})
        self.assertEqual(errors, [])
        self.assertEqual(set(clean["weights"]), set(cp.RANKING_FACTOR_CODES))
        self.assertAlmostEqual(sum(clean["weights"].values()), 1.0, places=9)
        h1 = cp.config_hash(clean)
        h2 = cp.config_hash({"weights": dict(cp.DEFAULT_RANKING_WEIGHTS)})
        self.assertEqual(len(h1), 64)
        self.assertEqual(h1, h2)

    def test_rejects_unknown_keys_and_bad_schema(self):
        _, errs = cp.validate_ranking_config({"weights": _custom_weights(),
                                              "execution_mode": "LIVE"})
        self.assertTrue(any("Недопустимые ключи" in e for e in errs))
        _, errs = cp.validate_ranking_config([])
        self.assertTrue(errs)
        _, errs = cp.validate_ranking_config({})
        self.assertTrue(errs)
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w.pop("edge")
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("Отсутствуют" in e for e in errs))
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["extra_factor"] = 0.0
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("Неизвестные факторы" in e for e in errs))

    def test_rejects_values_out_of_range_non_numeric_and_bad_sum(self):
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["edge"] = 0.80
        w["confirmation"] = -0.20
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(errs)
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["edge"] = True
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("должен быть числом" in e for e in errs))
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["edge"] = "abc"
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("должен быть числом" in e for e in errs))
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["edge"] = 0.26  # sum becomes 1.01
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("Сумма весов" in e for e in errs))
        w = dict(cp.DEFAULT_RANKING_WEIGHTS)
        w["edge"] = 0.0
        w["confirmation"] = 0.20  # sum ok but zero edge below MIN
        _, errs = cp.validate_ranking_config({"weights": w})
        self.assertTrue(any("вне диапазона" in e for e in errs))
        _, errs = cp.validate_ranking_config({"weights": {"edge": float("nan")}})
        self.assertTrue(errs)


class ConfigProfileServiceTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "cp_staff", password="x", is_staff=True)

    def test_create_activate_versions_and_audit(self):
        p1, errs = cp.create_profile_version(
            cp.KEY_RANKING_WEIGHTS, {"weights": _custom_weights()},
            self.staff, "v1 test")
        self.assertEqual(errs, [])
        self.assertEqual(p1.version, 1)
        self.assertFalse(p1.is_active)
        self.assertEqual(len(p1.config_hash), 64)
        self.assertEqual(p1.created_by, self.staff)
        self.assertEqual(
            ResearchConfigAudit.objects.filter(profile=p1, action="CREATE").count(), 1)
        # no active profile -> spec default
        weights, info = cp.get_active_ranking_weights()
        self.assertEqual(weights, cp.DEFAULT_RANKING_WEIGHTS)
        self.assertFalse(info["active"])
        self.assertEqual(info["source"], "spec_default")

        p2, errs = cp.create_profile_version(
            cp.KEY_RANKING_WEIGHTS, {"weights": cp.DEFAULT_RANKING_WEIGHTS},
            self.staff, "v2 default")
        self.assertEqual(errs, [])
        self.assertEqual(p2.version, 2)

        _, errs = cp.activate_profile(p1.pk, self.staff)
        self.assertEqual(errs, [])
        p1.refresh_from_db()
        self.assertTrue(p1.is_active)
        self.assertEqual(ResearchConfigAudit.objects.filter(
            profile=p1, action="ACTIVATE").count(), 1)
        weights, info = cp.get_active_ranking_weights()
        self.assertEqual(weights["edge"], 0.30)
        self.assertEqual(weights["confirmation"], 0.05)
        self.assertTrue(info["active"])
        self.assertEqual(info["version"], 1)

        _, errs = cp.activate_profile(p2.pk, self.staff)
        self.assertEqual(errs, [])
        p1.refresh_from_db()
        p2.refresh_from_db()
        self.assertFalse(p1.is_active)
        self.assertTrue(p2.is_active)
        self.assertEqual(ResearchConfigProfile.objects.filter(
            key=cp.KEY_RANKING_WEIGHTS, is_active=True).count(), 1)
        self.assertEqual(ResearchConfigAudit.objects.filter(
            profile=p1, action="DEACTIVATE").count(), 1)
        self.assertEqual(ResearchConfigAudit.objects.filter(
            profile=p2, action="ACTIVATE").count(), 1)

    def test_create_rejects_bad_config_and_key(self):
        p, errs = cp.create_profile_version(
            cp.KEY_RANKING_WEIGHTS, {"weights": {"edge": 1.0}},
            self.staff, "")
        self.assertIsNone(p)
        self.assertTrue(errs)
        p, errs = cp.create_profile_version("other", {"weights": {}}, self.staff)
        self.assertIsNone(p)
        self.assertTrue(errs)
        self.assertEqual(ResearchConfigProfile.objects.count(), 0)

    def test_activate_missing_and_tampered(self):
        p, _ = cp.create_profile_version(
            cp.KEY_RANKING_WEIGHTS, {"weights": _custom_weights()}, self.staff)
        _, errs = cp.activate_profile(999999, self.staff)
        self.assertTrue(errs)
        ResearchConfigProfile.objects.filter(pk=p.pk).update(
            config={"weights": {"edge": 1.0}})
        _, errs = cp.activate_profile(p.pk, self.staff)
        self.assertTrue(errs)
        p.refresh_from_db()
        self.assertFalse(p.is_active)

    def test_invalid_active_profile_rejected_on_read(self):
        # simulate tampered/legacy row that bypassed the service
        ResearchConfigProfile.objects.create(
            key=cp.KEY_RANKING_WEIGHTS, version=1,
            config={"weights": _custom_weights(), "unexpected": 1},
            config_hash="0" * 64, is_active=True,
        )
        weights, info = cp.get_active_ranking_weights()
        self.assertEqual(weights, cp.DEFAULT_RANKING_WEIGHTS)
        self.assertFalse(info["active"])
        self.assertTrue(info["errors"])
        self.assertIn("rejected", info["source"])


class ConfigProfileAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "cp_staff_acc", password="x", is_staff=True)
        self.user = User.objects.create_user("cp_user_acc", password="x")
        self.superuser = User.objects.create_superuser(
            "cp_super_acc", "s@e.com", "x")

    def test_anonymous_redirects_to_login(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_regular_user_forbidden(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)
        resp = self.client.post(URL, {"action": "create"})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(ResearchConfigProfile.objects.count(), 0)

    def test_staff_and_superuser_get_200(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_csrf_required_for_post(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)
        data = {"action": "create", "note": "csrf"}
        for code, val in cp.DEFAULT_RANKING_WEIGHTS.items():
            data["w_" + code] = val
        resp = csrf_client.post(URL, data)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(ResearchConfigProfile.objects.count(), 0)
        # with token from GET the same POST works
        resp = csrf_client.get(URL)
        token = resp.cookies["csrftoken"].value
        data["csrfmiddlewaretoken"] = token
        resp = csrf_client.post(URL, data)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(ResearchConfigProfile.objects.count(), 1)


class ConfigProfileUITests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "cp_staff_ui", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def _post_data(self, weights=None, action="create", note="ui test"):
        weights = weights or _custom_weights()
        data = {"action": action, "note": note}
        for code in cp.RANKING_FACTOR_CODES:
            data["w_" + code] = weights.get(code)
        return data

    def test_create_invalid_and_activate_flow(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Configuration Profiles")
        self.assertContains(resp, "Профилей ещё нет")

        # invalid sum -> 200, no profile, errors shown
        bad = dict(cp.DEFAULT_RANKING_WEIGHTS)
        bad["edge"] = 0.40
        resp = self.client.post(URL, self._post_data(bad))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["errors"])
        self.assertEqual(ResearchConfigProfile.objects.count(), 0)
        self.assertContains(resp, "Сумма весов")

        # valid create -> redirect, inactive version, audit
        resp = self.client.post(URL, self._post_data())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("ok=created", resp["Location"])
        p = ResearchConfigProfile.objects.get(key=cp.KEY_RANKING_WEIGHTS)
        self.assertEqual(p.version, 1)
        self.assertFalse(p.is_active)
        self.assertEqual(p.created_by, self.staff)
        self.assertEqual(ResearchConfigAudit.objects.filter(
            action="CREATE", actor=self.staff).count(), 1)

        resp = self.client.get(URL + "?ok=created")
        self.assertContains(resp, "Новая версия профиля создана")
        self.assertContains(resp, "inactive")
        self.assertContains(resp, p.config_hash[:12])

        # activate -> redirect, active, audit
        resp = self.client.post(URL, {"action": "activate", "profile_id": p.pk})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("ok=activated", resp["Location"])
        p.refresh_from_db()
        self.assertTrue(p.is_active)
        self.assertEqual(ResearchConfigAudit.objects.filter(
            action="ACTIVATE", actor=self.staff).count(), 1)
        resp = self.client.get(URL + "?ok=activated")
        self.assertContains(resp, "ACTIVE")
        self.assertContains(resp, "ACTIVATE")

        # unknown action rejected
        resp = self.client.post(URL, {"action": "nonsense"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["errors"])

        # invalid profile id rejected
        resp = self.client.post(URL, {"action": "activate", "profile_id": "abc"})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["errors"])

    def test_post_cannot_touch_protected_settings(self):
        before_gs = SystemGlobalSettings.objects.count()
        data = self._post_data()
        # attacker-supplied protected-looking fields are ignored
        data.update({"min_deflated_sharpe": "0.1", "execution_mode": "LIVE",
                     "allow_live_trading": "True", "key": "other",
                     "is_active": "True"})
        resp = self.client.post(URL, data)
        self.assertEqual(resp.status_code, 302)
        p = ResearchConfigProfile.objects.get()
        self.assertFalse(p.is_active)
        self.assertEqual(p.key, cp.KEY_RANKING_WEIGHTS)
        self.assertEqual(SystemGlobalSettings.objects.count(), before_gs)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)
        self.assertEqual(
            set(p.config.keys()), {"weights"})

    def test_ranking_uses_active_profile_and_shows_it(self):
        p, errs = cp.create_profile_version(
            cp.KEY_RANKING_WEIGHTS, {"weights": _custom_weights()},
            self.staff, "ranking integration")
        self.assertEqual(errs, [])
        cp.activate_profile(p.pk, self.staff)
        acc = ExchangeAccount.objects.create(
            user=self.staff, name="Test", exchange_id="bybit")
        now = timezone.now()
        for i in range(6):
            sym = chr(ord("A") + i) * 3 + "/USDT:USDT"
            pair = TradingPair.objects.create(
                exchange=acc, symbol=sym, base_asset=sym[:3],
                quote_asset="USDT", is_active=True)
            CarrySnapshot.objects.create(
                pair=pair, timestamp=now, funding_rate=Decimal("0.0001"),
                interval_hours=8, gross_apr_pct=Decimal(str(i + 1)),
                net_apr_pct=Decimal(str(i + 1)), is_actionable=True)
        resp = self.client.get("/opportunity-ranking/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["weights"]["edge"], 0.30)
        self.assertEqual(resp.context["weights"]["confirmation"], 0.05)
        self.assertAlmostEqual(resp.context["weights_sum"], 1.0, places=6)
        self.assertTrue(resp.context["profile_info"]["active"])
        self.assertEqual(resp.context["profile_info"]["version"], 1)
        self.assertContains(resp, "профиль v1")
        self.assertContains(resp, "config-profiles")
        # gate semantics unchanged: fresh rows active, S recomputed with profile weights
        rows = resp.context["classes"][0]["active"]
        self.assertEqual(len(rows), 6)
        top = rows[0]
        self.assertEqual(top["gate"], 1)
        s = sum(resp.context["weights"][c] * top["factors"][c]["r"]
                for c in resp.context["factor_order"]
                if top["factors"][c]["r"] is not None)
        self.assertAlmostEqual(top["s"], s, places=5)

    def test_internal_links_resolve(self):
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                 if not h.startswith("/static/")}
        self.assertTrue(hrefs)
        for href in hrefs:
            resolve(href.split("?", 1)[0].split("#", 1)[0])
