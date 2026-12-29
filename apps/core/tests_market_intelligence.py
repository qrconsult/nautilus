import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import SignalIdea, TradeProposal
from apps.market_data.models import (
    Candle,
    CarrySnapshot,
    MoveEvent,
)
from apps.strategies.cross_sectional import CrossSectionalMomentumEngine

URL = "/market-intelligence/"


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(
        user=user, name=name, exchange_id=exchange_id)


def _pair(account, symbol):
    return TradingPair.objects.create(
        exchange=account, symbol=symbol,
        base_asset=symbol.split("/")[0], quote_asset="USDT", is_active=True)


def _move(account, symbol, alerted_at, stage="early",
          reason="За 59 с цена bid +0.12%, открытый интерес +0.57%. Объём ..."):
    return MoveEvent.objects.create(
        account=account, symbol=symbol, alerted_at=alerted_at,
        stage=stage, evidence={"symbol": symbol, "stage": stage, "reason": reason},
        observation={"status": "thin"})


def _idea(account, pair, timeframe="1h", side="LONG", signal_at=None,
          strategy="trend_breakout", source_id=1):
    return SignalIdea.objects.create(
        account=account, pair=pair, strategy=strategy, timeframe=timeframe,
        side=side, signal_at=signal_at or timezone.now(),
        source="radar", source_id=source_id, signal={"k": 1},
        expires_at=timezone.now() + timedelta(hours=2),
        original_group="observed", reason="тестовая причина")


def _verdict(account, pair, decision="APPROVE", timeframe="1h"):
    prop = TradeProposal.objects.create(
        account=account, pair=pair, side="LONG", size_usd=Decimal("100"),
        entry_price=Decimal("100"), stop_loss_price=Decimal("95"),
        expires_at=timezone.now() + timedelta(hours=1))
    return SignalVerdict.objects.create(
        proposal=prop, account=account, decision=decision, confidence=0.75,
        risk_level="LOW", reasoning="тестовый вердикт", pair_symbol=pair.symbol,
        strategy="trend_breakout", timeframe=timeframe, side="LONG")


def _carry(pair, ts, net_apr="7.5", actionable=True, note="тестовый carry"):
    return CarrySnapshot.objects.create(
        pair=pair, timestamp=ts, funding_rate=Decimal("0.0001"),
        interval_hours=8, gross_apr_pct=Decimal("10.0"),
        net_apr_pct=Decimal(net_apr), is_actionable=actionable, note=note)


def _candles(pair, start_dt, count, base_price=100.0, step=0.5):
    """Create `count` closed 1d candles ending before closed-candle cutoff."""
    rows = []
    for i in range(count):
        price = Decimal(str(base_price + i * step))
        close = price + Decimal("1.0")
        rows.append(Candle(
            pair=pair, timeframe="1d",
            timestamp=start_dt + timedelta(days=i),
            open=price, high=close + Decimal("1.0"), low=price - Decimal("1.0"),
            close=close, volume=Decimal("1000")))
    Candle.objects.bulk_create(rows)


class MarketIntelligenceAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "mi_staff", password="x", is_staff=True)
        self.user = User.objects.create_user("mi_user", password="x")
        self.superuser = User.objects.create_superuser(
            "mi_super", "s@example.com", "x")

    def test_anonymous_redirects_to_login(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/", resp["Location"])

    def test_regular_user_forbidden(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_staff_gets_200(self):
        self.client.force_login(self.staff)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Market Intelligence")

    def test_superuser_gets_200(self):
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_non_get_methods_not_allowed(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(URL).status_code, 405)
        self.assertEqual(self.client.put(URL).status_code, 405)
        self.assertEqual(self.client.patch(URL).status_code, 405)
        self.assertEqual(self.client.delete(URL).status_code, 405)


class MarketIntelligenceEmptyStateTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "mi_staff_empty", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def test_empty_db_renders_and_shows_unavailable(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "UNAVAILABLE")
        self.assertEqual(resp.context["opportunities"], [])
        # no Research pairs -> cross-sectional is unavailable with a reason
        blocks = resp.context["opportunity_blocks"]
        self.assertFalse(blocks["cross_sectional"]["available"])
        self.assertIn("нет Research-пар", blocks["cross_sectional"]["note"])
        names = {m["name"] for m in resp.context["missing_sources"]}
        self.assertIn("Cross-sectional momentum", names)
        # liquidity hunter tables are empty -> UNAVAILABLE marker
        lh = [d for d in resp.context["data_quality"]
              if d["name"] == "LiquidityHunterEvent"]
        self.assertEqual(lh[0]["status"], "UNAVAILABLE")


class MarketIntelligenceDataTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "mi_staff_data", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.bybit = _account(self.staff, "bybit", "Test Bybit")
        self.binance = _account(self.staff, "binance", "Binance Paper")
        self.pair_a = _pair(self.bybit, "AAA/USDT:USDT")
        self.pair_b = _pair(self.binance, "BBB/USDT:USDT")
        self.now = timezone.now()

    @staticmethod
    def _snapshot():
        return {
            "SystemGlobalSettings": SystemGlobalSettings.objects.count(),
            "ExchangeAccount": ExchangeAccount.objects.count(),
            "TradingPair": TradingPair.objects.count(),
            "MoveEvent": MoveEvent.objects.count(),
            "SignalIdea": SignalIdea.objects.count(),
            "SignalVerdict": SignalVerdict.objects.count(),
            "TradeProposal": TradeProposal.objects.count(),
            "CarrySnapshot": CarrySnapshot.objects.count(),
        }

    def test_get_is_read_only(self):
        _move(self.bybit, self.pair_a.symbol, self.now - timedelta(minutes=30))
        _idea(self.bybit, self.pair_a)
        _verdict(self.bybit, self.pair_a)
        _carry(self.pair_a, self.now - timedelta(hours=1))
        before = self._snapshot()
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_movers_parsing_and_staleness(self):
        _move(self.bybit, self.pair_a.symbol, self.now - timedelta(hours=1),
              stage="early")
        _move(self.binance, self.pair_b.symbol, self.now - timedelta(days=5),
              stage="impulse",
              reason="За 12 с цена bid -0.50%, открытый интерес -1.20%. ...")
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        movers = resp.context["movers"]
        self.assertEqual(len(movers), 2)
        first, second = movers[0], movers[1]
        self.assertEqual(first["symbol"], "AAA/USDT:USDT")
        self.assertEqual(first["direction"], "UP")
        self.assertEqual(first["price_pct"], "+0.12")
        self.assertEqual(first["oi_pct"], "+0.57")
        self.assertEqual(first["fresh"]["status"], "FRESH")
        self.assertEqual(second["direction"], "DOWN")
        self.assertEqual(second["price_pct"], "-0.50")
        self.assertEqual(second["fresh"]["status"], "STALE")
        # data quality marks MoveEvent as STALE (latest event is 5 days old? no:
        # latest alerted_at is the fresh one -> FRESH, but latest is fresh)
        dq = {d["name"]: d for d in resp.context["data_quality"]}
        self.assertIn("MoveEvent", dq)

    def test_filters_exchange_symbol_timeframe(self):
        _move(self.bybit, self.pair_a.symbol, self.now - timedelta(hours=1))
        _move(self.binance, self.pair_b.symbol, self.now - timedelta(hours=2))
        _idea(self.bybit, self.pair_a, timeframe="1h", signal_at=self.now - timedelta(hours=3))
        _idea(self.binance, self.pair_b, timeframe="4h", signal_at=self.now - timedelta(hours=4))
        _verdict(self.bybit, self.pair_a, timeframe="1h")

        resp = self.client.get(URL, {"exchange": "bybit"})
        movers = resp.context["movers"]
        self.assertEqual([m["symbol"] for m in movers], ["AAA/USDT:USDT"])
        ideas = resp.context["signals"]["ideas"]
        self.assertEqual([i["symbol"] for i in ideas], ["AAA/USDT:USDT"])
        verdicts = resp.context["signals"]["verdicts"]
        self.assertEqual(len(verdicts), 1)

        resp = self.client.get(URL, {"symbol": "BBB"})
        self.assertEqual([m["symbol"] for m in resp.context["movers"]],
                         ["BBB/USDT:USDT"])
        self.assertEqual([i["timeframe"] for i in resp.context["signals"]["ideas"]],
                         ["4h"])
        self.assertEqual(resp.context["signals"]["verdicts"], [])

        resp = self.client.get(URL, {"timeframe": "1h"})
        self.assertEqual([i["timeframe"] for i in resp.context["signals"]["ideas"]],
                         ["1h"])
        self.assertEqual([v["timeframe"] for v in resp.context["signals"]["verdicts"]],
                         ["1h"])

        # invalid filter values are ignored, page still 200
        resp = self.client.get(URL, {"exchange": "nope", "timeframe": "7x",
                                     "kind": "bogus", "sort": "weird"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["filters"]["exchange"], "")
        self.assertEqual(resp.context["filters"]["sort"], "time_desc")

    def test_opportunities_kind_filter_and_sort(self):
        ts_snapshot = self.now - timedelta(hours=1)
        _carry(self.pair_a, ts_snapshot, net_apr="7.5", actionable=True)
        _carry(self.pair_b, ts_snapshot, net_apr="9.5", actionable=False)
        from apps.strategies.models import ArbScan
        scan = ArbScan.objects.create(
            quotes_count=3,
            payload_json={
                "price_opportunities": [
                    {"symbol": "AAA/USDT:USDT", "buy_exchange": "bybit",
                     "sell_exchange": "mexc", "gross_spread_pct": 0.5,
                     "net_spread_pct": 0.4, "est_profit_usd": 4.0,
                     "actionable": True},
                    {"symbol": "BBB/USDT:USDT", "buy_exchange": "okx",
                     "sell_exchange": "gateio", "gross_spread_pct": 0.3,
                     "net_spread_pct": 0.2, "est_profit_usd": 1.0,
                     "actionable": False},
                ],
                "funding_opportunities": [
                    {"symbol": "CCC/USDT:USDT", "long_exchange": "okx",
                     "short_exchange": "gateio", "funding_diff_pct": 0.02,
                     "gross_apr_pct": 15.0, "net_apr_pct": 12.0,
                     "est_profit_usd": 6.0, "actionable": True},
                ],
                "exchange_errors": {"gateio": "err"},
            })
        ArbScan.objects.filter(pk=scan.pk).update(
            created_at=self.now - timedelta(hours=2))

        resp = self.client.get(URL)
        ops = resp.context["opportunities"]
        self.assertTrue(any(o["kind"] == "carry" for o in ops))
        self.assertTrue(any(o["kind"] == "arbitrage" for o in ops))
        # default sort is time_desc: carry snapshot (now-1h) before arb scan (now-2h)
        self.assertEqual(ops[0]["kind"], "carry")
        self.assertEqual(ops[-1]["kind"], "arbitrage")

        resp = self.client.get(URL, {"kind": "carry"})
        ops = resp.context["opportunities"]
        self.assertTrue(ops)
        self.assertTrue(all(o["kind"] == "carry" for o in ops))
        # latest snapshot: actionable row sorts first
        self.assertEqual(ops[0]["symbol"], "AAA/USDT:USDT")
        self.assertEqual(ops[1]["symbol"], "BBB/USDT:USDT")

        resp = self.client.get(URL, {"kind": "arbitrage", "exchange": "binance"})
        self.assertEqual(resp.context["opportunities"], [])

        resp = self.client.get(URL, {"kind": "arbitrage"})
        ops = resp.context["opportunities"]
        self.assertEqual(len(ops), 3)  # 2 price + 1 funding from ArbScan payload
        self.assertIn("LONG okx", ops[0]["direction"])  # est_profit 6.0 is largest

        resp = self.client.get(URL, {"kind": "arbitrage", "exchange": "bybit"})
        ops = resp.context["opportunities"]
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["symbol"], "AAA/USDT:USDT")
        self.assertIn("BUY bybit", ops[0]["direction"])

        # sort by time ascending flips ordering (arb older -> first)
        asc = self.client.get(URL, {"sort": "time_asc"})
        desc = self.client.get(URL, {"sort": "time_desc"})
        a_ts = [o["ts"] for o in asc.context["opportunities"]]
        self.assertEqual(a_ts, sorted(a_ts))
        d_ts = [o["ts"] for o in desc.context["opportunities"]]
        self.assertEqual(d_ts, sorted(d_ts, reverse=True))
        self.assertEqual(asc.context["opportunities"][0]["kind"], "arbitrage")
        self.assertEqual(desc.context["opportunities"][0]["kind"], "carry")

    def test_unavailable_source_does_not_break_page(self):
        # make a Research pair so the cross-sectional service gets invoked
        acc = _account(self.staff, "binance", "Research TEST")
        _pair(acc, "AAA/USDT:USDT")
        with patch("apps.core.market_intelligence.CrossSectionalMomentumEngine"
                   ".get_live_ranking", side_effect=RuntimeError("boom")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        block = resp.context["opportunity_blocks"]["cross_sectional"]
        self.assertFalse(block["available"])
        self.assertEqual(block["status"], "UNAVAILABLE")
        self.assertIn("ошибка сервиса", block["note"])
        self.assertContains(resp, "UNAVAILABLE")

    def test_cross_sectional_ranking_rendered(self):
        acc = _account(self.staff, "binance", "Research CURATED")
        n_days = 18
        end = timezone.now() - timedelta(days=1)  # FRESH for 1d (threshold 2x TF)
        start = end - timedelta(days=n_days - 1)
        symbols = ["AAA/USDT:USDT", "BBB/USDT:USDT", "CCC/USDT:USDT",
                   "DDD/USDT:USDT", "EEE/USDT:USDT", "FFF/USDT:USDT"]
        for idx, sym in enumerate(symbols):
            pair = _pair(acc, sym)
            _candles(pair, start, n_days, base_price=100.0 + idx * 10.0,
                     step=0.5 + idx * 0.2)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        block = resp.context["opportunity_blocks"]["cross_sectional"]
        self.assertTrue(block["available"])
        cs_rows = [r for r in resp.context["opportunities"]
                   if r["kind"] == "cross_sectional"]
        self.assertTrue(cs_rows)
        self.assertTrue(all(r["source"] == "CrossSectionalMomentumEngine"
                            for r in cs_rows))
        self.assertTrue({r["direction"] for r in cs_rows} <= {"LONG", "SHORT"})
        self.assertTrue(all(r["actionable_text"] == "UNAVAILABLE" for r in cs_rows))

    def test_no_n_plus_one_query_count_stable(self):
        pair = self.pair_a
        for i in range(2):
            _idea(self.bybit, pair, timeframe="1h", source_id=100 + i,
                  signal_at=self.now - timedelta(hours=1 + i))
        with CaptureQueriesContext(connection) as ctx1:
            r1 = self.client.get(URL)
        self.assertEqual(r1.status_code, 200)
        n1 = len(ctx1)

        for i in range(20):
            _idea(self.bybit, pair, timeframe="4h", source_id=200 + i,
                  signal_at=self.now - timedelta(hours=2 + i))
        with CaptureQueriesContext(connection) as ctx2:
            r2 = self.client.get(URL)
        self.assertEqual(r2.status_code, 200)
        n2 = len(ctx2)
        self.assertEqual(len(r1.context["signals"]["ideas"]), 2)
        self.assertEqual(len(r2.context["signals"]["ideas"]), 15)
        self.assertEqual(n1, n2)

    def test_internal_links_resolve(self):
        _move(self.bybit, self.pair_a.symbol, self.now - timedelta(hours=1))
        _idea(self.bybit, self.pair_a)
        _verdict(self.bybit, self.pair_a)
        _carry(self.pair_a, self.now - timedelta(hours=1))
        from apps.strategies.models import ArbScan
        ArbScan.objects.create(
            quotes_count=1,
            payload_json={"price_opportunities": [
                {"symbol": "AAA/USDT:USDT", "buy_exchange": "bybit",
                 "sell_exchange": "binance", "net_spread_pct": 0.4,
                 "gross_spread_pct": 0.5, "est_profit_usd": 4.0,
                 "actionable": True}], "exchange_errors": {}})
        resp = self.client.get(URL)
        html = resp.content.decode("utf-8")
        hrefs = {
            h for h in re.findall(r'href="(/[^"#]*)"', html)
            if not h.startswith("/static/")
        }
        self.assertTrue(hrefs)
        for href in hrefs:
            path = href.split("?", 1)[0].split("#", 1)[0]
            resolve(path)


# ---------------------------------------------------------------------------
# Market Intelligence v1.1 - data credibility / CS filter / exchange options
# ---------------------------------------------------------------------------

def _growth_candles(pair, start_dt, count, growth):
    """Closed 1d candles with constant daily growth (deterministic scores)."""
    price = 100.0
    rows = []
    for i in range(count):
        close = price * (1.0 + growth)
        rows.append(Candle(
            pair=pair, timeframe="1d", timestamp=start_dt + timedelta(days=i),
            open=Decimal(str(round(price, 8))),
            high=Decimal(str(round(max(price, close) * 1.001, 8))),
            low=Decimal(str(round(min(price, close) * 0.999, 8))),
            close=Decimal(str(round(close, 8))),
            volume=Decimal("1000")))
        price = close
    Candle.objects.bulk_create(rows)


def _research_universe(user, n=6):
    """Research account + n pairs with fresh daily bars (as_of ~24h < 48h)."""
    acc = _account(user, "binance", "Research V11")
    n_days = 18
    end = timezone.now() - timedelta(days=1)
    start = end - timedelta(days=n_days - 1)
    pairs = []
    for i in range(n):
        pair = _pair(acc, "%s/USDT:USDT" % (chr(65 + i) * 3))
        _growth_candles(pair, start, n_days, growth=0.002 + 0.002 * i)
        pairs.append(pair)
    return acc, pairs


class MarketIntelligenceCredibilityTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "mi_staff_cred", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.now = timezone.now()
        self.bybit = _account(self.staff, "bybit", "Test Bybit")
        self.binance = _account(self.staff, "binance", "Binance Paper")
        self.pair_a = _pair(self.bybit, "AAA/USDT:USDT")
        self.pair_b = _pair(self.binance, "BBB/USDT:USDT")

    def _arb(self, payload, created_at=None):
        from apps.strategies.models import ArbScan
        scan = ArbScan.objects.create(quotes_count=3, payload_json=payload)
        if created_at is not None:
            ArbScan.objects.filter(pk=scan.pk).update(created_at=created_at)
        return scan

    def test_all_stale_current_empty_and_historical_present(self):
        _carry(self.pair_a, self.now - timedelta(days=5), net_apr="7.5", actionable=True)
        _carry(self.pair_b, self.now - timedelta(days=5), net_apr="3.0", actionable=False)
        self._arb({
            "price_opportunities": [
                {"symbol": "AAA/USDT:USDT", "buy_exchange": "bybit",
                 "sell_exchange": "mexc", "gross_spread_pct": 0.5,
                 "net_spread_pct": 0.4, "est_profit_usd": 4.0, "actionable": True}],
            "funding_opportunities": [
                {"symbol": "CCC/USDT:USDT", "long_exchange": "okx",
                 "short_exchange": "gateio", "funding_diff_pct": 0.02,
                 "gross_apr_pct": 15.0, "net_apr_pct": 12.0,
                 "est_profit_usd": 6.0, "actionable": False}],
            "exchange_errors": {},
        }, created_at=self.now - timedelta(days=3))

        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        ctx = resp.context
        self.assertEqual(ctx["opportunities"], [])
        self.assertTrue(ctx["all_current_stale"])
        hist = ctx["historical_opportunities"]
        self.assertGreaterEqual(len(hist), 3)
        self.assertEqual({h["kind"] for h in hist}, {"carry", "arbitrage"})
        self.assertTrue(all(h["quality"] == "STALE" for h in hist))
        self.assertContains(resp, "Historical Opportunities")
        self.assertContains(resp, "Актуальных возможностей нет")

    def test_actionable_yes_no_and_cs_unavailable(self):
        _carry(self.pair_a, self.now - timedelta(hours=1), actionable=True)
        _carry(self.pair_b, self.now - timedelta(hours=1), actionable=False)
        self._arb({
            "price_opportunities": [
                {"symbol": "AAA/USDT:USDT", "buy_exchange": "bybit",
                 "sell_exchange": "mexc", "est_profit_usd": 1.0,
                 "net_spread_pct": 0.1, "gross_spread_pct": 0.2,
                 "actionable": False}],
            "funding_opportunities": [
                {"symbol": "CCC/USDT:USDT", "long_exchange": "okx",
                 "short_exchange": "gateio", "est_profit_usd": 2.0,
                 "funding_diff_pct": 0.02, "gross_apr_pct": 15.0,
                 "net_apr_pct": 12.0, "actionable": True}],
            "exchange_errors": {},
        })
        _research_universe(self.staff, n=6)

        resp = self.client.get(URL)
        ops = resp.context["opportunities"]
        carry_rows = [o for o in ops if o["kind"] == "carry"]
        arb_rows = [o for o in ops if o["kind"] == "arbitrage"]
        cs_rows = [o for o in ops if o["kind"] == "cross_sectional"]
        self.assertEqual({r["actionable_text"] for r in carry_rows}, {"YES", "NO"})
        self.assertEqual({r["actionable_text"] for r in arb_rows}, {"YES", "NO"})
        self.assertTrue(cs_rows)
        self.assertTrue(all(r["actionable_text"] == "UNAVAILABLE" for r in cs_rows))
        # direction exists but actionable comes only from the source field
        price_row = [r for r in arb_rows if r["source"] == "ArbScan (price)"][0]
        self.assertIn("BUY ", price_row["direction"])
        self.assertEqual(price_row["actionable_text"], "NO")

    def test_cs_not_called_with_incompatible_exchange(self):
        _research_universe(self.staff, n=6)
        with patch("apps.core.market_intelligence.CrossSectionalMomentumEngine"
                   ".get_live_ranking") as mocked:
            resp = self.client.get(URL, {"exchange": "bybit"})
        mocked.assert_not_called()
        block = resp.context["opportunity_blocks"]["cross_sectional"]
        self.assertFalse(block["available"])
        self.assertEqual(block["status"], "UNAVAILABLE")
        self.assertIn("вне Research Universe", block["note"])
        self.assertTrue(block["skipped_by_filter"])
        self.assertEqual(resp.context["filters"]["exchange"], "bybit")

    def test_cs_not_called_with_symbol_outside_universe(self):
        _research_universe(self.staff, n=6)
        with patch("apps.core.market_intelligence.CrossSectionalMomentumEngine"
                   ".get_live_ranking") as mocked:
            resp = self.client.get(URL, {"symbol": "ZZZ"})
        mocked.assert_not_called()
        block = resp.context["opportunity_blocks"]["cross_sectional"]
        self.assertFalse(block["available"])
        self.assertIn("вне Research Universe", block["note"])
        self.assertTrue(block["skipped_by_filter"])

    def test_cs_available_false_when_filtered_empty(self):
        _research_universe(self.staff, n=8)
        with patch("apps.core.market_intelligence.CrossSectionalMomentumEngine"
                   ".get_live_ranking",
                   wraps=CrossSectionalMomentumEngine.get_live_ranking) as mocked:
            resp = self.client.get(URL, {"symbol": "DDD"})
        self.assertEqual(mocked.call_count, 1)
        block = resp.context["opportunity_blocks"]["cross_sectional"]
        self.assertFalse(block["available"])
        self.assertEqual(block["status"], "UNAVAILABLE")
        self.assertIn("после фильтрации нет результатов", block["note"])
        self.assertEqual(
            [o for o in resp.context["opportunities"]
             if o["kind"] == "cross_sectional"], [])

    def test_exchange_options_include_arbscan_exchanges(self):
        self._arb({
            "price_opportunities": [
                {"symbol": "AAA/USDT:USDT", "buy_exchange": "okx",
                 "sell_exchange": "mexc", "est_profit_usd": 4.0,
                 "net_spread_pct": 0.4, "gross_spread_pct": 0.5,
                 "actionable": True}],
            "funding_opportunities": [],
            "exchange_errors": {},
        })
        resp = self.client.get(URL)
        opts = {e["value"]: e["label"]
                for e in resp.context["filter_options"]["exchanges"]}
        self.assertIn("okx", opts)
        self.assertIn("ArbScan", opts["okx"])
        self.assertIn("mexc", opts)
        self.assertEqual(opts.get("bybit"), "bybit")
        resp = self.client.get(URL, {"exchange": "okx", "kind": "arbitrage"})
        self.assertEqual(resp.context["filters"]["exchange"], "okx")
        ops = resp.context["opportunities"]
        self.assertEqual(len(ops), 1)
        self.assertIn("okx", ops[0]["direction"])

    def test_counts_and_limit_transparency(self):
        ts = self.now - timedelta(hours=1)
        for i in range(12):
            pair = self.pair_a if i == 0 else _pair(
                self.bybit, "C%02d/USDT:USDT" % i)
            _carry(pair, ts, net_apr=str(1 + i), actionable=(i == 0))
        self._arb({
            "price_opportunities": [
                {"symbol": "AAA/USDT:USDT", "buy_exchange": "bybit",
                 "sell_exchange": "mexc", "est_profit_usd": 4.0,
                 "net_spread_pct": 0.4, "gross_spread_pct": 0.5,
                 "actionable": False},
                {"symbol": "BBB/USDT:USDT", "buy_exchange": "bybit",
                 "sell_exchange": "okx", "est_profit_usd": 2.0,
                 "net_spread_pct": 0.2, "gross_spread_pct": 0.3,
                 "actionable": True}],
            "funding_opportunities": [],
            "exchange_errors": {},
        })
        resp = self.client.get(URL, {"kind": "carry"})
        c = resp.context["opportunity_blocks"]["carry"]["counts"]
        self.assertEqual((c["found"], c["filtered_out"], c["stale"]), (12, 0, 0))
        self.assertEqual((c["current"], c["shown"], c["actionable"]), (12, 10, 1))
        ops = resp.context["opportunities"]
        self.assertEqual(len(ops), 10)
        self.assertEqual(sum(1 for o in ops if o["actionable_text"] == "YES"), 1)
        self.assertContains(resp, "найдено 12")
        self.assertContains(resp, "показано 10")

        resp2 = self.client.get(URL, {"kind": "carry", "symbol": "AAA"})
        c2 = resp2.context["opportunity_blocks"]["carry"]["counts"]
        self.assertEqual((c2["found"], c2["filtered_out"]), (12, 11))
        self.assertEqual((c2["current"], c2["shown"]), (1, 1))
        self.assertEqual(len(resp2.context["opportunities"]), 1)

        r0 = self.client.get(URL, {"kind": "arbitrage"})
        c0 = r0.context["opportunity_blocks"]["arbitrage"]["counts"]
        self.assertEqual((c0["found"], c0["filtered_out"], c0["shown"]), (2, 0, 2))
        self.assertEqual(c0["actionable"], 1)
        self.assertEqual(len(r0.context["opportunities"]), 2)

        r3 = self.client.get(URL, {"kind": "arbitrage", "exchange": "mexc"})
        c3 = r3.context["opportunity_blocks"]["arbitrage"]["counts"]
        self.assertEqual((c3["found"], c3["filtered_out"], c3["shown"]), (2, 1, 1))
        self.assertEqual(c3["actionable"], 0)
        self.assertEqual(len(r3.context["opportunities"]), 1)
