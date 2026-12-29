import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.core import opportunity_ranking as ranking
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, CarrySnapshot, MoveEvent
from apps.strategies.models import ArbScan

URL = "/opportunity-ranking/"


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(user=user, name=name,
                                          exchange_id=exchange_id)


def _pair(account, symbol):
    return TradingPair.objects.create(
        exchange=account, symbol=symbol, base_asset=symbol.split("/")[0],
        quote_asset="USDT", is_active=True)


def _carry(pair, ts, net, interval_hours=8):
    return CarrySnapshot.objects.create(
        pair=pair, timestamp=ts, funding_rate=Decimal("0.0001"),
        interval_hours=interval_hours, gross_apr_pct=Decimal(str(net)),
        net_apr_pct=Decimal(str(net)), is_actionable=True)


def _candle(pair, tf, ts, close="100", volume="100"):
    c = Decimal(close)
    return Candle.objects.create(pair=pair, timeframe=tf, timestamp=ts,
                                 open=c, high=c, low=c, close=c,
                                 volume=Decimal(volume))


class RankingMathTests(TestCase):
    def test_weights_sum_to_one_and_score_formula(self):
        self.assertAlmostEqual(sum(ranking.WEIGHTS.values()), 1.0, places=9)
        full = ranking.score_factors({c: 1.0 for c in ranking.FACTOR_ORDER})
        self.assertAlmostEqual(full["s"], 1.0, places=9)
        self.assertAlmostEqual(full["c"], 1.0, places=9)
        no_regime = dict({c: 1.0 for c in ranking.FACTOR_ORDER})
        no_regime["market_regime"] = None
        sc = ranking.score_factors(no_regime)
        self.assertAlmostEqual(sc["s"], 0.95, places=9)
        self.assertAlmostEqual(sc["c"], 0.95, places=9)
        # missing factors are not renormalized
        only_edge = ranking.score_factors({"edge": 0.8})
        self.assertAlmostEqual(only_edge["s"], 0.20, places=9)
        self.assertAlmostEqual(only_edge["c"], 0.25, places=9)

    def test_percentile_normalize_bounds_min_cohort_ties(self):
        recs = [{"row_id": str(i), "symbol": "S%d" % i, "v": float(i + 1)}
                for i in range(5)]
        out = ranking.percentile_normalize(recs, "v")
        self.assertEqual([out[r["row_id"]] for r in recs],
                         [0.0, 0.25, 0.5, 0.75, 1.0])
        small = recs[:4]
        self.assertTrue(all(v is None for v in
                            ranking.percentile_normalize(small, "v").values()))
        ties = [
            {"row_id": "b", "symbol": "b", "v": 5.0},
            {"row_id": "a", "symbol": "a", "v": 5.0},
            {"row_id": "c", "symbol": "c", "v": 3.0},
            {"row_id": "d", "symbol": "d", "v": 2.0},
            {"row_id": "e", "symbol": "e", "v": 1.0},
        ]
        out = ranking.percentile_normalize(ties, "v")
        self.assertEqual(out["e"], 0.0)
        self.assertEqual(out["d"], 0.25)
        self.assertEqual(out["c"], 0.5)
        self.assertEqual(out["a"], 0.75)
        self.assertEqual(out["b"], 1.0)
        # missing value stays None (never 0)
        ties.append({"row_id": "f", "symbol": "f", "v": None})
        out = ranking.percentile_normalize(ties, "v")
        self.assertIsNone(out["f"])
        self.assertEqual(sorted(v for k, v in out.items() if v is not None),
                         [0.0, 0.25, 0.5, 0.75, 1.0])

    def test_freshness_and_quality_maps(self):
        now = timezone.now()
        miss = ranking.freshness_factor(None, now, 24.0)
        self.assertEqual((miss["status"], miss["gate"], miss["r"]),
                         ("MISSING", 0, None))
        stale = ranking.freshness_factor(now - timedelta(hours=48), now, 24.0)
        self.assertEqual((stale["status"], stale["gate"], stale["r"]),
                         ("STALE", 0, 0.0))
        half = ranking.freshness_factor(now - timedelta(hours=12), now, 24.0)
        self.assertEqual(half["status"], "FRESH")
        self.assertEqual(half["gate"], 1)
        self.assertAlmostEqual(half["r"], 0.5, places=2)
        self.assertEqual(ranking.quality_factor("FRESH", True), 1.0)
        self.assertEqual(ranking.quality_factor("FRESH", False), 0.75)
        self.assertEqual(ranking.quality_factor("STALE", True), 0.5)
        self.assertEqual(ranking.quality_factor("MISSING", True), 0.0)
        self.assertEqual(ranking.quality_factor("UNAVAILABLE", True), 0.0)


class RankingAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("rk_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("rk_user", password="x")
        self.superuser = User.objects.create_superuser("rk_super", "s@e.com", "x")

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


class RankingPreviewTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "rk_staff_preview", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "Test Bybit")
        self.now = timezone.now()

    def _six_carry(self, ts=None, net_base=1):
        ts = ts or self.now
        out = []
        for i in range(6):
            sym = chr(ord("A") + i) * 3 + "/USDT:USDT"
            pair = _pair(self.acc, sym)
            _carry(pair, ts, net_base + i)
            out.append((sym, pair))
        return out

    def test_empty_db_preview_no_fake_ranking(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["candidates_total"], 0)
        self.assertEqual(resp.context["active_total"], 0)
        self.assertEqual(resp.context["historical_total"], 0)
        self.assertEqual(resp.context["classes_total"], 0)
        self.assertContains(resp, "RANK_V0_DRAFT")
        self.assertContains(resp, "UNAVAILABLE")
        self.assertContains(resp, "Актуальных (gate=1) возможностей нет")

    def test_carry_active_ranking_and_formula(self):
        self._six_carry()
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["candidates_total"], 6)
        self.assertEqual(resp.context["active_total"], 6)
        self.assertEqual(resp.context["historical_total"], 0)
        cls = resp.context["classes"][0]
        self.assertEqual(cls["class_id"],
                         "carry | net_apr_pct | NEUTRAL | 8h | USDT")
        rows = cls["active"]
        self.assertEqual(len(rows), 6)
        # highest net APR -> edge percentile 1.0 and first place
        self.assertEqual(rows[0]["symbol"], "FFF/USDT:USDT")
        self.assertAlmostEqual(rows[0]["factors"]["edge"]["r"], 1.0, places=4)
        self.assertEqual(rows[-1]["symbol"], "AAA/USDT:USDT")
        self.assertAlmostEqual(rows[-1]["factors"]["edge"]["r"], 0.0, places=4)
        for r in rows:
            self.assertEqual(r["gate"], 1)
            self.assertEqual(r["gate_reason"], "OK")
            self.assertGreaterEqual(r["s"], 0.0)
            self.assertLessEqual(r["s"], 1.0)
            self.assertGreaterEqual(r["c"], 0.0)
            self.assertLessEqual(r["c"], 1.0)
            self.assertGreaterEqual(r["rank_score"], 0.0)
            self.assertLessEqual(r["rank_score"], 100.0)
            # recompute S and C from factors (missing = 0, no renormalization)
            s = sum(ranking.WEIGHTS[code] * r["factors"][code]["r"]
                    for code in ranking.FACTOR_ORDER
                    if r["factors"][code]["r"] is not None)
            c = sum(ranking.WEIGHTS[code] for code in ranking.FACTOR_ORDER
                    if r["factors"][code]["r"] is not None)
            self.assertAlmostEqual(r["s"], s, places=5)
            self.assertAlmostEqual(r["c"], c, places=5)
            self.assertAlmostEqual(r["rank_score"], 100.0 * s * r["gate"],
                                   places=1)
            self.assertTrue(r["factors"]["market_regime"]["r"] is None)
            self.assertEqual(r["factors"]["market_regime"]["r_text"],
                             "UNAVAILABLE")
            # no data for candles/events -> UNAVAILABLE, not zero
            self.assertIsNone(r["factors"]["liquidity"]["r"])
            self.assertIsNone(r["factors"]["volatility"]["r"])
            self.assertIsNone(r["factors"]["manipulation_risk"]["r"])
            # single source -> confirmation 0.0 (available)
            self.assertEqual(r["factors"]["confirmation"]["r"], 0.0)

    def test_stale_carry_gate_zero_historical_only(self):
        self._six_carry(ts=self.now - timedelta(days=3))
        resp = self.client.get(URL)
        self.assertEqual(resp.context["active_total"], 0)
        self.assertEqual(resp.context["historical_total"], 6)
        rows = resp.context["classes"][0]["historical"]
        self.assertTrue(all(r["gate"] == 0 for r in rows))
        self.assertTrue(all(r["gate_reason"] == "STALE" for r in rows))
        self.assertTrue(all(r["rank_score"] == 0.0 for r in rows))
        self.assertContains(resp, "STALE")

    def test_manipulation_risk_uses_asset_risk_flags(self):
        pairs = self._six_carry()
        sym = pairs[0][0]
        MoveEvent.objects.create(
            account=self.acc, symbol=sym, alerted_at=self.now, stage="early",
            evidence={"depth_usd": 1000, "spread": 0.05,
                      "quote": {"turnover": 10000}},
            observation={}, control={})
        resp = self.client.get(URL)
        rows = {r["symbol"]: r for r in resp.context["classes"][0]["active"]}
        bad = rows[sym]
        self.assertEqual(bad["factors"]["manipulation_risk"]["r"], 0.6)
        self.assertEqual(set(bad["manipulation_flags"]),
                         {"thin_depth", "low_turnover"})
        clean = rows[pairs[1][0]]
        self.assertIsNone(clean["factors"]["manipulation_risk"]["r"])

    def test_confirmation_counts_independent_families(self):
        pairs = self._six_carry()
        target = pairs[0][0]
        ArbScan.objects.create(
            quotes_count=2,
            payload_json={
                "funding_opportunities": [{
                    "symbol": target, "long_exchange": "binance",
                    "short_exchange": "bybit", "funding_diff_pct": 0.02,
                    "gross_apr_pct": 15.0, "net_apr_pct": 12.0,
                    "est_profit_usd": 50, "actionable": True,
                }],
                "price_opportunities": [],
            })
        resp = self.client.get(URL)
        rows = [r for c in resp.context["classes"] for r in c["active"]]
        by_key = {(r["family"], r["symbol"]): r for r in rows}
        self.assertEqual(
            by_key[("carry", target)]["factors"]["confirmation"]["r"], 0.5)
        self.assertEqual(
            by_key[("arbitrage", target)]["factors"]["confirmation"]["r"], 0.5)
        self.assertEqual(sorted(by_key[("carry", target)]["confirmation_sources"]),
                         ["arbitrage", "carry"])
        other = pairs[1][0]
        self.assertEqual(
            by_key[("carry", other)]["factors"]["confirmation"]["r"], 0.0)

    def test_liquidity_and_volatility_percentiles_with_candles(self):
        pairs = self._six_carry()
        start = self.now - timedelta(hours=80)
        for idx, (_sym, pair) in enumerate(pairs):
            # 1d candle for liquidity proxy; volume grows with idx
            _candle(pair, "1d", self.now, close="100",
                    volume=str(100 * (idx + 1)))
            # 1h candles: idx 0 low volatility, idx 5 higher volatility
            for j in range(60):
                close = 100.0 + (0 if idx == 0 else idx * (j % 2))
                _candle(pair, "1h", start + timedelta(hours=j),
                        close=str(close), volume="100")
        resp = self.client.get(URL)
        rows = {r["symbol"]: r for r in resp.context["classes"][0]["active"]}
        low_liq = rows[pairs[0][0]]
        high_liq = rows[pairs[-1][0]]
        self.assertEqual(low_liq["factors"]["liquidity"]["r"], 0.0)
        self.assertEqual(high_liq["factors"]["liquidity"]["r"], 1.0)
        # volatility is inverted for carry: lowest vol gets highest factor
        self.assertEqual(low_liq["factors"]["volatility"]["r"], 1.0)
        self.assertEqual(high_liq["factors"]["volatility"]["r"], 0.0)

    @patch("apps.core.opportunity_ranking.CrossSectionalMomentumEngine.get_live_ranking")
    def test_cross_sectional_classes_and_short_direction(self, mock_live):
        research = _account(self.staff, "binance", "Research BINANCE")
        longs, shorts = [], []
        for i in range(5):
            sym_l = "L%d/USDT:USDT" % i
            sym_s = "S%d/USDT:USDT" % i
            _pair(research, sym_l)
            _pair(research, sym_s)
            longs.append({"symbol": sym_l, "score": float(i + 1),
                          "return_pct": 1.0, "vol_pct": 2.0,
                          "funding_pct": 0.01})
            shorts.append({"symbol": sym_s, "score": float(-(i + 1)),
                           "return_pct": -1.0, "vol_pct": 2.0,
                           "funding_pct": -0.01})
        mock_live.return_value = {
            "available": True, "as_of": self.now, "timeframe": "1d",
            "universe_size": 10, "longs": longs, "shorts": shorts,
        }
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        by_class = {c["class_id"]: c for c in resp.context["classes"]}
        long_cls = by_class["cross_sectional | score | LONG | 1d | USDT"]
        short_cls = by_class["cross_sectional | score | SHORT | 1d | USDT"]
        self.assertEqual(long_cls["active"][0]["symbol"], "L4/USDT:USDT")
        self.assertEqual(short_cls["active"][0]["symbol"], "S4/USDT:USDT")
        self.assertAlmostEqual(
            long_cls["active"][0]["factors"]["edge"]["r"], 1.0, places=4)
        self.assertAlmostEqual(
            short_cls["active"][0]["factors"]["edge"]["r"], 1.0, places=4)
        # volatility direction not approved for cross-sectional -> UNAVAILABLE
        self.assertIsNone(
            long_cls["active"][0]["factors"]["volatility"]["r"])
        self.assertIn("не утверждено",
                      long_cls["active"][0]["factors"]["volatility"]["reason"])
        # separate classes, no cross-class comparison
        self.assertNotEqual(long_cls["class_id"], short_cls["class_id"])

    def test_read_only(self):
        self._six_carry()
        before = (CarrySnapshot.objects.count(), ArbScan.objects.count(),
                  MoveEvent.objects.count(), Candle.objects.count(),
                  SystemGlobalSettings.objects.count())
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        after = (CarrySnapshot.objects.count(), ArbScan.objects.count(),
                 MoveEvent.objects.count(), Candle.objects.count(),
                 SystemGlobalSettings.objects.count())
        self.assertEqual(before, after)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_internal_links_resolve(self):
        self._six_carry()
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {h for h in re.findall(r'href="(/[^"#]*)"', html)
                 if not h.startswith("/static/")}
        self.assertTrue(hrefs)
        for href in hrefs:
            resolve(href.split("?", 1)[0].split("#", 1)[0])
