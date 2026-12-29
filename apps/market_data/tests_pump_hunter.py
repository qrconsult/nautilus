import re
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount
from apps.market_data.models import MoveEvent

URL = "/pump-hunter/"


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(user=user, name=name,
                                          exchange_id=exchange_id)


def _move(account, symbol, alerted_at, stage="early", observation=None,
          control=None, finished=True):
    return MoveEvent.objects.create(
        account=account, symbol=symbol, alerted_at=alerted_at, stage=stage,
        evidence={"symbol": symbol, "stage": stage, "reason": "r"},
        observation=observation if observation is not None else {},
        control=control if control is not None else {},
        finished=finished)


class PumpHunterAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("ph_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("ph_user", password="x")
        self.superuser = User.objects.create_superuser("ph_super", "s@e.com", "x")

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


class PumpHunterContentTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "ph_staff_content", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "Test Bybit")
        self.now = timezone.now()

    def _components(self, resp):
        return {c["name"]: c for c in resp.context["components"]}

    def test_empty_state_no_false_signals(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        stats = resp.context["stats"]
        self.assertEqual(stats["total"], 0)
        self.assertEqual(resp.context["events"], [])
        comp = self._components(resp)
        self.assertEqual(comp["MoveTracker (MoveEvent / MoveScan)"]["status"], "MISSING")
        self.assertEqual(comp["Pre-pump (pre_pump.py)"]["status"], "UNAVAILABLE")
        self.assertEqual(
            comp["Order-flow / CVD (order_flow.py, ORDER_FLOW_V1)"]["status"],
            "UNAVAILABLE")
        self.assertEqual(comp["LiquidityHunter (LiquidityHunterEvent)"]["status"],
                         "MISSING")
        self.assertContains(resp, "UNAVAILABLE")
        self.assertContains(resp, "MISSING")

    def test_classification_and_outcomes(self):
        _move(self.acc, "AAA/USDT:USDT", self.now - timedelta(minutes=5), "early",
              {"status": "hit", "hit_seconds": 120, "peak": 6.5, "drawdown": -1.0},
              {"status": "hit"}, True)
        _move(self.acc, "BBB/USDT:USDT", self.now - timedelta(minutes=10), "early",
              {"status": "miss"}, {"status": "miss"}, True)
        _move(self.acc, "CCC/USDT:USDT", self.now - timedelta(minutes=15), "impulse",
              {"status": "thin"}, {"status": "thin"}, True)
        _move(self.acc, "DDD/USDT:USDT", self.now - timedelta(minutes=20), "impulse",
              {"status": "missing"}, {"status": "missing"}, True)
        _move(self.acc, "EEE/USDT:USDT", self.now - timedelta(minutes=25), "impulse",
              {}, {}, False)
        resp = self.client.get(URL)
        s = resp.context["stats"]
        self.assertEqual(s["total"], 5)
        self.assertEqual(s["finished"], 4)
        self.assertEqual(s["by_stage"], {"early": 2, "impulse": 3})
        self.assertEqual(s["by_outcome"],
                         {"hit": 1, "miss": 1, "thin": 1, "missing": 1, "none": 1})
        self.assertEqual(s["paired"], 2)
        self.assertEqual(s["obs_hits"], 1)
        self.assertEqual(s["control_hits"], 1)
        self.assertEqual(s["hit_seconds_avg"], 120)
        self.assertEqual(s["hit_seconds_max"], 120)
        rows = resp.context["matrix_rows"]
        self.assertEqual(rows[0]["cells"], [1, 1, 0, 0, 0])
        self.assertEqual(rows[1]["cells"], [0, 0, 1, 1, 1])
        events = resp.context["events"]
        self.assertEqual(len(events), 5)
        first = events[0]
        self.assertEqual(first["symbol"], "AAA/USDT:USDT")
        self.assertEqual(first["outcome"], "hit")
        self.assertEqual(first["outcome_label"], "подтверждено (+5% в окне)")
        self.assertEqual(first["stage_label"], "потенциальный ранний сигнал")
        self.assertTrue(first["details_url"].startswith(
            "/signals/?account_id=%d&fragment=moves#move-%d" % (self.acc.pk, first["id"])))

    def test_filters(self):
        _move(self.acc, "AAA/USDT:USDT", self.now - timedelta(minutes=5), "early",
              {"status": "hit"})
        _move(self.acc, "BBB/USDT:USDT", self.now - timedelta(minutes=10), "impulse",
              {"status": "miss"})
        _move(self.acc, "CCC/USDT:USDT", self.now - timedelta(minutes=15), "impulse",
              {"status": "miss"})

        resp = self.client.get(URL, {"stage": "impulse"})
        self.assertEqual({e["symbol"] for e in resp.context["events"]},
                         {"BBB/USDT:USDT", "CCC/USDT:USDT"})
        self.assertEqual(resp.context["events_matched"], 2)
        self.assertEqual(resp.context["events_shown"], 2)
        self.assertContains(resp, "показано 2 из 2")
        resp = self.client.get(URL, {"outcome": "hit"})
        self.assertEqual([e["symbol"] for e in resp.context["events"]],
                         ["AAA/USDT:USDT"])
        resp = self.client.get(URL, {"outcome": "miss"})
        self.assertEqual(len(resp.context["events"]), 2)
        resp = self.client.get(URL, {"symbol": "CCC"})
        self.assertEqual([e["symbol"] for e in resp.context["events"]],
                         ["CCC/USDT:USDT"])
        resp = self.client.get(URL, {"exchange": "bybit"})
        self.assertEqual(len(resp.context["events"]), 3)
        self.assertEqual(resp.context["filters"]["exchange"], "bybit")
        # invalid values ignored, page still 200
        resp = self.client.get(URL, {"stage": "bogus", "outcome": "x",
                                     "exchange": "nope"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["filters"]["stage"], "")
        self.assertEqual(resp.context["filters"]["outcome"], "")
        self.assertEqual(resp.context["filters"]["exchange"], "")

    def test_read_only(self):
        _move(self.acc, "AAA/USDT:USDT", self.now, "early", {"status": "hit"})
        before = (MoveEvent.objects.count(), SystemGlobalSettings.objects.count())
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        after = (MoveEvent.objects.count(), SystemGlobalSettings.objects.count())
        self.assertEqual(before, after)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_internal_links_resolve(self):
        _move(self.acc, "AAA/USDT:USDT", self.now - timedelta(minutes=5), "early",
              {"status": "hit"})
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                 if not h.startswith("/static/")}
        self.assertTrue(hrefs)
        for href in hrefs:
            resolve(href.split("?", 1)[0].split("#", 1)[0])
