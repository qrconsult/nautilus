import json
import tempfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.decision.advisor import NautilusAdvisorService
from apps.decision.macro_analogs import MacroAnalogService, _resolve_deepest_pair
from apps.decision.sources import parse_rss_or_atom
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, GeopoliticalEvent, MacroSeriesPoint
from scripts.nautilus_mcp import call_tool


def _seed_daily_candles(
    pair: TradingPair,
    start_date: date,
    num_days: int,
    base_price: float = 50000.0,
    daily_closes: dict[date, float] | None = None,
    timeframe: str = '1d',
) -> None:
    """Create daily candles with deterministic OHLC around close."""
    objs = []
    daily_closes = daily_closes or {}
    for idx in range(num_days):
        d = start_date + timedelta(days=idx)
        close_px = float(daily_closes.get(d, base_price))
        open_px = close_px * 0.995
        high_px = close_px * 1.03
        low_px = close_px * 0.96
        ts = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=timezone.utc)
        objs.append(
            Candle(
                pair=pair,
                timeframe=timeframe,
                timestamp=ts,
                open=Decimal(f'{open_px:.4f}'),
                high=Decimal(f'{high_px:.4f}'),
                low=Decimal(f'{low_px:.4f}'),
                close=Decimal(f'{close_px:.4f}'),
                volume=Decimal('1000.0000'),
            )
        )
    Candle.objects.bulk_create(objs)


def _seed_macro_series(
    series_code: str,
    start_date: date,
    values: list[float],
    source: str = 'fred',
    publish_hour: int = 20,
) -> None:
    objs = []
    for idx, val in enumerate(values):
        d = start_date + timedelta(days=idx)
        pub_at = datetime(d.year, d.month, d.day, publish_hour, 0, 0, tzinfo=timezone.utc)
        objs.append(
            MacroSeriesPoint(
                series_code=series_code,
                source=source,
                observation_date=d,
                published_at=pub_at,
                value=Decimal(f'{val:.6f}'),
            )
        )
    MacroSeriesPoint.objects.bulk_create(objs)


def _build_shock_timeline(
    start_date: date,
    total_days: int,
    shock_offsets: list[int],
    include_oil_spike: bool = True,
    include_gpr_spike: bool = True,
) -> tuple[list[float], list[float], list[float]]:
    """
    Build daily VIX, WTI, and GPR series over `total_days` where `shock_offsets`
    produce RISK_OFF (+ oil SPIKE_UP + geo HIGH) and non-shock days stay calm.
    """
    vix = [14.0] * total_days
    wti = [70.0 + ((i % 3) - 1) * 0.3 for i in range(total_days)]
    gpr = [100.0 + ((i % 4) - 1.5) * 1.5 for i in range(total_days)]
    for off in shock_offsets:
        if 0 <= off < total_days:
            vix[off] = 32.0
            if include_oil_spike:
                wti[off] = 85.0
            if include_gpr_spike:
                gpr[off] = 240.0
    return vix, wti, gpr


class MacroAnalogServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='analog_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )

    def test_finds_similar_regimes_using_gpr_and_fred_without_news_events(self):
        # Zero GeopoliticalEvent rows in DB: must work purely from FRED + GPR + Candles
        self.assertEqual(GeopoliticalEvent.objects.count(), 0)

        start = date(2025, 1, 1)
        total_days = 220
        # 6 well-spaced historical shocks + 1 current shock on the final day (day 219)
        past_shocks = [30, 55, 80, 105, 130, 155]
        all_shocks = past_shocks + [219]
        vix, wti, gpr = _build_shock_timeline(start, total_days, all_shocks)

        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        # Make price drop -5% 7 days after each past shock so returns are deterministic
        daily_closes: dict[date, float] = {}
        for off in past_shocks:
            d0 = start + timedelta(days=off)
            daily_closes[d0] = 50000.0
            for h in range(1, 15):
                daily_closes[d0 + timedelta(days=h)] = 47500.0  # -5.0%

        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0, daily_closes=daily_closes)

        as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)  # start + 220d - 1d = 2025-08-08; +1d so last candle closed
        res = MacroAnalogService.find_similar_regimes('BTC/USDT:USDT', as_of=as_of)

        self.assertTrue(res['available'])
        self.assertEqual(res['symbol'], 'BTC/USDT:USDT')
        self.assertEqual(res['current_bucket']['macro_regime'], 'RISK_OFF')
        self.assertEqual(res['current_bucket']['oil_shock'], 'SPIKE_UP')
        self.assertEqual(res['current_bucket']['geo_stress'], 'HIGH')
        self.assertEqual(res['match_level'], 'strict')
        self.assertEqual(res['sample_size'], 6)

        self.assertIn(7, res['horizons'])
        h7 = res['horizons'][7]
        self.assertEqual(h7['sample_size'], 6)
        self.assertAlmostEqual(h7['median_return_pct'], -5.0, places=1)
        self.assertEqual(h7['win_rate_pct'], 0.0)
        self.assertLess(h7['median_mae_pct'], 0.0)

        self.assertLessEqual(len(res['episodes']), 5)
        self.assertEqual(len(res['episodes']), 5)
        self.assertIn('date', res['episodes'][0])
        self.assertIn('return_7d_pct', res['episodes'][0])
        self.assertIn('rag_context', res['episodes'][0])
        self.assertIsInstance(res['episodes'][0]['rag_context'], list)
        self.assertIn('Исторические аналоги', res['summary_line'])
        self.assertIn('BTC', res['summary_line'])

    def test_enforces_7_day_episode_cooldown_spacing(self):
        start = date(2025, 1, 1)
        total_days = 180
        # Create 10 consecutive shock days (days 40..49) -> should collapse to at most 2 episodes with 7d spacing
        # Plus 4 more isolated shocks at days 70, 90, 110, 130 -> total 6 spaced episodes (days 40, 47, 70, 90, 110, 130)
        # Plus current shock on day 179
        past_shocks = list(range(40, 50)) + [70, 90, 110, 130]
        all_shocks = past_shocks + [179]
        vix, wti, gpr = _build_shock_timeline(start, total_days, all_shocks)

        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')
        _seed_daily_candles(self.pair, start, total_days, base_price=60000.0)

        as_of = datetime(2025, 7, 1, 23, 59, 59, tzinfo=timezone.utc)
        res = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, min_spacing_days=7, min_sample_size=5,
        )

        self.assertTrue(res['available'])
        self.assertEqual(res['sample_size'], 6)

        # Verify returned episode dates are all at least 7 days apart
        ep_dates = sorted(date.fromisoformat(ep['date']) for ep in res['episodes'])
        for d1, d2 in zip(ep_dates, ep_dates[1:]):
            self.assertGreaterEqual((d2 - d1).days, 7)

        # Now test that a single cluster of 10 consecutive days ALONE fails min_sample_size=5
        MacroSeriesPoint.objects.all().delete()
        cluster_only = list(range(40, 50)) + [179]
        vix2, wti2, gpr2 = _build_shock_timeline(start, total_days, cluster_only)
        _seed_macro_series('VIXCLS', start, vix2)
        _seed_macro_series('DCOILWTICO', start, wti2)
        _seed_macro_series('GPR_INDEX', start, gpr2, source='gpr')

        res_cluster = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, min_spacing_days=7, min_sample_size=5,
        )
        self.assertFalse(res_cluster['available'])
        self.assertEqual(res_cluster['match_level'], 'insufficient')
        self.assertLess(res_cluster['sample_size'], 5)

    def test_strict_anti_lookahead_excludes_episodes_whose_horizon_exceeds_as_of(self):
        start = date(2025, 1, 1)
        total_days = 160
        # 5 past shocks well before as_of (day 130) + 1 shock at day 125 (5 days before as_of: 3d ok, 7d/14d exceed as_of)
        # + 1 future shock at day 145 (AFTER as_of) that must NEVER be seen
        # Current date for as_of is day 130 (2025-05-11), so shock on day 130 sets current bucket
        early_shocks = [25, 45, 65, 85, 105]
        recent_shock = 125
        current_day = 130
        future_shock = 145

        vix, wti, gpr = _build_shock_timeline(
            start, total_days, early_shocks + [recent_shock, current_day, future_shock],
        )
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        # Put extreme +900% price jump on day 131..159 so any look-ahead leakage would visibly distort returns
        daily_closes: dict[date, float] = {}
        for idx in range(total_days):
            d = start + timedelta(days=idx)
            daily_closes[d] = 50000.0 if idx <= current_day else 500000.0
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0, daily_closes=daily_closes)

        # as_of = 2025-05-12 00:00:00 UTC -> last closed 1d candle is 2025-05-11 (day 130)
        as_of_date = start + timedelta(days=current_day)
        as_of = datetime(as_of_date.year, as_of_date.month, as_of_date.day, 23, 59, 59, tzinfo=timezone.utc)
        # Note: closed_candle_cutoff('1d', as_of) = 2025-05-10 23:59:59 -> last closed candle is day 129 (2025-05-10).
        # For day 125: 125 + 3 = 128 <= 129 (closed!), 125 + 7 = 132 > 129 (excluded!), 125 + 14 = 139 > 129 (excluded!)
        res = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, horizons=(3, 7, 14), min_spacing_days=7, min_sample_size=5,
        )

        self.assertTrue(res['available'])
        # 5 early shocks + 1 recent shock (day 125 has valid 3d horizon) = 6 for 3d,
        # but ONLY 5 for 7d and 14d (day 125 excluded from 7d/14d, day 145 never visible)
        self.assertEqual(res['horizons'][3]['sample_size'], 6)
        self.assertEqual(res['horizons'][7]['sample_size'], 5)
        self.assertEqual(res['horizons'][14]['sample_size'], 5)
        self.assertAlmostEqual(res['horizons'][3]['median_return_pct'], 0.0, places=2)
        self.assertAlmostEqual(res['horizons'][7]['median_return_pct'], 0.0, places=2)
        self.assertAlmostEqual(res['horizons'][14]['median_return_pct'], 0.0, places=2)

        # Verify no future episode date > as_of_date appears
        for ep in res['episodes']:
            self.assertLess(date.fromisoformat(ep['date']), as_of_date)

    def test_insufficient_sample_size_returns_unavailable(self):
        start = date(2025, 1, 1)
        total_days = 100
        # Only 2 historical shocks + 1 current shock -> insufficient even at relaxed_macro_only
        vix, wti, gpr = _build_shock_timeline(start, total_days, [20, 50, 99])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0)

        as_of = datetime(2025, 4, 12, 0, 0, 0, tzinfo=timezone.utc)
        res = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, min_sample_size=5,
        )

        self.assertFalse(res['available'])
        self.assertEqual(res['match_level'], 'insufficient')
        self.assertLess(res['sample_size'], 5)
        self.assertEqual(res['episodes'], [])
        self.assertIn('недостаточно', res['summary_line'].lower())

    def test_mcp_similar_historical_regimes_returns_real_analogs(self):
        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        vix, wti, gpr = _build_shock_timeline(start, total_days, past_shocks + [219])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0)

        res = call_tool(
            'nautilus_similar_historical_regimes',
            {'symbol': 'BTC/USDT:USDT', 'horizon_days': 14, 'as_of': '2025-08-09'},
        )

        self.assertTrue(res['available'])
        self.assertNotIn('status', res)
        self.assertEqual(res['symbol'], 'BTC/USDT:USDT')
        self.assertEqual(res['match_level'], 'strict')
        self.assertEqual(res['sample_size'], 6)
        self.assertIn(14, res['horizons'])
        self.assertIn('summary_line', res)

    def test_advisor_market_context_includes_macro_analogs_when_available(self):
        fake_analogs = {
            'available': True,
            'symbol': 'BTC/USDT:USDT',
            'match_level': 'strict',
            'sample_size': 6,
            'summary_line': 'Исторические аналоги (RISK_OFF / SPIKE_UP, n=6): BTC за 7д медиана -3.4%, win-rate 25%, MAE -7.2%',
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.macro_analogs.MacroAnalogService.find_similar_regimes', return_value=fake_analogs):
                ctx = NautilusAdvisorService._build_market_context(
                    'Что по BTC?', self.account, symbol='BTC/USDT:USDT', tf='4h',
                )
        self.assertEqual(ctx['macro_analogs'], fake_analogs)
        self.assertIn(fake_analogs['summary_line'], ctx['facts_text'])

    def test_resolve_deepest_pair_across_exchanges_when_given_trading_pair(self):
        other_account = ExchangeAccount.objects.create(
            user=self.user, name='OKX', exchange_id='okx', balance_usdt=Decimal('1000'),
        )
        deep_pair = TradingPair.objects.create(
            exchange=other_account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )

        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        vix, wti, gpr = _build_shock_timeline(start, total_days, past_shocks + [219])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        # self.pair has 0 candles while deep_pair has 220 1d candles
        _seed_daily_candles(deep_pair, start, total_days, base_price=50000.0)
        self.assertEqual(_resolve_deepest_pair(self.pair), deep_pair)

        # Even with 5 sparse candles on self.pair, deep_pair must still be chosen
        _seed_daily_candles(self.pair, start + timedelta(days=210), 5, base_price=50000.0)
        self.assertEqual(_resolve_deepest_pair(self.pair), deep_pair)

        as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)
        res = MacroAnalogService.find_similar_regimes(self.pair, as_of=as_of)
        self.assertTrue(res['available'])
        self.assertEqual(res['sample_size'], 6)

    def test_calendar_date_horizon_lookup_handles_candle_gaps_and_all_zero_unavailable(self):
        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        vix, wti, gpr = _build_shock_timeline(start, total_days, past_shocks + [219])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        # Price flat 50000 except extreme 999999 on day 30+10 so shifting index on gap would explode
        gap_ep_date = start + timedelta(days=30)
        daily_closes = {gap_ep_date + timedelta(days=10): 999999.0}
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0, daily_closes=daily_closes)

        # Delete the +7d candle for the first shock episode (day 37)
        missing_7d_ts = datetime(
            (gap_ep_date + timedelta(days=7)).year,
            (gap_ep_date + timedelta(days=7)).month,
            (gap_ep_date + timedelta(days=7)).day,
            0, 0, 0, tzinfo=timezone.utc,
        )
        Candle.objects.filter(pair=self.pair, timeframe='1d', timestamp=missing_7d_ts).delete()

        as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)
        res = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, horizons=(3, 7, 14), min_sample_size=5,
        )
        self.assertTrue(res['available'])
        # 6 episodes for 3d and 14d, ONLY 5 for 7d (gap episode skipped, not shifted to +10d)
        self.assertEqual(res['horizons'][3]['sample_size'], 6)
        self.assertEqual(res['horizons'][7]['sample_size'], 5)
        self.assertEqual(res['horizons'][14]['sample_size'], 6)
        self.assertAlmostEqual(res['horizons'][7]['median_return_pct'], 0.0, places=2)

        # Now delete all horizon target bars (+3d, +7d, +14d) or set closes=0 so all horizons have sample_size == 0
        Candle.objects.filter(pair=self.pair).update(close=Decimal('0.0000'))
        res_zero = MacroAnalogService.find_similar_regimes(
            self.pair, as_of=as_of, horizons=(3, 7, 14), min_sample_size=5,
        )
        self.assertFalse(res_zero['available'])
        self.assertEqual(res_zero['sample_size'], 0)
        self.assertEqual(res_zero['horizons'], {})

    def test_4h_to_1d_candle_aggregation_fallback(self):
        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        vix, wti, gpr = _build_shock_timeline(start, total_days, past_shocks + [219])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        # Only 5 1d candles (< 30) so service must aggregate 4h candles into daily bars
        _seed_daily_candles(self.pair, start + timedelta(days=210), 5, base_price=50000.0, timeframe='1d')

        # Seed 220 days of 4h candles (6 bars per day), dropping -4% 7d after each shock
        shock_7d_targets = {start + timedelta(days=off + 7) for off in past_shocks}
        objs_4h = []
        for day_idx in range(total_days):
            d = start + timedelta(days=day_idx)
            close_px = 48000.0 if d in shock_7d_targets else 50000.0
            for slot in range(6):
                ts = datetime(d.year, d.month, d.day, slot * 4, 0, 0, tzinfo=timezone.utc)
                objs_4h.append(
                    Candle(
                        pair=self.pair,
                        timeframe='4h',
                        timestamp=ts,
                        open=Decimal('49800.0000'),
                        high=Decimal('50500.0000'),
                        low=Decimal('47500.0000'),
                        close=Decimal(f'{close_px:.4f}'),
                        volume=Decimal('100.0000'),
                    )
                )
        Candle.objects.bulk_create(objs_4h)

        as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)
        res = MacroAnalogService.find_similar_regimes(self.pair, as_of=as_of)
        self.assertTrue(res['available'])
        self.assertEqual(res['sample_size'], 6)
        self.assertAlmostEqual(res['horizons'][7]['median_return_pct'], -4.0, places=1)

    def test_cascade_relaxation_macro_oil_and_macro_only(self):
        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0)

        # Case 1: Past shocks have RISK_OFF + oil SPIKE_UP + geo LOW; current day adds GPR spike (geo HIGH)
        vix, wti, gpr = _build_shock_timeline(
            start, total_days, past_shocks, include_oil_spike=True, include_gpr_spike=False,
        )
        vix[219] = 32.0
        wti[219] = 85.0
        gpr[219] = 240.0
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')

        as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)
        res_oil = MacroAnalogService.find_similar_regimes(self.pair, as_of=as_of)
        self.assertTrue(res_oil['available'])
        self.assertEqual(res_oil['match_level'], 'relaxed_macro_oil')
        self.assertEqual(res_oil['sample_size'], 6)

        # Case 2: Past shocks have RISK_OFF + oil NORMAL + geo LOW; current day has oil SPIKE_UP + geo HIGH
        MacroSeriesPoint.objects.all().delete()
        vix2, wti2, gpr2 = _build_shock_timeline(
            start, total_days, past_shocks, include_oil_spike=False, include_gpr_spike=False,
        )
        vix2[219] = 32.0
        wti2[219] = 85.0
        gpr2[219] = 240.0
        _seed_macro_series('VIXCLS', start, vix2)
        _seed_macro_series('DCOILWTICO', start, wti2)
        _seed_macro_series('GPR_INDEX', start, gpr2, source='gpr')

        res_macro = MacroAnalogService.find_similar_regimes(self.pair, as_of=as_of)
        self.assertTrue(res_macro['available'])
        self.assertEqual(res_macro['match_level'], 'relaxed_macro_only')
        self.assertEqual(res_macro['sample_size'], 6)

    def test_episode_rag_context_populated_with_rfc2822_rss_and_anti_lookahead(self):
        start = date(2025, 1, 1)
        total_days = 220
        past_shocks = [30, 55, 80, 105, 130, 155]
        vix, wti, gpr = _build_shock_timeline(start, total_days, past_shocks + [219])
        _seed_macro_series('VIXCLS', start, vix)
        _seed_macro_series('DCOILWTICO', start, wti)
        _seed_macro_series('GPR_INDEX', start, gpr, source='gpr')
        _seed_daily_candles(self.pair, start, total_days, base_price=50000.0)

        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>EnergyMacro</title>
        <item>
          <title>BTC Macro Oil Shock Brief Feb 2025</title>
          <link>https://example.test/past-btc-oil</link>
          <description>Bitcoin reacts to macro oil supply tension in February 2025.</description>
          <pubDate>Sun, 02 Feb 2025 10:00:00 +0300</pubDate>
        </item>
        <item>
          <title>FUTURE SECRET BTC MACRO OIL NEWS</title>
          <link>https://example.test/future-btc-oil</link>
          <description>Future BTC macro oil event from September 2025.</description>
          <pubDate>Fri, 12 Sep 2025 10:00:00 +0000</pubDate>
        </item>
        </channel></rss>"""
        parsed = parse_rss_or_atom(rss_xml, 'EnergyMacro')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_dir = root / 'news'
            news_dir.mkdir(parents=True, exist_ok=True)
            (news_dir / 'rss_energy.json').write_text(
                json.dumps({'source_name': 'EnergyMacro', 'items': parsed}),
                encoding='utf-8',
            )
            as_of = datetime(2025, 8, 9, 23, 59, 59, tzinfo=timezone.utc)
            with patch('apps.decision.rag._memory_root', return_value=root):
                res = MacroAnalogService.find_similar_regimes(self.pair, as_of=as_of)

        self.assertTrue(res['available'])
        all_contexts = [ctx for ep in res['episodes'] for ctx in ep['rag_context']]
        self.assertTrue(any('BTC Macro Oil Shock Brief Feb 2025' in ctx for ctx in all_contexts))
        self.assertFalse(any('FUTURE SECRET' in ctx for ctx in all_contexts))

    def test_episode_rag_context_uses_noop_embeddings(self):
        from apps.decision.macro_analogs import _fetch_episode_rag_context
        from apps.decision.vector_store import NoopEmbeddingProvider

        with patch('apps.decision.vector_store.get_embedding_provider') as mock_get_emb, \
             patch('apps.decision.rag.KnowledgeRAGService.search', return_value={'results': []}) as mock_search:
            _fetch_episode_rag_context('BTC', date(2025, 2, 2), datetime(2025, 8, 9, tzinfo=timezone.utc))

        mock_get_emb.assert_not_called()
        self.assertIsInstance(mock_search.call_args.kwargs['embedding_provider'], NoopEmbeddingProvider)
