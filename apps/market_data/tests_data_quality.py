import re
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import (
    Candle,
    FundingHistory,
    MoveEvent,
)

URL = "/data-quality/"


def _shift(user, name):
    return User.objects.create_user(name, password="x", is_staff=True)


def _staff(name):
    return User.objects.create_user(name, password="x", is_staff=True)


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(user=user, name=name,
                                          exchange_id=exchange_id)


def _pair(account, symbol):
    return TradingPair.objects.create(
        exchange=account, symbol=symbol, base_asset=symbol.split("/")[0],
        quote_asset="USDT", is_active=True)


def _candle(pair, tf, ts, close="100"):
    d = Decimal(close)
    return Candle.objects.create(pair=pair, timeframe=tf, timestamp=ts,
                                 open=d, high=d, low=d, close=d,
                                 volume=Decimal("1000"))


class DataQualityAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("dq_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("dq_user", password="x")
        self.superuser = User.objects.create_superuser("dq_super", "s@e.com", "x")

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


class DataQualityStateTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq_staff_state")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "Test Bybit")
        self.pair_a = _pair(self.acc, "AAA/USDT:USDT")
        self.pair_b = _pair(self.acc, "BBB/USDT:USDT")
        self.now = timezone.now()

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    def test_empty_db_statuses(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._src(resp, "Candle (OHLCV)")["status"], "MISSING")
        self.assertEqual(self._src(resp, "FundingHistory")["status"], "MISSING")
        self.assertEqual(self._src(resp, "OpenInterestHistory")["status"], "MISSING")
        self.assertEqual(self._src(resp, "MoveEvent")["status"], "MISSING")
        self.assertEqual(self._src(resp, "MoveScan")["status"], "MISSING")
        self.assertEqual(self._src(resp, "LiquidityHunterEvent")["status"], "MISSING")
        self.assertEqual(self._src(resp, "TradeFlow / LocalOrderBook / CVD")["status"],
                         "UNAVAILABLE")
        self.assertEqual(self._src(resp, "Pre-pump / Order-flow (ORDER_FLOW_V1)")["status"],
                         "UNAVAILABLE")
        self.assertContains(resp, "MISSING")
        self.assertContains(resp, "UNAVAILABLE")

    def test_fresh_complete_and_incomplete(self):
        for tf in ("5m", "15m", "1h", "4h", "12h", "1d"):
            _candle(self.pair_a, tf, self.now)
        cand = self._src(self.client.get(URL), "Candle (OHLCV)")
        self.assertEqual(cand["status"], "FRESH")
        self.assertEqual(cand["coverage_status"], "COMPLETE")
        self.assertEqual(cand["rows"], 6)
        # funding only for one of two pairs -> fresh but incomplete coverage
        FundingHistory.objects.create(pair=self.pair_a, timestamp=self.now,
                                      rate=Decimal("0.0001"))
        src = self._src(self.client.get(URL), "FundingHistory")
        self.assertEqual(src["status"], "INCOMPLETE")
        self.assertEqual(src["coverage_status"], "INCOMPLETE")
        self.assertIn("1 / 2", src["coverage"])

    def test_stale_status(self):
        old = self.now - timedelta(days=3)
        FundingHistory.objects.create(pair=self.pair_a, timestamp=old,
                                      rate=Decimal("0.0001"))
        FundingHistory.objects.create(pair=self.pair_b, timestamp=old,
                                      rate=Decimal("0.0001"))
        MoveEvent.objects.create(account=self.acc, symbol="AAA/USDT:USDT",
                                 alerted_at=old, stage="early")
        resp = self.client.get(URL)
        fund = self._src(resp, "FundingHistory")
        self.assertEqual(fund["status"], "STALE")
        self.assertEqual(fund["coverage_status"], "COMPLETE")
        self.assertEqual(self._src(resp, "MoveEvent")["status"], "STALE")

    def test_pair_detail_gap_detection(self):
        pair = _pair(self.acc, "GAP/USDT:USDT")
        start = self.now - timedelta(hours=41)
        for i in range(41):
            if i == 20:
                continue  # one missing 1h bar
            _candle(pair, "1h", start + timedelta(hours=i))
        resp = self.client.get(URL, {"symbol": "GAP/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        d = resp.context["detail"]
        self.assertTrue(d["found"])
        self.assertEqual(d["bars"], 40)
        self.assertEqual(d["gap_count"], 1)
        self.assertEqual(d["missing_bars"], 1)
        self.assertEqual(d["duplicates"], 0)
        self.assertEqual(d["expected_bars"], 41)
        self.assertEqual(d["status"], "INCOMPLETE")
        self.assertIsNotNone(d["coverage_pct"])
        self.assertLess(d["coverage_pct"], 100)
        self.assertContains(resp, "INCOMPLETE")

    def test_pair_detail_unknown_and_missing(self):
        resp = self.client.get(URL, {"symbol": "NOPE/USDT:USDT"})
        self.assertTrue(resp.context["detail"]["requested"])
        self.assertFalse(resp.context["detail"]["found"])
        resp = self.client.get(URL)
        self.assertFalse(resp.context["detail"]["requested"])

    def test_read_only(self):
        _candle(self.pair_a, "1h", self.now)
        before = (Candle.objects.count(), FundingHistory.objects.count(),
                  MoveEvent.objects.count(), SystemGlobalSettings.objects.count())
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT", "timeframe": "1h"})
        self.assertEqual(resp.status_code, 200)
        after = (Candle.objects.count(), FundingHistory.objects.count(),
                 MoveEvent.objects.count(), SystemGlobalSettings.objects.count())
        self.assertEqual(before, after)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_internal_links_resolve(self):
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                 if not h.startswith("/static/")}
        self.assertTrue(hrefs)
        for href in hrefs:
            resolve(href.split("?", 1)[0].split("#", 1)[0])
