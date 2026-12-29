"""Tests for Market Data Reliability Dashboard v1.1 (/data-quality/)."""
import re
from datetime import datetime, timedelta, timezone as dt_timezone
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
from apps.execution.models import SignalIdea
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    Candle,
    CandleObservation,
    CarrySnapshot,
    DerivativesMetric,
    FundingHistory,
    MoveEvent,
    MoveScan,
    OpenInterestHistory,
)
from apps.strategies.models import ArbScan

URL = "/data-quality/"
TIMEFRAMES = ("5m", "15m", "1h", "4h", "12h", "1d")


def _user(name):
    return User.objects.create_user(name, password="x")


def _staff(name):
    return User.objects.create_user(name, password="x", is_staff=True)


def _account(user, exchange_id="bybit", name="Test Bybit"):
    return ExchangeAccount.objects.create(
        user=user, name=name, exchange_id=exchange_id,
    )


def _pair(account, symbol):
    base = symbol.split("/")[0]
    return TradingPair.objects.create(
        exchange=account, symbol=symbol, base_asset=base,
        quote_asset="USDT", is_active=True,
    )


def _candle(pair, tf, ts, close="100"):
    d = Decimal(close)
    return Candle.objects.create(
        pair=pair, timeframe=tf, timestamp=ts,
        open=d, high=d, low=d, close=d, volume=Decimal("1000"),
    )


def _aligned_ts(now, tf):
    minutes = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "12h": 720, "1d": 1440}[tf]
    epoch = int(now.timestamp())
    epoch -= epoch % (minutes * 60)
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def _trusted_candle(pair, tf, ts, close="100"):
    d = Decimal(close)
    return Candle.objects.create(
        pair=pair, timeframe=tf, timestamp=ts,
        open=d, high=d, low=d, close=d, volume=Decimal("1000"),
        event_timestamp=ts, collection_timestamp=timezone.now(),
        source_exchange="bybit", status="OK",
        schema_ingestion_version="p3-08-test",
    )


def _fresh_all_candles(pair, now):
    for tf in TIMEFRAMES:
        _candle(pair, tf, _aligned_ts(now, tf))


def _fresh_derivatives(pair, now, report=10):
    return DerivativesMetric.objects.create(
        pair=pair, timestamp=now, funding_rate=Decimal("0.0001"),
        open_interest=Decimal("100"), open_interest_usd=Decimal("100000"),
        mark_price=Decimal("100"),
    ) if report else None


def _fresh_funding(pair, now):
    return FundingHistory.objects.create(
        pair=pair, timestamp=now, rate=Decimal("0.0001"),
        interval_hours=8, source="test",
    )


def _fresh_oi(pair, now):
    return OpenInterestHistory.objects.create(
        pair=pair, timestamp=now, open_interest=Decimal("100"),
        open_interest_usd=Decimal("100000"),
    )


def _carry_snapshot(pair, now):
    return CarrySnapshot.objects.create(
        pair=pair, timestamp=now, funding_rate=Decimal("0.0001"),
        gross_apr_pct=Decimal("10"), net_apr_pct=Decimal("8"),
    )


def _move_scan(account, now):
    return MoveScan.objects.create(account=account, seen_at=now, snapshot={})


def _liquidity_event(account, now):
    return LiquidityHunterEvent.objects.create(
        account=account, symbol="AAA/USDT:USDT", side="LONG",
        event_type="TEST", detected_at=now,
    )


class DataQualitySourceHealthTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_src")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    def test_source_health_exposes_interval_reason_and_check_timestamp(self):
        _candle(self.pair, "1h", self.now)
        _fresh_funding(self.pair, self.now)
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        candle = self._src(resp, "Candle (OHLCV)")
        self.assertEqual(candle["expected_interval_minutes"], 5)
        self.assertIsNotNone(candle["last_success_at"])
        self.assertTrue(candle["status_reason"])
        self.assertEqual(candle["rows"], 1)
        self.assertIn("1 / 1", candle["pair_coverage"])
        funding = self._src(resp, "FundingHistory")
        self.assertEqual(funding["expected_interval_minutes"], 60)
        self.assertTrue(funding["status_reason"])
        self.assertEqual(funding["status"], "FRESH")

    def test_error_is_unavailable_not_missing_and_isolated(self):
        # Failure of one source must not break other sources or the dashboard.
        with patch.object(Candle.objects, "filter", side_effect=RuntimeError("db error")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        candle = self._src(resp, "Candle (OHLCV)")
        self.assertEqual(candle["status"], "UNAVAILABLE")
        self.assertIsNone(candle["last_success_at"])
        self.assertIn("ошибка", candle["status_reason"].lower())
        funding = self._src(resp, "FundingHistory")
        self.assertEqual(funding["status"], "MISSING")
        self.assertIsNotNone(funding["last_success_at"])

    def test_scan_snapshot_uses_count_not_payload_and_expected_interval(self):
        scan = _move_scan(self.acc, self.now)
        resp = self.client.get(URL)
        src = self._src(resp, "MoveScan")
        self.assertEqual(src["status"], "FRESH")
        self.assertEqual(src["rows"], 1)
        self.assertEqual(src["last_ts"], scan.seen_at)
        self.assertEqual(src["expected_interval_minutes"], 1)

    def test_empty_and_unavailable_are_distinct_states(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._src(resp, "Candle (OHLCV)")["status"], "MISSING")
        trade_flow = self._src(resp, "TradeFlow / LocalOrderBook / CVD")
        self.assertEqual(trade_flow["status"], "UNAVAILABLE")
        self.assertIsNone(trade_flow["score"])
        self.assertEqual(trade_flow["score_state"], "UNAVAILABLE")


class DataQualityCoverageMatrixTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_matrix")
        self.client.force_login(self.staff)
        self.acc1 = _account(self.staff, "bybit", "Bybit 1")
        self.acc2 = _account(self.staff, "binance", "Binance 1")
        self.pair_a = _pair(self.acc1, "AAA/USDT:USDT")
        self.pair_b = _pair(self.acc2, "BBB/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def test_matrix_has_dimensions_metrics_filters_and_missing_rows(self):
        start = self.now - timedelta(hours=3)
        for i in range(4):
            if i == 1:
                continue  # 1 missing hourly bar; span 4h -> expected 4, bars 3
            _candle(self.pair_a, "1h", start + timedelta(hours=i))
        _candle(self.pair_a, "4h", self.now)
        _fresh_funding(self.pair_a, self.now)
        _fresh_oi(self.pair_a, self.now)
        _fresh_derivatives(self.pair_a, self.now)

        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        rows = resp.context["matrix"]
        self.assertTrue(rows)
        row = next(r for r in rows if r["source_key"] == "candle"
                   and r["symbol"] == "AAA/USDT:USDT" and r["timeframe"] == "1h")
        self.assertEqual(row["exchange"], "bybit")
        self.assertEqual(row["bars"], 3)
        self.assertEqual(row["expected_bars"], 4)
        self.assertEqual(row["missing_bars"], 1)
        self.assertEqual(row["duplicates"], 0)
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertLess(row["coverage_pct"], 100)
        self.assertIsNotNone(row["first_ts"])
        self.assertIsNotNone(row["last_ts"])
        # Missing pair/timeframe combination is visible, not silently absent.
        missing = next(r for r in rows if r["source_key"] == "candle"
                       and r["symbol"] == "BBB/USDT:USDT" and r["timeframe"] == "1h")
        self.assertFalse(missing["present"])
        self.assertEqual(missing["bars"], 0)
        self.assertEqual(missing["status"], "MISSING")
        self.assertTrue(any(r["source_key"] == "funding" for r in rows))
        self.assertTrue(any(r["source_key"] == "derivatives" for r in rows))
        self.assertTrue(any(r["source_key"] == "oi" for r in rows))

        # Filters work independently and together.
        filtered = self.client.get(URL, {
            "exchange": "binance", "symbol": "BBB", "timeframe": "1h",
            "source": "candle", "sort": "coverage_asc",
        })
        frows = filtered.context["matrix"]
        self.assertTrue(frows)
        self.assertTrue(all(r["exchange"] == "binance" for r in frows))
        self.assertTrue(all("BBB" in r["symbol"] for r in frows))
        self.assertTrue(all(r["timeframe"] == "1h" for r in frows))
        self.assertTrue(all(r["source_key"] == "candle" for r in frows))

    def test_matrix_source_filter_accepts_label_and_sorting(self):
        _candle(self.pair_a, "1h", self.now)
        _fresh_funding(self.pair_a, self.now)
        resp = self.client.get(URL, {"source": "FundingHistory"})
        rows = resp.context["matrix"]
        self.assertTrue(rows)
        self.assertTrue(all(r["source_key"] == "funding" for r in rows))
        resp = self.client.get(URL, {"sort": "coverage_asc"})
        scored = [r["coverage_pct"] for r in resp.context["matrix"]
                  if isinstance(r["coverage_pct"], (int, float))]
        self.assertTrue(scored)
        self.assertEqual(scored, sorted(scored))

    def test_matrix_is_bounded_and_reports_pagination(self):
        for i in range(3):
            p = _pair(self.acc1, f"P{i}/USDT:USDT")
            _candle(p, "1h", self.now)
        resp = self.client.get(URL, {"matrix_page": "999"})
        self.assertEqual(resp.status_code, 200)
        m = resp.context
        self.assertLessEqual(m["matrix_shown"], m["matrix_limit"])
        self.assertGreaterEqual(m["matrix_page"], 1)
        self.assertLessEqual(m["matrix_page"], m["matrix_pages"])
        self.assertIn("matrix_total", m)


class DataQualityDiagnosticsTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_diag")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def test_misaligned_and_future_timestamps_detected(self):
        start = self.now - timedelta(hours=4)
        _candle(self.pair, "1h", start)
        _candle(self.pair, "1h", start + timedelta(hours=1))
        _candle(self.pair, "1h", start + timedelta(hours=2, minutes=30))
        _candle(self.pair, "1h", start + timedelta(hours=3))
        _candle(self.pair, "1h", start + timedelta(hours=4))
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        d = resp.context["detail"]
        self.assertTrue(d["found"])
        self.assertGreaterEqual(d["misaligned"], 1)
        self.assertGreaterEqual(d["invalid_timestamps"], 1)
        self.assertEqual(d["status"], "INCOMPLETE")
        self.assertIsNotNone(d["first_problem"])
        self.assertIsNotNone(d["last_problem"])
        # Future timestamp is a separate anomaly.
        future_pair = _pair(self.acc, "FUT/USDT:USDT")
        _candle(future_pair, "1h", self.now + timedelta(hours=2))
        resp = self.client.get(URL, {"symbol": "FUT/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        d = resp.context["detail"]
        self.assertGreaterEqual(d["future_bars"], 1)
        self.assertEqual(d["status"], "INCOMPLETE")

    def test_detail_reports_boundaries_history_gap_and_staleness_separately(self):
        start = self.now - timedelta(hours=41)
        for i in range(41):
            if i == 20:
                continue
            _candle(self.pair, "1h", start + timedelta(hours=i))
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        d = resp.context["detail"]
        self.assertEqual(d["bars"], 40)
        self.assertEqual(d["gap_count"], 1)
        self.assertEqual(d["missing_bars"], 1)
        self.assertEqual(d["expected_bars"], 41)
        self.assertTrue(d["has_history"])
        self.assertEqual(d["freshness_status"], "FRESH")
        self.assertFalse(d["window_limited"])
        self.assertIsNotNone(d["first_problem"])
        self.assertIsNotNone(d["last_problem"])
        self.assertIn("after_text", d["first_problem"])

        stale_pair = _pair(self.acc, "OLD/USDT:USDT")
        old = self.now - timedelta(days=3)
        _candle(stale_pair, "1h", old)
        resp = self.client.get(URL, {"symbol": "OLD/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        d = resp.context["detail"]
        self.assertEqual(d["status"], "STALE")
        self.assertEqual(d["freshness_status"], "STALE")
        self.assertTrue(d["has_history"])

    def test_detail_helper_detects_duplicates_and_out_of_order(self):
        from apps.market_data import reliability
        self.assertTrue(hasattr(reliability, "_diagnose_stamps"))
        t0 = self.now
        stamps = [t0, t0 + timedelta(hours=2), t0 + timedelta(hours=1), t0]
        result = reliability._diagnose_stamps(stamps, 60, self.now)
        self.assertEqual(result["duplicates"], 1)
        self.assertGreaterEqual(result["out_of_order"], 1)
        self.assertIsNotNone(result["first_problem"])


class DataQualityDependencyImpactTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_dep")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _dep(resp, needle):
        return next(d for d in resp.context["dependencies"]
                    if needle in d["subsystem"])

    def test_unknown_dependency_is_not_declared_blocked(self):
        resp = self.client.get(URL)
        dep = self._dep(resp, "Unknown")
        self.assertEqual(dep["status"], "DEPENDENCY_UNKNOWN")
        self.assertFalse(dep["researched"])
        self.assertIn("не исследован", dep["reason"].lower())

    def test_dependency_statuses_ready_limited_blocked(self):
        # Make all researched dependencies clean for one pair.
        _fresh_all_candles(self.pair, self.now)
        _fresh_funding(self.pair, self.now)
        _fresh_derivatives(self.pair, self.now)
        _fresh_oi(self.pair, self.now)
        _move_scan(self.acc, self.now)
        MoveEvent.objects.create(
            account=self.acc, symbol="AAA/USDT:USDT",
            alerted_at=self.now, stage="early",
        )
        _liquidity_event(self.acc, self.now)
        _carry_snapshot(self.pair, self.now)
        ArbScan.objects.create(quotes_count=1, payload_json={})
        resp = self.client.get(URL)
        funding_dep = self._dep(resp, "Funding / Carry")
        self.assertEqual(funding_dep["status"], "READY")
        self.assertTrue(any(s["name"] == "FundingHistory"
                            for s in funding_dep["source_states"]))
        self.assertIn("FundingHistory", funding_dep["required_sources"])

        # OI history is a supporting source for Funding+OI Squeeze: missing -> LIMITED.
        OpenInterestHistory.objects.all().delete()
        resp = self.client.get(URL)
        oi_dep = self._dep(resp, "OI Squeeze")
        self.assertEqual(oi_dep["status"], "LIMITED")
        self.assertTrue(oi_dep["remediation"])

        # Order-flow/order-book confirmation is unavailable -> BLOCKED.
        orderflow = self._dep(resp, "Order-flow")
        self.assertEqual(orderflow["status"], "BLOCKED")
        self.assertTrue(orderflow["impact"])
        self.assertTrue(orderflow["remediation"])

        # LiquidityHunter with no data -> pump/liquidity confirmation blocked.
        LiquidityHunterEvent.objects.all().delete()
        resp = self.client.get(URL)
        lh = self._dep(resp, "LiquidityHunter")
        self.assertEqual(lh["status"], "BLOCKED")

        # Stale candles -> candle-dependent evaluation limited, pair/timeframe noted.
        Candle.objects.filter(pair=self.pair).update(
            timestamp=self.now - timedelta(days=3))
        resp = self.client.get(URL)
        candle_dep = self._dep(resp, "Candle")
        self.assertEqual(candle_dep["status"], "LIMITED")
        self.assertTrue(candle_dep["details"])
        self.assertIn("AAA/USDT:USDT", candle_dep["reason"] + " ".join(candle_dep["details"]))


class DataQualityScoresAndPrioritiesTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_score")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    def test_missing_not_good_and_unavailable_not_zero(self):
        resp = self.client.get(URL)
        missing = self._src(resp, "FundingHistory")
        unavailable = self._src(resp, "TradeFlow / LocalOrderBook / CVD")
        self.assertEqual(missing["score_state"], "SCORED")
        self.assertEqual(missing["score"], 0.0)
        self.assertIsNone(unavailable["score"])
        self.assertEqual(unavailable["score_state"], "UNAVAILABLE")
        health = resp.context["overall_health"]
        self.assertIn("TradeFlow / LocalOrderBook / CVD", health["unscored_sources"])
        self.assertNotIn("TradeFlow / LocalOrderBook / CVD", health["scored_sources"])
        self.assertTrue(health["reason"])
        self.assertNotEqual(health["state"], "HEALTHY")

    def test_pair_timeframe_score_and_explanation(self):
        start = self.now - timedelta(hours=3)
        for i in range(4):
            if i == 1:
                continue
            _candle(self.pair, "1h", start + timedelta(hours=i))
        resp = self.client.get(URL)
        row = next(r for r in resp.context["matrix"]
                   if r["source_key"] == "candle" and r["timeframe"] == "1h")
        self.assertIsNotNone(row["score"])
        self.assertEqual(row["score_state"], "SCORED")
        self.assertAlmostEqual(row["score"], round(100 * 3 / 4, 1), places=1)
        self.assertTrue(row["score_factors"])
        self.assertTrue(resp.context["score_formula"])

    def test_priorities_sorted_with_rationale_and_affected_subsystems(self):
        _fresh_all_candles(self.pair, self.now)
        _fresh_funding(self.pair, self.now)
        # Other sources remain missing/unavailable, creating priorities.
        resp = self.client.get(URL)
        priorities = resp.context["priorities"]
        self.assertTrue(priorities)
        scores = [p["priority_score"] for p in priorities]
        self.assertEqual(scores, sorted(scores, reverse=True))
        severities = [p["severity"] for p in priorities]
        self.assertTrue(all(s in ("CRITICAL", "HIGH", "MEDIUM", "LOW")
                            for s in severities))
        for p in priorities:
            self.assertTrue(p["rationale"])
            self.assertTrue(p["action"])
            self.assertNotIn(p["source"], ("Candle (OHLCV)", "FundingHistory"))
        self.assertTrue(all(p["source"] != "FRESH" for p in priorities))
        self.assertTrue(resp.context["priority_counts"])


class DataQualityUiAndPerformanceTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_ui")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    def test_all_seven_sections_are_rendered(self):
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        for title in (
            "Общее состояние данных", "Состояние источников", "Матрица покрытия",
            "Диагностика разрывов и дубликатов", "Влияние на зависимости",
            "Оценки надёжности", "Приоритеты восстановления",
        ):
            self.assertIn(title, html)

    def test_staff_only_get_only_read_only(self):
        user = _user("dq11_regular")
        self.client.force_login(user)
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.client.force_login(self.staff)
        for method in (self.client.post, self.client.put,
                       self.client.patch, self.client.delete):
            self.assertEqual(method(URL).status_code, 405)
        before = (
            Candle.objects.count(), FundingHistory.objects.count(),
            DerivativesMetric.objects.count(), SystemGlobalSettings.objects.count(),
            SignalIdea.objects.count(), SignalVerdict.objects.count(),
        )
        self.client.get(URL, {"symbol": "AAA/USDT:USDT", "timeframe": "1h"})
        after = (
            Candle.objects.count(), FundingHistory.objects.count(),
            DerivativesMetric.objects.count(), SystemGlobalSettings.objects.count(),
            SignalIdea.objects.count(), SignalVerdict.objects.count(),
        )
        self.assertEqual(before, after)
        resp = self.client.get(URL)
        for href in set(re.findall(r'href="(/[^"#]*)"', resp.content.decode("utf-8"))):
            if not href.startswith("/static/"):
                resolve(href.split("?", 1)[0].split("#", 1)[0])

    def test_query_count_is_bounded_and_independent_of_row_count(self):
        _fresh_all_candles(self.pair, self.now)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(self.client.get(URL).status_code, 200)
        p2 = _pair(self.acc, "BBB/USDT:USDT")
        p3 = _pair(self.acc, "CCC/USDT:USDT")
        _fresh_all_candles(p2, self.now)
        _fresh_all_candles(p3, self.now)
        # Add a modest history to all timeframes; no per-row queries.
        start = self.now - timedelta(hours=60)
        rows = []
        for pair in (self.pair, p2, p3):
            for tf in TIMEFRAMES:
                for i in range(20):
                    rows.append(Candle(
                        pair=pair, timeframe=tf,
                        timestamp=start + timedelta(hours=i),
                        open=Decimal("100"), high=Decimal("101"),
                        low=Decimal("99"), close=Decimal("100"),
                        volume=Decimal("10"),
                    ))
        Candle.objects.bulk_create(rows, batch_size=500)
        with CaptureQueriesContext(connection) as large:
            resp = self.client.get(URL)
            self.assertEqual(resp.status_code, 200)
        self.assertLessEqual(len(large), 35)
        self.assertEqual(len(large), len(small))
        self.assertGreater(resp.context["matrix_total"], 0)

    def test_large_selection_renders_within_reasonable_time(self):
        # 12k aggregate rows; dashboard must aggregate in SQL, not Python row loops.
        rows5 = []
        start5 = self.now - timedelta(minutes=5 * 12000)
        for i in range(12000):
            rows5.append(Candle(
                pair=self.pair, timeframe="5m",
                timestamp=start5 + timedelta(minutes=5 * i),
                open=Decimal("100"), high=Decimal("101"),
                low=Decimal("99"), close=Decimal("100"),
                volume=Decimal("10"),
            ))
        Candle.objects.bulk_create(rows5, batch_size=1000)
        import time
        started = time.perf_counter()
        resp = self.client.get(URL)
        elapsed = time.perf_counter() - started
        self.assertEqual(resp.status_code, 200)
        self.assertLess(elapsed, 8.0)
        self.assertEqual(resp.context["detail"]["requested"], False)
        row = next(r for r in resp.context["matrix"]
                   if r["source_key"] == "candle" and r["timeframe"] == "5m")
        self.assertEqual(row["bars"], 12000)
        self.assertEqual(row["expected_bars"], 12000)
        self.assertEqual(row["coverage_pct"], 100.0)


class DataQualityEdgeCaseTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_edge")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff)
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    def test_future_source_is_not_fresh(self):
        FundingHistory.objects.create(
            pair=self.pair, timestamp=self.now + timedelta(hours=2),
            rate=Decimal("0.0001"), interval_hours=8, source="test",
        )
        resp = self.client.get(URL)
        funding = self._src(resp, "FundingHistory")
        self.assertEqual(funding["status"], "INCOMPLETE")
        self.assertIn("будущем", funding["status_reason"].lower())
        self.assertIsNone(funding["score"])
        self.assertEqual(funding["score_state"], "UNAVAILABLE")
        row = next(r for r in resp.context["matrix"]
                   if r["source_key"] == "funding")
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertIsNone(row["score"])
        self.assertEqual(row["score_state"], "UNAVAILABLE")
        self.assertIn("будущем", row["status_reason"].lower())

    def test_partial_stale_pair_marks_candle_dependency_limited_and_priority(self):
        _fresh_all_candles(self.pair, self.now)
        pair_b = _pair(self.acc, "BBB/USDT:USDT")
        old = self.now - timedelta(days=3)
        for tf in TIMEFRAMES:
            _candle(pair_b, tf, old)
        resp = self.client.get(URL)
        candle_source = self._src(resp, "Candle (OHLCV)")
        # Global max timestamp is fresh, but pair_b rows in Coverage Matrix are stale.
        self.assertEqual(candle_source["status"], "FRESH")
        dep = next(d for d in resp.context["dependencies"]
                   if d["subsystem"] == "Candle-based strategy evaluation")
        self.assertEqual(dep["status"], "LIMITED")
        self.assertTrue(any("BBB/USDT:USDT" in item for item in dep["details"]))
        priority = next(p for p in resp.context["priorities"]
                        if p["source"] == "Candle (OHLCV)")
        self.assertEqual(priority["source_status"], "FRESH")
        self.assertEqual(priority["status"], "STALE")
        self.assertGreaterEqual(priority["affected_rows_count"], 5)
        self.assertIn("Coverage Matrix", priority["reason"])

    def test_matrix_duplicate_aggregate_is_penalized(self):
        from apps.market_data import reliability
        row = reliability._matrix_row(
            "candle", "Candle (OHLCV)", "bybit", "AAA/USDT:USDT", "1h",
            present=True, rows=5, distinct_ts=4,
            first_ts=self.now - timedelta(hours=4), last_ts=self.now,
            now=self.now, expected_interval_minutes=60,
        )
        self.assertEqual(row["duplicates"], 1)
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertLess(row["score"], 100.0)

    def test_actual_pagination_and_filter_preservation(self):
        for i in range(20):
            _pair(self.acc, f"P{i:02d}/USDT:USDT")
        resp = self.client.get(URL, {"exchange": "bybit"})
        m = resp.context
        self.assertGreater(m["matrix_pages"], 1)
        self.assertIsNone(m["matrix_prev_url"])
        self.assertIsNotNone(m["matrix_next_url"])
        page2 = self.client.get(URL, {"exchange": "bybit", "matrix_page": "2"})
        self.assertEqual(page2.context["matrix_page"], 2)
        self.assertIsNotNone(page2.context["matrix_prev_url"])

    def test_source_error_keeps_other_matrix_rows_and_no_write_sql(self):
        _fresh_funding(self.pair, self.now)
        with patch.object(Candle.objects, "filter", side_effect=RuntimeError("db error")):
            err_resp = self.client.get(URL)
        self.assertEqual(err_resp.status_code, 200)
        self.assertTrue(err_resp.context["matrix_errors"])
        self.assertTrue(any(r["source_key"] == "funding"
                            for r in err_resp.context["matrix"]))
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        write_re = re.compile(
            r"^\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", re.I)
        self.assertFalse([q["sql"] for q in queries
                          if write_re.search(q["sql"])])


class DataQualityTargetedFixTests(TestCase):
    """Regression coverage for Agent 2 findings D-01...D-06 and edges."""

    def setUp(self):
        self.staff = _staff("dq11_fix")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "Fix Bybit")
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    @staticmethod
    def _rows(resp, key):
        return [r for r in resp.context["matrix"] if r["source_key"] == key]

    def _seed_all_fresh(self):
        _fresh_all_candles(self.pair, self.now)
        _fresh_funding(self.pair, self.now)
        _fresh_oi(self.pair, self.now)
        _fresh_derivatives(self.pair, self.now)

    def _assert_source_error_isolated(self, model, source_name, source_key, other_keys):
        self._seed_all_fresh()
        with patch.object(model.objects, "filter", side_effect=RuntimeError("db error")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        failed_rows = self._rows(resp, source_key)
        self.assertTrue(failed_rows, "expected explicit UNAVAILABLE rows for " + source_key)
        for row in failed_rows:
            if source_key == "candle" and row["timeframe"] == "12h":
                self.assertEqual(row["status"], "EXCLUDED_FROM_TRUSTED")
                self.assertFalse(row["trusted"])
                self.assertEqual(row["coverage_pct"], "NOT_AVAILABLE")
                continue
            self.assertEqual(row["status"], "UNAVAILABLE")
            self.assertNotEqual(row["status"], "MISSING")
            self.assertIsNone(row["score"])
            self.assertEqual(row["score_state"], "UNAVAILABLE")
        self.assertFalse([r for r in failed_rows if r["status"] == "MISSING"])
        source = self._src(resp, source_name)
        self.assertEqual(source["status"], "UNAVAILABLE")
        self.assertIsNone(source["score"])
        self.assertEqual(source["score_state"], "UNAVAILABLE")
        # Other sources must keep their real FRESH data / rows.
        for key in other_keys:
            rows = self._rows(resp, key)
            self.assertTrue(rows, "missing unaffected rows for " + key)
            if key == "candle":
                active = [r for r in rows if r["timeframe"] != "12h"]
                excluded = [r for r in rows if r["timeframe"] == "12h"]
                self.assertTrue(all(r["status"] == "FRESH" for r in active),
                                "%s rows changed: %s" % (
                                    key, [(r["status"], r["status_reason"])
                                          for r in active]))
                self.assertTrue(excluded)
                self.assertTrue(all(r["status"] == "EXCLUDED_FROM_TRUSTED"
                                    for r in excluded))
            else:
                self.assertTrue(all(r["status"] == "FRESH" for r in rows),
                                "%s rows changed: %s" % (
                                    key, [(r["status"], r["status_reason"]) for r in rows]))
        # Dependencies and priorities must use UNAVAILABLE, not MISSING from the error.
        deps = [d for d in resp.context["dependencies"]
                if source_name in d["required_sources"]]
        self.assertTrue(deps)
        for dep in deps:
            self.assertIn(dep["status"], ("LIMITED", "BLOCKED"))
            self.assertNotIn(source_name + "=MISSING", dep["reason"])
            self.assertTrue(any(s["name"] == source_name and s["status"] == "UNAVAILABLE"
                                for s in dep["source_states"]))
            self.assertTrue(any(s["name"] == source_name and s["reason"].startswith("UNAVAILABLE")
                                for s in dep["source_states"]))
        priority = next(p for p in resp.context["priorities"]
                        if p["source"] == source_name)
        self.assertEqual(priority["status"], "UNAVAILABLE")
        self.assertEqual(priority["source_status"], "UNAVAILABLE")
        self.assertIn("UNAVAILABLE", priority["reason"])
        self.assertNotIn(source_name + "=MISSING", priority["reason"])

    def test_d01_candle_error_all_rows_unavailable_no_false_missing(self):
        self._assert_source_error_isolated(
            Candle, "Candle (OHLCV)", "candle", ("funding", "oi", "derivatives"))

    def test_d01_funding_error_all_rows_unavailable_no_false_missing(self):
        self._assert_source_error_isolated(
            FundingHistory, "FundingHistory", "funding", ("candle", "oi", "derivatives"))

    def test_d01_open_interest_error_all_rows_unavailable_no_false_missing(self):
        self._assert_source_error_isolated(
            OpenInterestHistory, "OpenInterestHistory", "oi",
            ("candle", "funding", "derivatives"))

    def test_d01_derivatives_error_all_rows_unavailable_no_false_missing(self):
        self._assert_source_error_isolated(
            DerivativesMetric, "DerivativesMetric", "derivatives",
            ("candle", "funding", "oi"))

    def test_d01_source_health_aggregate_error_still_marks_matrix_unavailable(self):
        # Even if only Source Health aggregate fails, matrix rows must not look fresh/missing.
        self._seed_all_fresh()
        with patch.object(FundingHistory.objects, "aggregate",
                          side_effect=RuntimeError("aggregate error")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._src(resp, "FundingHistory")["status"], "UNAVAILABLE")
        rows = self._rows(resp, "funding")
        self.assertTrue(rows)
        self.assertTrue(all(r["status"] == "UNAVAILABLE" for r in rows))
        self.assertTrue(all(r["score"] is None for r in rows))
        self.assertTrue(all(r["score_state"] == "UNAVAILABLE" for r in rows))

    def test_d02_view_does_not_claim_physical_insertion_order_detection(self):
        # Insert in non-chronological order: SQL ORDER BY timestamp cannot reveal it.
        t0 = self.now - timedelta(hours=3)
        for ts in (t0, t0 + timedelta(hours=2), t0 + timedelta(hours=1)):
            _candle(self.pair, "1h", ts)
        resp = self.client.get(URL, {"symbol": self.pair.symbol,
                                     "timeframe": "1h", "limit": "100"})
        detail = resp.context["detail"]
        self.assertIsNone(detail["out_of_order"])
        self.assertEqual(detail["order_semantics"], "sql_sorted_no_persisted_sequence")
        html = resp.content.decode("utf-8")
        self.assertNotIn("Не по порядку", html)
        self.assertIn("ORDER BY timestamp", html)
        self.assertIn("не проверяется", html)

    def test_d03_timeframe_support_semantics_and_funding_intervals(self):
        _fresh_all_candles(self.pair, self.now)
        FundingHistory.objects.create(
            pair=self.pair, timestamp=self.now, rate=Decimal("0.0001"),
            interval_hours=4, source="test",
        )
        _fresh_oi(self.pair, self.now)
        _fresh_derivatives(self.pair, self.now)

        # Supported intervals are explicitly declared.
        base = self.client.get(URL)
        support = base.context["source_timeframe_support"]
        self.assertIn("5m", support["Candle (OHLCV)"])
        self.assertIn("8h", support["FundingHistory"])
        self.assertEqual(support["OpenInterestHistory"], ("snapshot",))
        self.assertEqual(support["DerivativesMetric"], ("5m",))

        # 5m: Candle/Derivatives supported, Funding/OI NOT_APPLICABLE.
        resp = self.client.get(URL, {"timeframe": "5m"})
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "funding")))
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "oi")))
        self.assertTrue(all(r["status"] == "FRESH"
                            for r in self._rows(resp, "candle")))
        self.assertTrue(all(r["status"] == "FRESH"
                            for r in self._rows(resp, "derivatives")))
        for r in self._rows(resp, "funding") + self._rows(resp, "oi"):
            self.assertIsNone(r["score"])
            self.assertEqual(r["score_state"], "NOT_APPLICABLE")
            self.assertFalse(r["present"])

        # 1h: Candle supported; Funding observed at 4h -> NOT_APPLICABLE (not MISSING).
        resp = self.client.get(URL, {"timeframe": "1h"})
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "funding")))
        self.assertTrue(all(r["status"] == "FRESH"
                            for r in self._rows(resp, "candle")))
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "oi") + self._rows(resp, "derivatives")))

        # 4h: both Candle and Funding supported; funding present.
        resp = self.client.get(URL, {"timeframe": "4h"})
        fund_rows = self._rows(resp, "funding")
        self.assertTrue(fund_rows)
        self.assertTrue(all(r["status"] == "FRESH" and r["present"] for r in fund_rows))
        self.assertTrue(all(r["status"] == "FRESH"
                            for r in self._rows(resp, "candle")))

        # 8h: Candle does not support 8h; Funding pair cadence is 4h -> NOT_APPLICABLE.
        resp = self.client.get(URL, {"timeframe": "8h"})
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "candle")))
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "funding")))
        self.assertFalse([r for r in self._rows(resp, "funding")
                          if r["status"] == "MISSING"])

        # snapshot: only OI supported.
        resp = self.client.get(URL, {"timeframe": "snapshot"})
        self.assertTrue(all(r["status"] == "FRESH" and r["present"]
                            for r in self._rows(resp, "oi")))
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "candle")
                            + self._rows(resp, "funding")
                            + self._rows(resp, "derivatives")))

        # Pair with no funding at a supported 8h filter -> MISSING, not NOT_APPLICABLE.
        nofund = _pair(self.acc, "NOFUND/USDT:USDT")
        resp = self.client.get(URL, {"symbol": nofund.symbol, "timeframe": "8h"})
        fund_rows = self._rows(resp, "funding")
        self.assertTrue(fund_rows)
        self.assertTrue(all(r["status"] == "MISSING" for r in fund_rows))
        self.assertTrue(all(r["status"] == "NOT_APPLICABLE"
                            for r in self._rows(resp, "candle")
                            + self._rows(resp, "oi") + self._rows(resp, "derivatives")))

        # Funding with different intervals: actual intervals only, no false MISSING pairs.
        pair_f8 = _pair(self.acc, "F8/USDT:USDT")
        FundingHistory.objects.create(
            pair=pair_f8, timestamp=self.now, rate=Decimal("0.0001"),
            interval_hours=8, source="test",
        )
        pair_both = _pair(self.acc, "BOTH/USDT:USDT")
        for hours, ts in ((4, self.now), (8, self.now - timedelta(hours=4))):
            FundingHistory.objects.create(
                pair=pair_both, timestamp=ts, rate=Decimal("0.0001"),
                interval_hours=hours, source="test",
            )
        resp = self.client.get(URL, {"source": "funding"})
        rows = self._rows(resp, "funding")
        by_symbol = {}
        for r in rows:
            by_symbol.setdefault(r["symbol"], []).append(r)
        self.assertEqual({r["timeframe"] for r in by_symbol["AAA/USDT:USDT"]}, {"4h"})
        self.assertEqual({r["timeframe"] for r in by_symbol["F8/USDT:USDT"]}, {"8h"})
        self.assertEqual({r["timeframe"] for r in by_symbol["BOTH/USDT:USDT"]},
                         {"4h", "8h"})
        self.assertEqual({r["timeframe"] for r in by_symbol["NOFUND/USDT:USDT"]}, {"8h"})
        self.assertTrue(all(r["status"] != "MISSING"
                            for sym in ("AAA/USDT:USDT", "F8/USDT:USDT", "BOTH/USDT:USDT")
                            for r in by_symbol[sym]))
        self.assertTrue(all(r["status"] == "MISSING"
                            for r in by_symbol["NOFUND/USDT:USDT"]))

    def test_d04_dependency_and_priorities_are_global_not_filter_dependent(self):
        _fresh_all_candles(self.pair, self.now)
        pair_b = _pair(self.acc, "BBB/USDT:USDT")
        old = self.now - timedelta(days=3)
        for tf in TIMEFRAMES:
            _candle(pair_b, tf, old)
        base = self.client.get(URL)
        filtered = self.client.get(URL, {
            "exchange": "bybit", "symbol": "AAA", "timeframe": "1h",
            "source": "candle", "sort": "coverage_asc",
        })
        self.assertEqual(base.context["dependency_scope"], "GLOBAL")
        self.assertEqual(filtered.context["dependency_scope"], "GLOBAL")
        self.assertEqual(base.context["priorities_scope"], "GLOBAL")
        self.assertEqual(filtered.context["priorities_scope"], "GLOBAL")

        def dep_key(d):
            return (d["subsystem"], d["status"], d["reason"], d["remediation"],
                    tuple(d["required_sources"]), tuple(d["details"]))
        self.assertEqual(
            [dep_key(d) for d in base.context["dependencies"]],
            [dep_key(d) for d in filtered.context["dependencies"]],
        )

        def pri_key(p):
            return (p["source"], p["status"], p["source_status"], p["severity"],
                    p["priority_score"], tuple(p["rationale"]),
                    tuple(p["affected_subsystems"]), p["action"])
        self.assertEqual(
            [pri_key(p) for p in base.context["priorities"]],
            [pri_key(p) for p in filtered.context["priorities"]],
        )
        self.assertNotEqual(base.context["matrix_total"],
                            filtered.context["matrix_total"])

    def test_d05_limited_dependency_reason_is_recalculated(self):
        _fresh_all_candles(self.pair, self.now)
        pair_b = _pair(self.acc, "BBB/USDT:USDT")
        old = self.now - timedelta(days=3)
        for tf in TIMEFRAMES:
            _candle(pair_b, tf, old)
        resp = self.client.get(URL)
        dep = next(d for d in resp.context["dependencies"]
                   if d["subsystem"] == "Candle-based strategy evaluation")
        self.assertEqual(self._src(resp, "Candle (OHLCV)")["status"], "FRESH")
        self.assertEqual(dep["status"], "LIMITED")
        self.assertNotIn("Все требуемые источники доступны и свежи", dep["reason"])
        self.assertIn("Проблемные", dep["reason"])
        self.assertIn("Coverage Matrix", dep["remediation"])

    def test_d06_future_timestamp_consistent_source_matrix_and_detail(self):
        _candle(self.pair, "1h", self.now + timedelta(hours=2))
        FundingHistory.objects.create(
            pair=self.pair, timestamp=self.now + timedelta(hours=2),
            rate=Decimal("0.0001"), interval_hours=8, source="test",
        )
        resp = self.client.get(URL)
        for source_name, source_key in (
            ("Candle (OHLCV)", "candle"),
            ("FundingHistory", "funding"),
        ):
            source = self._src(resp, source_name)
            self.assertEqual(source["status"], "INCOMPLETE")
            self.assertIsNone(source["score"])
            self.assertEqual(source["score_state"], "UNAVAILABLE")
            self.assertIn("будущем", source["status_reason"].lower())
            rows = self._rows(resp, source_key)
            future_rows = [r for r in rows if r["timeframe"] in ("1h", "8h")]
            self.assertTrue(future_rows)
            for row in future_rows:
                self.assertEqual(row["status"], "INCOMPLETE")
                self.assertNotEqual(row["freshness_status"], "FRESH")
                self.assertIsNone(row["score"])
                self.assertEqual(row["score_state"], "UNAVAILABLE")
                self.assertIn("будущем", row["status_reason"].lower())
        detail = self.client.get(URL, {"symbol": self.pair.symbol,
                                       "timeframe": "1h", "limit": "100"}).context["detail"]
        self.assertEqual(detail["status"], "INCOMPLETE")
        self.assertNotEqual(detail["freshness_status"], "FRESH")

    def test_edge_diagnostics_none_naive_timezone_duplicates_invalid_offgrid(self):
        from apps.market_data import reliability
        t1 = self.now - timedelta(hours=2)
        t2 = self.now
        # None timestamp: no crash and explicitly tracked.
        res = reliability._diagnose_stamps([t1, None, t2], 60, self.now)
        self.assertEqual(res["none_timestamps"], 1)
        self.assertGreaterEqual(res["invalid_timestamps"], 1)
        # Naive timestamp is invalid.
        naive = self.now.replace(tzinfo=None)
        res = reliability._diagnose_stamps([naive], 60, self.now)
        self.assertEqual(res["naive"], 1)
        self.assertGreaterEqual(res["invalid_timestamps"], 1)
        # Same instant in different timezones is the same timestamp: duplicate,
        # but not out-of-order and not misaligned relative to the UTC grid.
        same = self.now.astimezone(dt_timezone(timedelta(hours=2)))
        res = reliability._diagnose_stamps([self.now, same], 60, self.now)
        self.assertEqual(res["duplicates"], 1)
        self.assertEqual(res["out_of_order"], 0)
        self.assertEqual(res["unique_bars"], 1)
        self.assertEqual(res["misaligned"], 0)
        # Duplicate first/last problem (adjacent grid timestamps, no gaps).
        dup1 = self.now - timedelta(hours=2)
        dup2 = self.now - timedelta(hours=1)
        res = reliability._diagnose_stamps([dup1, dup2, dup1, dup2], 60, self.now)
        self.assertEqual(res["duplicates"], 2)
        self.assertEqual(res["first_problem"]["kind"], "duplicate")
        self.assertEqual(res["first_problem"]["timestamp"], dup1)
        self.assertEqual(res["last_problem"]["kind"], "duplicate")
        self.assertEqual(res["last_problem"]["timestamp"], dup2)
        # Invalid first/last problem (adjacent off-grid timestamps, no gaps).
        offgrid1 = self.now - timedelta(hours=2) + timedelta(minutes=30)
        offgrid2 = self.now - timedelta(hours=1) + timedelta(minutes=30)
        res = reliability._diagnose_stamps([offgrid1, offgrid2], 60, self.now)
        self.assertEqual(res["misaligned"], 2)
        self.assertEqual(res["first_problem"]["kind"], "invalid_timestamp")
        self.assertEqual(res["first_problem"]["timestamp"], offgrid1)
        self.assertEqual(res["last_problem"]["kind"], "invalid_timestamp")
        self.assertEqual(res["last_problem"]["timestamp"], offgrid2)
        # Future timestamps are invalid and reported explicitly.
        f1 = self.now + timedelta(hours=2)
        f2 = self.now + timedelta(hours=3)
        res = reliability._diagnose_stamps([f1, f2], 60, self.now)
        self.assertEqual(res["future_bars"], 2)
        self.assertEqual(res["first_problem"]["kind"], "invalid_timestamp")
        self.assertEqual(res["first_problem"]["timestamp"], f1)
        self.assertEqual(res["last_problem"]["timestamp"], f2)
        # Off-grid pair: coverage metrics are NOT_AVAILABLE, not fabricated.
        res = reliability._diagnose_stamps(
            [t1, t1 + timedelta(minutes=30)], 60, self.now)
        self.assertGreaterEqual(res["misaligned"], 1)
        self.assertTrue(res["off_grid"])
        self.assertFalse(res["trusted"])
        self.assertEqual(res["coverage_pct"], reliability.NOT_AVAILABLE)
        self.assertEqual(res["expected_bars"], reliability.NOT_AVAILABLE)
        self.assertEqual(res["missing_bars"], reliability.NOT_AVAILABLE)
        self.assertIn("OFF_GRID_TIMESTAMPS", res["contract_reasons"])

    def test_edge_same_symbol_multiple_exchanges_detail_disambiguation(self):
        acc2 = _account(self.staff, "binance", "Fix Binance")
        pair2 = _pair(acc2, "AAA/USDT:USDT")
        t0 = self.now - timedelta(hours=1)
        _candle(pair2, "1h", t0)
        _candle(pair2, "1h", self.now)
        _candle(self.pair, "1h", self.now - timedelta(hours=3))
        _candle(self.pair, "1h", self.now)
        resp = self.client.get(URL, {"exchange": "binance",
                                     "symbol": "AAA/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        detail = resp.context["detail"]
        self.assertTrue(detail["found"])
        self.assertIn("id=%s" % pair2.pk, detail["pair_label"])
        self.assertEqual(detail["bars"], 2)
        # Without exchange the request is ambiguous and must fail closed, not pick silently.
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        detail = resp.context["detail"]
        self.assertFalse(detail["found"])
        self.assertEqual(detail["status"], "UNAVAILABLE")
        self.assertIn("binance", detail["message"])
        self.assertIn("bybit", detail["message"])

    def test_edge_same_symbol_three_exchanges_lists_all_exchanges(self):
        accounts = [self.acc]
        for exchange_id in ("binance", "okx"):
            acc = _account(self.staff, exchange_id, "Fix " + exchange_id)
            _pair(acc, "AAA/USDT:USDT")
            accounts.append(acc)
        resp = self.client.get(URL, {"symbol": "AAA/USDT:USDT",
                                     "timeframe": "1h", "limit": "100"})
        detail = resp.context["detail"]
        self.assertFalse(detail["found"])
        self.assertEqual(detail["status"], "UNAVAILABLE")
        for ex in ("bybit", "binance", "okx"):
            self.assertIn(ex, detail["message"])

    def test_f01_tradingpair_queryset_error_fails_closed(self):
        self._seed_all_fresh()
        pair_sources = (
            "Candle (OHLCV)", "FundingHistory",
            "OpenInterestHistory", "DerivativesMetric",
        )
        with patch.object(TradingPair.objects, "select_related",
                          side_effect=RuntimeError("pairs db error")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["matrix_errors"])
        self.assertIn("TradingPair", " ".join(resp.context["matrix_errors"]))
        for name in pair_sources:
            src = self._src(resp, name)
            self.assertEqual(src["status"], "UNAVAILABLE")
            self.assertIsNone(src["score"])
            self.assertEqual(src["score_state"], "UNAVAILABLE")
            self.assertIn("TradingPair", src["status_reason"])
        deps = [d for d in resp.context["dependencies"]
                if set(d["required_sources"]) & set(pair_sources)]
        self.assertTrue(deps)
        for dep in deps:
            self.assertIn(dep["status"], ("LIMITED", "BLOCKED"))
            self.assertIn("UNAVAILABLE", dep["reason"])
            self.assertIn("TradingPair", dep["reason"])
            self.assertIn("TradingPair", dep["remediation"])
            self.assertNotIn("Все требуемые источники доступны и свежи", dep["reason"])
        for name in pair_sources:
            priority = next(p for p in resp.context["priorities"]
                            if p["source"] == name)
            self.assertEqual(priority["status"], "UNAVAILABLE")
            self.assertIn("TradingPair", priority["reason"])
            self.assertGreater(priority["priority_score"], 0)
        html = resp.content.decode("utf-8")
        self.assertIn("TradingPair", html)

    def test_f01_tradingpair_count_error_also_fails_closed(self):
        self._seed_all_fresh()
        with patch.object(TradingPair.objects, "count",
                          side_effect=RuntimeError("count db error")):
            resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        for name in ("Candle (OHLCV)", "FundingHistory",
                     "OpenInterestHistory", "DerivativesMetric"):
            self.assertEqual(self._src(resp, name)["status"], "UNAVAILABLE")
            self.assertIsNone(self._src(resp, name)["score"])
        funding_dep = next(d for d in resp.context["dependencies"]
                           if d["subsystem"] == "Funding / Carry research")
        self.assertNotEqual(funding_dep["status"], "READY")
        self.assertIn("TradingPair", funding_dep["reason"])
        self.assertIn("TradingPair", funding_dep["remediation"])

    def test_f02_global_pair_limit_and_filter_match_outside_first_200(self):
        self._seed_all_fresh()
        for i in range(205):
            _pair(self.acc, "B%03d/USDT:USDT" % i)
        resp = self.client.get(URL)
        self.assertTrue(resp.context["matrix_pair_truncated"])
        self.assertEqual(resp.context["dependency_scope"], "GLOBAL_LIMITED")
        self.assertEqual(resp.context["priorities_scope"], "GLOBAL_LIMITED")
        self.assertEqual(resp.context["global_scope"], "GLOBAL_LIMITED")
        html = resp.content.decode("utf-8")
        self.assertIn("GLOBAL_LIMITED", html)
        self.assertIn("глобальная выборка ограничена", html.lower())

        # Pair B204 sorts after the first 200 global sample (AAA + B000..B198).
        resp2 = self.client.get(URL, {"symbol": "B204/USDT:USDT"})
        self.assertTrue(resp2.context["matrix_pair_truncated"])
        self.assertTrue(resp2.context["matrix_filter_outside_global_sample"])
        self.assertEqual(resp2.context["matrix"], [])
        self.assertEqual(resp2.context["dependency_scope"], "GLOBAL_LIMITED")
        html2 = resp2.content.decode("utf-8")
        self.assertIn("GLOBAL_LIMITED", html2)
        self.assertIn("за пределами", html2.lower())
        # Detail can still open the pair directly (fail-open only for its own lookup).
        detail_resp = self.client.get(URL, {
            "exchange": "bybit", "symbol": "B204/USDT:USDT",
            "timeframe": "1h", "limit": "100",
        })
        self.assertTrue(detail_resp.context["detail"]["found"])

    def test_auxiliary_outside_filter_query_three_states(self):
        from django.db.models.query import QuerySet
        self._seed_all_fresh()
        for i in range(205):
            _pair(self.acc, "B%03d/USDT:USDT" % i)

        # MATCH: coincidence exists outside the first 200 global pairs.
        match = self.client.get(URL, {"symbol": "B204/USDT:USDT"})
        self.assertEqual(match.context["matrix_filter_outside_state"], "MATCH")
        self.assertIs(match.context["matrix_filter_outside_global_sample"], True)

        # NO_MATCH: query succeeded and found nothing outside the global sample.
        no_match = self.client.get(URL, {"symbol": "NOSUCH/USDT:USDT"})
        self.assertEqual(no_match.context["matrix_filter_outside_state"], "NO_MATCH")
        self.assertIs(no_match.context["matrix_filter_outside_global_sample"], False)

        # UNAVAILABLE: q.exists() throws; must not become a false NO_MATCH.
        with patch.object(QuerySet, "exists", side_effect=RuntimeError("exists boom")):
            failed = self.client.get(URL, {"symbol": "B204/USDT:USDT"})
        self.assertEqual(failed.status_code, 200)
        self.assertEqual(failed.context["matrix_filter_outside_state"], "UNAVAILABLE")
        self.assertIsNone(failed.context["matrix_filter_outside_global_sample"])
        errors = " ".join(failed.context["matrix_errors"])
        self.assertIn("exists boom", errors)
        self.assertIn("UNAVAILABLE", errors)
        self.assertEqual(failed.context["dependency_scope"], "GLOBAL_LIMITED")
        self.assertEqual(failed.context["priorities_scope"], "GLOBAL_LIMITED")
        self.assertEqual(failed.context["matrix_scope"], "FILTERED_LIMITED")
        html = failed.content.decode("utf-8")
        self.assertIn("auxiliary", html.lower())
        self.assertIn("UNAVAILABLE", html)
        self.assertNotIn("Нет строк Coverage Matrix по текущему фильтру", html)
        self.assertNotIn("совпадений нет", html.lower())

    def test_f03_funding_interval_options_cover_1h_to_24h(self):
        resp = self.client.get(URL)
        options = resp.context["filter_options"]["timeframes"]
        for hours in range(1, 25):
            self.assertIn("%dh" % hours, options)
        html = resp.content.decode("utf-8")
        for tf in ("2h", "3h", "8h", "24h"):
            self.assertIn('value="%s"' % tf, html)
        pair2 = _pair(self.acc, "F2/USDT:USDT")
        FundingHistory.objects.create(
            pair=pair2, timestamp=self.now, rate=Decimal("0.0001"),
            interval_hours=2, source="test",
        )
        pair24 = _pair(self.acc, "F24/USDT:USDT")
        FundingHistory.objects.create(
            pair=pair24, timestamp=self.now, rate=Decimal("0.0001"),
            interval_hours=24, source="test",
        )
        r2 = self.client.get(URL, {"symbol": pair2.symbol,
                                   "source": "funding", "timeframe": "2h"})
        rows2 = self._rows(r2, "funding")
        self.assertTrue(rows2)
        self.assertTrue(all(r["status"] == "FRESH" and r["present"]
                            and r["timeframe"] == "2h" for r in rows2))
        r24 = self.client.get(URL, {"symbol": pair24.symbol,
                                    "source": "funding", "timeframe": "24h"})
        rows24 = self._rows(r24, "funding")
        self.assertTrue(rows24)
        self.assertTrue(all(r["status"] == "FRESH" and r["present"]
                            and r["timeframe"] == "24h" for r in rows24))

    def test_f04_score_formula_future_and_cap_wording(self):
        resp = self.client.get(URL)
        formula = resp.context["score_formula"]
        low = formula.lower()
        self.assertIn("будущий timestamp", low)
        self.assertIn("score=none", low)
        self.assertIn("score_state=unavailable", low)
        self.assertIn("99.9", formula)
        self.assertNotIn("stale/incomplete ограничены сверху 99.9", low)
        self.assertIn(formula, resp.content.decode("utf-8"))

    def test_edge_none_timestamps_do_not_increase_duplicates(self):
        from apps.market_data import reliability
        t0 = self.now
        res = reliability._diagnose_stamps([None, None, t0], 60, self.now)
        self.assertEqual(res["none_timestamps"], 2)
        self.assertEqual(res["duplicates"], 0)
        self.assertGreaterEqual(res["invalid_timestamps"], 2)
        res2 = reliability._diagnose_stamps([t0, None, t0], 60, self.now)
        self.assertEqual(res2["none_timestamps"], 1)
        self.assertEqual(res2["duplicates"], 1)

    def test_edge_offgrid_gap_steps_and_expected_bars_consistent(self):
        from apps.market_data import reliability
        t0 = self.now - timedelta(hours=4)
        for delta in (timedelta(minutes=30),
                      timedelta(hours=1, minutes=30),
                      timedelta(hours=2, minutes=30)):
            res = reliability._diagnose_stamps([t0, t0 + delta], 60, self.now)
            self.assertGreaterEqual(res["misaligned"], 1)
            self.assertTrue(res["off_grid"])
            self.assertFalse(res["trusted"])
            self.assertEqual(res["coverage_pct"], reliability.NOT_AVAILABLE)
            self.assertEqual(res["expected_bars"], reliability.NOT_AVAILABLE)
            self.assertEqual(res["missing_bars"], reliability.NOT_AVAILABLE)
            self.assertIn("OFF_GRID_TIMESTAMPS", res["contract_reasons"])
            self.assertEqual(res["gap_count"], len(res["gaps"]))
            if delta > timedelta(hours=1):
                self.assertTrue(res["gaps"])
                self.assertGreaterEqual(res["gaps"][0]["missing"], 1)
        row = reliability._matrix_row(
            "candle", "Candle (OHLCV)", "bybit", "AAA/USDT:USDT", "1h",
            present=True, rows=2, distinct_ts=2,
            first_ts=t0, last_ts=t0 + timedelta(minutes=30),
            now=self.now, expected_interval_minutes=60,
        )
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertIn("OFF_GRID_TIMESTAMPS", row["status_reason"])
        self.assertEqual(row["coverage_pct"], reliability.NOT_AVAILABLE)
        self.assertEqual(row["expected_bars"], reliability.NOT_AVAILABLE)
        self.assertEqual(row["missing_bars"], reliability.NOT_AVAILABLE)
        self.assertIsNone(row["score"])
        self.assertEqual(row["score_state"], "UNAVAILABLE")
        self.assertFalse(row["trusted"])
        self.assertEqual(row["provenance_status"], "INCOMPLETE")


class P308CandleDiagnosticAlignmentTests(TestCase):
    def setUp(self):
        self.staff = _staff("dq11_p308")
        self.client.force_login(self.staff)
        self.acc = _account(self.staff, "bybit", "P308 Bybit")
        self.pair = _pair(self.acc, "AAA/USDT:USDT")
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _src(resp, name):
        return next(s for s in resp.context["sources"] if s["name"] == name)

    @staticmethod
    def _rows(resp, key):
        return [r for r in resp.context["matrix"] if r["source_key"] == key]

    def test_p308_candle_12h_excluded_while_funding_12h_and_oi_remain_independent(self):
        for tf in TIMEFRAMES:
            _trusted_candle(self.pair, tf, _aligned_ts(self.now, tf))
        FundingHistory.objects.create(
            pair=self.pair, timestamp=self.now, rate=Decimal("0.0001"),
            interval_hours=12, source="test",
        )
        OpenInterestHistory.objects.create(
            pair=self.pair, timestamp=self.now, open_interest=Decimal("100"),
            open_interest_usd=Decimal("100000"),
        )
        resp = self.client.get(URL)
        self.assertEqual(resp.status_code, 200)
        candle = self._src(resp, "Candle (OHLCV)")
        self.assertEqual(candle["status"], "FRESH")
        self.assertEqual(candle["coverage"], "5 / 5 ТФ")
        self.assertEqual(candle["coverage_status"], "COMPLETE")
        self.assertIn("CANDLE_12H_EXCLUDED", candle["contract_reasons"])
        tf_extra = {e["tf"]: e for e in candle["extra"]}
        self.assertTrue(tf_extra["12h"]["excluded"])
        self.assertFalse(tf_extra["12h"]["trusted"])
        for tf in ("5m", "15m", "1h", "4h", "1d"):
            self.assertTrue(tf_extra[tf]["trusted"])
            self.assertFalse(tf_extra[tf]["excluded"])

        rows12 = [r for r in self._rows(resp, "candle")
                  if r["timeframe"] == "12h"]
        self.assertTrue(rows12)
        for row in rows12:
            self.assertEqual(row["status"], "EXCLUDED_FROM_TRUSTED")
            self.assertTrue(row["excluded_from_trusted"])
            self.assertFalse(row["trusted"])
            self.assertEqual(row["coverage_pct"], "NOT_AVAILABLE")
            self.assertEqual(row["expected_bars"], "NOT_AVAILABLE")
            self.assertEqual(row["missing_bars"], "NOT_AVAILABLE")
            self.assertIsNone(row["score"])
            self.assertEqual(row["score_state"], "UNAVAILABLE")
            self.assertIn("CANDLE_12H_EXCLUDED", row["contract_reasons"])
            self.assertIn("EXCLUDED_FROM_TRUSTED", row["status_reason"])

        filtered = self.client.get(URL, {"source": "candle", "timeframe": "12h"})
        frows = self._rows(filtered, "candle")
        self.assertTrue(frows)
        self.assertTrue(all(r["status"] == "EXCLUDED_FROM_TRUSTED"
                            for r in frows))

        detail = self.client.get(URL, {
            "exchange": "bybit", "symbol": self.pair.symbol,
            "timeframe": "12h", "limit": "100",
        }).context["detail"]
        self.assertEqual(detail["status"], "EXCLUDED_FROM_TRUSTED")
        self.assertTrue(detail["excluded_from_trusted"])
        self.assertFalse(detail["trusted"])
        self.assertEqual(detail["expected_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["missing_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["coverage_pct"], "NOT_AVAILABLE")

        fund = [r for r in self._rows(resp, "funding")
                if r["timeframe"] == "12h"]
        self.assertTrue(fund)
        self.assertTrue(all(r["status"] == "FRESH" and r["present"]
                            for r in fund))
        self.assertFalse(any(r["excluded_from_trusted"] for r in fund))
        oi = self._rows(resp, "oi")
        self.assertTrue(oi)
        self.assertTrue(all(r["status"] == "FRESH" and r["present"]
                            and r["timeframe"] == "snapshot" for r in oi))

    def test_p308_off_grid_trusted_series_not_available_and_untrusted(self):
        t0 = self.now - timedelta(hours=2) + timedelta(minutes=30)
        t1 = self.now - timedelta(hours=1) + timedelta(minutes=30)
        _trusted_candle(self.pair, "1h", t0)
        _trusted_candle(self.pair, "1h", t1)
        resp = self.client.get(URL)
        row = next(r for r in self._rows(resp, "candle")
                   if r["timeframe"] == "1h")
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertIn("OFF_GRID_TIMESTAMPS", row["status_reason"])
        self.assertEqual(row["expected_bars"], "NOT_AVAILABLE")
        self.assertEqual(row["missing_bars"], "NOT_AVAILABLE")
        self.assertEqual(row["coverage_pct"], "NOT_AVAILABLE")
        self.assertEqual(row["expected_text"], "NOT_AVAILABLE")
        self.assertEqual(row["coverage_text"], "NOT_AVAILABLE")
        self.assertFalse(row["trusted"])
        self.assertEqual(row["provenance_status"], "INCOMPLETE")
        self.assertIn("OFF_GRID_TIMESTAMPS", row["contract_reasons"])
        self.assertIsNone(row["score"])
        self.assertEqual(row["score_state"], "UNAVAILABLE")
        html = resp.content.decode("utf-8")
        self.assertIn("OFF_GRID_TIMESTAMPS", html)
        self.assertIn("NOT_AVAILABLE", html)

        detail = self.client.get(URL, {
            "exchange": "bybit", "symbol": self.pair.symbol,
            "timeframe": "1h", "limit": "100",
        }).context["detail"]
        self.assertEqual(detail["status"], "INCOMPLETE")
        self.assertTrue(detail["off_grid"])
        self.assertIn("OFF_GRID_TIMESTAMPS", detail["message"])
        self.assertIn("OFF_GRID_TIMESTAMPS", detail["contract_reasons"])
        self.assertEqual(detail["expected_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["missing_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["coverage_pct"], "NOT_AVAILABLE")
        self.assertEqual(detail["expected_text"], "NOT_AVAILABLE")
        self.assertEqual(detail["coverage_text"], "NOT_AVAILABLE")
        self.assertFalse(detail["trusted"])
        self.assertEqual(detail["provenance_status"], "INCOMPLETE")
        self.assertIsNone(detail["score"])
        self.assertEqual(detail["score_state"], "UNAVAILABLE")

    def test_p308_future_timestamps_never_fresh_or_high_score(self):
        future_ts = self.now + timedelta(hours=2)
        _trusted_candle(self.pair, "1h", future_ts)
        resp = self.client.get(URL)
        source = self._src(resp, "Candle (OHLCV)")
        self.assertEqual(source["status"], "INCOMPLETE")
        self.assertIsNone(source["score"])
        self.assertEqual(source["score_state"], "UNAVAILABLE")
        self.assertIn("FUTURE_TIMESTAMPS", source["contract_reasons"])
        self.assertIn("будущем", source["status_reason"].lower())
        row = next(r for r in self._rows(resp, "candle")
                   if r["timeframe"] == "1h")
        self.assertEqual(row["status"], "INCOMPLETE")
        self.assertNotEqual(row["status"], "FRESH")
        self.assertNotEqual(row["freshness_status"], "FRESH")
        self.assertEqual(row["expected_bars"], "NOT_AVAILABLE")
        self.assertEqual(row["missing_bars"], "NOT_AVAILABLE")
        self.assertEqual(row["coverage_pct"], "NOT_AVAILABLE")
        self.assertIn("FUTURE_TIMESTAMPS", row["status_reason"])
        self.assertIn("FUTURE_TIMESTAMPS", row["contract_reasons"])
        self.assertFalse(row["trusted"])
        self.assertIsNone(row["score"])
        self.assertEqual(row["score_state"], "UNAVAILABLE")

        detail = self.client.get(URL, {
            "exchange": "bybit", "symbol": self.pair.symbol,
            "timeframe": "1h", "limit": "100",
        }).context["detail"]
        self.assertEqual(detail["status"], "INCOMPLETE")
        self.assertNotEqual(detail["freshness_status"], "FRESH")
        self.assertGreaterEqual(detail["future_bars"], 1)
        self.assertEqual(detail["expected_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["missing_bars"], "NOT_AVAILABLE")
        self.assertEqual(detail["coverage_pct"], "NOT_AVAILABLE")
        self.assertIn("FUTURE_TIMESTAMPS", detail["contract_reasons"])
        self.assertFalse(detail["trusted"])
        self.assertIsNone(detail["score"])
        self.assertEqual(detail["score_state"], "UNAVAILABLE")

    def test_p308_zero_denominator_coverage_not_available(self):
        from apps.market_data import reliability
        res = reliability._diagnose_stamps([], 60, self.now)
        self.assertEqual(res["unique_bars"], 0)
        self.assertEqual(res["expected_bars"], reliability.NOT_AVAILABLE)
        self.assertEqual(res["missing_bars"], reliability.NOT_AVAILABLE)
        self.assertEqual(res["coverage_pct"], reliability.NOT_AVAILABLE)
        self.assertIn("ZERO_DENOMINATOR", res["contract_reasons"])
        self.assertFalse(res["trusted"])

    def test_p308_duplicates_per_pair_timeframe_reported_separately_fail_closed(self):
        from apps.market_data import reliability
        t0 = self.now - timedelta(hours=3)
        clean = reliability._matrix_row(
            "candle", "Candle (OHLCV)", "bybit", "AAA/USDT:USDT", "1h",
            present=True, rows=4, distinct_ts=4,
            first_ts=t0, last_ts=self.now, now=self.now,
            expected_interval_minutes=60,
        )
        dup = reliability._matrix_row(
            "candle", "Candle (OHLCV)", "bybit", "AAA/USDT:USDT", "1h",
            present=True, rows=5, distinct_ts=4,
            first_ts=t0, last_ts=self.now, now=self.now,
            expected_interval_minutes=60,
        )
        self.assertEqual(clean["duplicates"], 0)
        self.assertTrue(clean["trusted"])
        self.assertEqual(dup["duplicates"], 1)
        self.assertEqual(dup["duplicates_scope"], "pair_timeframe")
        self.assertEqual(dup["unique_bars"], 4)
        self.assertEqual(dup["expected_bars"], clean["expected_bars"])
        self.assertLessEqual(dup["coverage_pct"], clean["coverage_pct"])
        self.assertEqual(dup["status"], "INCOMPLETE")
        self.assertIn("DUPLICATES", dup["status_reason"])
        self.assertIn("DUPLICATES", dup["contract_reasons"])
        self.assertFalse(dup["trusted"])
        self.assertEqual(dup["provenance_status"], "UNTRUSTED")
        self.assertLess(dup["score"], 100.0)

        res_a = reliability._diagnose_stamps(
            [self.now - timedelta(hours=2), self.now - timedelta(hours=2),
             self.now - timedelta(hours=1)], 60, self.now)
        res_b = reliability._diagnose_stamps(
            [self.now - timedelta(hours=2), self.now - timedelta(hours=1)],
            60, self.now)
        self.assertEqual(res_a["duplicates"], 1)
        self.assertEqual(res_b["duplicates"], 0)
        self.assertTrue(res_a["duplicates_scope"] == "pair_timeframe")
        self.assertFalse(res_a["trusted"])
        self.assertTrue(res_b["trusted"])

    def test_p308_missing_error_unavailable_distinct(self):
        CandleObservation.objects.create(
            pair=self.pair, timeframe="1h", collection_timestamp=self.now,
            status="ERROR", reason_code="FETCH_FAILED", detail="test error",
        )
        CandleObservation.objects.create(
            pair=self.pair, timeframe="15m", collection_timestamp=self.now,
            status="MISSING", reason_code="NO_CLOSE", detail="no close",
        )
        resp = self.client.get(URL, {"source": "candle"})
        rows = {r["timeframe"]: r for r in self._rows(resp, "candle")}
        error_row = rows["1h"]
        self.assertEqual(error_row["status"], "ERROR")
        self.assertTrue(error_row["error"])
        self.assertNotEqual(error_row["status"], "MISSING")
        self.assertNotEqual(error_row["status"], "UNAVAILABLE")
        self.assertEqual(error_row["observation_status"], "ERROR")
        self.assertEqual(error_row["observation_reason"], "FETCH_FAILED")
        self.assertIsNone(error_row["score"])
        self.assertEqual(error_row["score_state"], "UNAVAILABLE")
        self.assertEqual(error_row["coverage_pct"], "NOT_AVAILABLE")
        missing_obs_row = rows["15m"]
        self.assertEqual(missing_obs_row["status"], "MISSING")
        self.assertEqual(missing_obs_row["observation_status"], "MISSING")
        self.assertEqual(missing_obs_row["observation_reason"], "NO_CLOSE")
        self.assertNotEqual(missing_obs_row["status"], "ERROR")
        self.assertEqual(missing_obs_row["score_state"], "SCORED")
        plain_missing = rows["5m"]
        self.assertEqual(plain_missing["status"], "MISSING")
        self.assertNotEqual(plain_missing["status"], "ERROR")
        self.assertEqual(self._src(resp, "Candle (OHLCV)")["status"], "ERROR")

        with patch.object(Candle.objects, "filter",
                          side_effect=RuntimeError("db error")):
            failed = self.client.get(URL, {"source": "candle"})
        failed_rows = {r["timeframe"]: r for r in self._rows(failed, "candle")}
        unavail = failed_rows["1h"]
        self.assertEqual(unavail["status"], "UNAVAILABLE")
        self.assertNotEqual(unavail["status"], "MISSING")
        self.assertNotEqual(unavail["status"], "ERROR")
        self.assertIsNone(unavail["score"])
        self.assertEqual(unavail["score_state"], "UNAVAILABLE")
        self.assertEqual(failed_rows["12h"]["status"], "EXCLUDED_FROM_TRUSTED")
        self.assertEqual(self._src(failed, "Candle (OHLCV)")["status"],
                         "UNAVAILABLE")

    def test_p308_legacy_rows_untrusted_unchanged_and_explicit(self):
        for tf in TIMEFRAMES:
            _candle(self.pair, tf, _aligned_ts(self.now, tf))
        row_obj = Candle.objects.get(pair=self.pair, timeframe="1h")
        before = Candle.objects.filter(pk=row_obj.pk).values().get()
        resp = self.client.get(URL, {"symbol": self.pair.symbol,
                                     "timeframe": "1h", "limit": "100"})
        source = self._src(resp, "Candle (OHLCV)")
        self.assertEqual(source["status"], "FRESH")
        self.assertFalse(source["trusted"])
        self.assertEqual(source["provenance_status"], "LEGACY_UNTRUSTED")
        self.assertTrue(source["legacy_untrusted"])
        self.assertEqual(source["legacy_rows"], 6)
        self.assertIn("LEGACY_ROW", source["contract_reasons"])
        self.assertIn("LEGACY_UNTRUSTED", source["status_reason"])
        matrix_row = next(r for r in self._rows(resp, "candle")
                          if r["timeframe"] == "1h")
        self.assertFalse(matrix_row["trusted"])
        self.assertEqual(matrix_row["provenance_status"], "LEGACY_UNTRUSTED")
        self.assertTrue(matrix_row["legacy_untrusted"])
        self.assertEqual(matrix_row["legacy_rows"], 1)
        self.assertIn("LEGACY_ROW", matrix_row["contract_reasons"])
        self.assertIn("LEGACY_UNTRUSTED", matrix_row["status_reason"])
        detail = resp.context["detail"]
        self.assertFalse(detail["trusted"])
        self.assertEqual(detail["provenance_status"], "LEGACY_UNTRUSTED")
        self.assertTrue(detail["legacy_untrusted"])
        self.assertEqual(detail["legacy_rows"], 1)
        self.assertIn("LEGACY_ROW", detail["contract_reasons"])
        self.assertIn("LEGACY_UNTRUSTED", detail["message"])
        after = Candle.objects.filter(pk=row_obj.pk).values().get()
        self.assertEqual(before, after)
