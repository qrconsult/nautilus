import re
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, MoveEvent

URL = "/asset-risk/"


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(user=user, name=name,
                                          exchange_id=exchange_id)


def _pair(account, symbol):
    return TradingPair.objects.create(
        exchange=account, symbol=symbol, base_asset=symbol.split("/")[0],
        quote_asset="USDT", is_active=True)


def _move(account, symbol, alerted_at, evidence=None, observation=None):
    return MoveEvent.objects.create(
        account=account, symbol=symbol, alerted_at=alerted_at, stage="early",
        evidence=evidence if evidence is not None else {},
        observation=observation if observation is not None else {},
        control={}, finished=True)


def _candle(pair, ts, close="100", volume="100"):
    c = Decimal(close)
    return Candle.objects.create(pair=pair, timeframe="1h", timestamp=ts,
                                 open=c, high=c, low=c, close=c,
                                 volume=Decimal(volume))


class AssetRiskAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("ar_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("ar_user", password="x")
        self.superuser = User.objects.create_superuser("ar_super", "s@e.com", "x")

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


class AssetRiskStateTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "ar_staff_state", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "Test Bybit")
        self.now = timezone.now()

    def test_empty_db_no_false_signals(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["assets"], [])
        self.assertTrue(resp.context["assets_error"] is False)
        self.assertEqual(resp.context["confirmed_count"], 0)
        self.assertEqual(resp.context["counts"],
                         {"SUSPICIOUS": 0, "INSUFFICIENT_EVIDENCE": 0,
                          "NO_DATA": 0, "CONFIRMED": 0})
        # confirmed channels are explicitly unavailable, never "safe"
        self.assertTrue(all(s["status"] == "UNAVAILABLE"
                            for s in resp.context["confirmed_sources"]))
        src = {s["name"]: s for s in resp.context["sources"]}
        self.assertEqual(src["MoveEvent (evidence + observation)"]["status"],
                         "MISSING")
        self.assertEqual(src["MoveBookSnapshot"]["status"], "MISSING")
        self.assertEqual(src["MoveFeatureSnapshot"]["status"], "MISSING")
        self.assertEqual(src["LiquidityHunterEvent"]["status"], "MISSING")
        self.assertEqual(src["Candle (OHLCV)"]["status"], "MISSING")
        self.assertContains(resp, "нет данных")
        self.assertContains(resp, "UNAVAILABLE")
        self.assertContains(resp, "подтверждающие источники")

    def test_categories_and_flags(self):
        _move(self.acc, "BAD/USDT:USDT", self.now - timedelta(minutes=5),
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}},
              observation={"peak": 6.0, "drawdown": -4.0})
        _move(self.acc, "OK/USDT:USDT", self.now - timedelta(minutes=10),
              evidence={"depth_usd": 100000, "spread": 0.05,
                        "quote": {"turnover": 10000000}},
              observation={"peak": 1.0, "drawdown": -0.5})
        _move(self.acc, "EMPTY/USDT:USDT", self.now - timedelta(minutes=15))

        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        assets = {a["symbol"]: a for a in resp.context["assets"]}
        bad = assets["BAD/USDT:USDT"]
        self.assertEqual(bad["assessment"]["code"], "SUSPICIOUS")
        self.assertEqual({f["code"] for f in bad["flags"]},
                         {"thin_depth", "low_turnover", "pump_reversal"})
        self.assertEqual(bad["flag_count"], 3)
        self.assertEqual(assets["OK/USDT:USDT"]["assessment"]["code"],
                         "INSUFFICIENT_EVIDENCE")
        self.assertEqual(assets["EMPTY/USDT:USDT"]["assessment"]["code"],
                         "NO_DATA")
        self.assertEqual(resp.context["counts"],
                         {"SUSPICIOUS": 1, "INSUFFICIENT_EVIDENCE": 1,
                          "NO_DATA": 1, "CONFIRMED": 0})
        self.assertEqual(resp.context["confirmed_count"], 0)
        rules = {r["code"]: r["flagged"] for r in resp.context["rules"]}
        self.assertEqual(rules["thin_depth"], 1)
        self.assertEqual(rules["low_turnover"], 1)
        self.assertEqual(rules["pump_reversal"], 1)
        self.assertEqual(rules["deep_drawdown"], 0)
        self.assertEqual(rules["volume_spike"], 0)
        self.assertContains(resp, "подозрительные признаки")

    def test_threshold_boundaries(self):
        # exactly on threshold -> no flag for strict inequalities
        _move(self.acc, "EDGE/USDT:USDT", self.now,
              evidence={"depth_usd": 5000, "spread": 30.0,
                        "quote": {"turnover": 250000}},
              observation={"peak": 4.99, "drawdown": -3.0})
        resp = self.client.get(URL)
        a = resp.context["assets"][0]
        self.assertEqual(a["assessment"]["code"], "INSUFFICIENT_EVIDENCE")
        self.assertEqual(a["flags"], [])
        # deep drawdown alone + peak equal boundary
        _move(self.acc, "EDGE2/USDT:USDT", self.now - timedelta(minutes=1),
              evidence={"depth_usd": 5000, "spread": 30.0,
                        "quote": {"turnover": 250000}},
              observation={"peak": 5.0, "drawdown": -5.0})
        resp = self.client.get(URL)
        assets = {a["symbol"]: a for a in resp.context["assets"]}
        codes = {f["code"] for f in assets["EDGE2/USDT:USDT"]["flags"]}
        self.assertEqual(codes, {"deep_drawdown", "pump_reversal"})

    def test_filters(self):
        _move(self.acc, "AAA/USDT:USDT", self.now,
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}})
        _move(self.acc, "BBB/USDT:USDT", self.now,
              evidence={"depth_usd": 100000, "spread": 0.05,
                        "quote": {"turnover": 10000000}})
        resp = self.client.get(URL, {"symbol": "AAA"})
        self.assertEqual([a["symbol"] for a in resp.context["assets"]],
                         ["AAA/USDT:USDT"])
        resp = self.client.get(URL, {"category": "INSUFFICIENT_EVIDENCE"})
        self.assertEqual([a["symbol"] for a in resp.context["assets"]],
                         ["BBB/USDT:USDT"])
        resp = self.client.get(URL, {"category": "bogus"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["filters"]["category"], "")
        self.assertEqual(len(resp.context["assets"]), 2)

    def test_filter_counts_and_no_data_category(self):
        _move(self.acc, "AAA/USDT:USDT", self.now,
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}})
        _move(self.acc, "BBB/USDT:USDT", self.now)
        resp = self.client.get(URL, {"category": "SUSPICIOUS"})
        self.assertEqual(resp.context["assets_filtered_total"], 1)
        self.assertEqual(resp.context["assets_shown"], 1)
        self.assertEqual(len(resp.context["assets"]), 1)
        resp = self.client.get(URL, {"category": "NO_DATA"})
        self.assertEqual(resp.context["filters"]["category"], "NO_DATA")
        self.assertEqual([a["symbol"] for a in resp.context["assets"]],
                         ["BBB/USDT:USDT"])
        self.assertContains(resp, "показано 1 из 1")

    def test_detail_asset_without_candles(self):
        _move(self.acc, "AAA/USDT:USDT", self.now,
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}})
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT"})
        d = resp.context["detail"]
        self.assertTrue(d["requested"])
        self.assertTrue(d["found"])
        self.assertFalse(d["candles"]["found"])
        self.assertEqual(d["assessment"]["code"], "SUSPICIOUS")
        self.assertEqual({f["code"] for f in d["flags"]}, {"thin_depth", "low_turnover"})
        self.assertContains(resp, "Детальная проверка")

    def test_detail_unknown_symbol_no_data(self):
        resp = self.client.get(URL, {"symbol": "NOPE/USDT:USDT"})
        d = resp.context["detail"]
        self.assertTrue(d["requested"])
        self.assertFalse(d["found"])
        self.assertIn("нет данных", d["message"])
        self.assertEqual(d["assessment"]["code"], "NO_DATA")
        self.assertContains(resp, "NO_DATA")

    def test_detail_candle_volume_spike(self):
        pair = _pair(self.acc, "SPIKE/USDT:USDT")
        start = self.now - timedelta(hours=64)
        for i in range(64):
            vol = "100" if i < 40 else "1000"
            _candle(pair, start + timedelta(hours=i), close="100", volume=vol)
        resp = self.client.get(URL, {"symbol": "SPIKE/USDT:USDT"})
        d = resp.context["detail"]
        self.assertTrue(d["found"])
        self.assertTrue(d["candles"]["found"])
        self.assertEqual(d["candles"]["bars"], 64)
        self.assertGreater(d["candles"]["metrics"]["volume_spike_ratio"], 5)
        self.assertEqual({f["code"] for f in d["flags"]}, {"volume_spike"})
        self.assertEqual(d["assessment"]["code"], "SUSPICIOUS")

    def test_detail_candles_without_flags_insufficient_evidence(self):
        pair = _pair(self.acc, "CALM/USDT:USDT")
        start = self.now - timedelta(hours=40)
        for i in range(40):
            _candle(pair, start + timedelta(hours=i), close="100", volume="100")
        resp = self.client.get(URL, {"symbol": "CALM/USDT:USDT"})
        d = resp.context["detail"]
        self.assertTrue(d["candles"]["found"])
        self.assertEqual(d["candles"]["flags"], [])
        self.assertEqual(d["assessment"]["code"], "INSUFFICIENT_EVIDENCE")
        self.assertIn("не доказывает безопасность", d["candles"]["message"])

    def test_read_only(self):
        _move(self.acc, "AAA/USDT:USDT", self.now,
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}})
        pair = _pair(self.acc, "AAA/USDT:USDT")
        _candle(pair, self.now)
        before = (MoveEvent.objects.count(), Candle.objects.count(),
                  TradingPair.objects.count(),
                  SystemGlobalSettings.objects.count())
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT"})
        self.assertEqual(resp.status_code, 200)
        after = (MoveEvent.objects.count(), Candle.objects.count(),
                 TradingPair.objects.count(),
                 SystemGlobalSettings.objects.count())
        self.assertEqual(before, after)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_internal_links_resolve(self):
        _move(self.acc, "AAA/USDT:USDT", self.now,
              evidence={"depth_usd": 1000, "spread": 0.05,
                        "quote": {"turnover": 10000}})
        for params in ({}, {"symbol": "AAA/USDT:USDT"}):
            resp = self.client.get(URL, params)
            html = resp.content.decode("utf-8")
            hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                     if not h.startswith("/static/")}
            self.assertTrue(hrefs)
            for href in hrefs:
                resolve(href.split("?", 1)[0].split("#", 1)[0])
