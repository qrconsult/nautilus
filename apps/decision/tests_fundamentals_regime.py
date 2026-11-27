from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone as dj_timezone

from apps.decision.fundamentals import FundamentalRegimeService
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint


def _add_series(
    series_code: str,
    values: list[float],
    end_date: date,
    source: str = 'fred',
    publish_hour: int = 20,
) -> None:
    """Insert daily MacroSeriesPoint rows ending on end_date (inclusive)."""
    start_date = end_date - timedelta(days=len(values) - 1)
    objs = []
    for idx, val in enumerate(values):
        obs_date = start_date + timedelta(days=idx)
        pub_at = datetime(
            obs_date.year, obs_date.month, obs_date.day, publish_hour, 0, 0, tzinfo=timezone.utc
        )
        objs.append(
            MacroSeriesPoint(
                series_code=series_code,
                source=source,
                observation_date=obs_date,
                published_at=pub_at,
                value=Decimal(f'{val:.6f}'),
            )
        )
    MacroSeriesPoint.objects.bulk_create(objs)


class FundamentalRegimeServiceTests(TestCase):
    def test_empty_database_returns_safe_unknown_snapshot(self):
        as_of = datetime(2026, 3, 18, 12, 0, 0, tzinfo=timezone.utc)
        snap = FundamentalRegimeService.get_snapshot(as_of=as_of)

        self.assertEqual(snap['as_of'], as_of.isoformat())
        self.assertFalse(snap['available'])
        self.assertFalse(snap['is_fresh'])
        self.assertEqual(snap['macro_regime'], 'UNKNOWN')
        self.assertIsInstance(snap['stress_score'], int)
        self.assertEqual(snap['oil_shock']['status'], 'UNKNOWN')
        self.assertIsNone(snap['oil_shock']['wti'])
        self.assertIsNone(snap['oil_shock']['brent'])
        self.assertEqual(snap['geo_stress']['level'], 'UNKNOWN')
        self.assertEqual(snap['geo_stress']['events_7d_weighted'], 0.0)
        self.assertEqual(snap['geo_stress']['top_events'], [])
        self.assertIsNone(snap['crypto_liquidity']['stablecoin_mcap_usd'])
        self.assertIsNone(snap['crypto_liquidity']['fear_greed'])
        self.assertIn('DCOILWTICO', snap['missing_series'])
        self.assertIn('VIXCLS', snap['missing_series'])
        self.assertIn('GPR_INDEX', snap['missing_series'])
        self.assertIsInstance(snap['drivers'], list)
        self.assertIsInstance(snap['summary_line'], str)
        self.assertTrue(len(snap['summary_line']) > 0)

    def test_oil_shock_spike_up_and_drop_thresholds(self):
        end_date = date(2026, 3, 18)
        as_of = datetime(2026, 3, 19, 10, 0, 0, tzinfo=timezone.utc)

        # 60 days around 70.0, then sharp spike to 82.0 (+17.1% over 5d, high zscore)
        spike_series = [70.0 + ((i % 3) - 1) * 0.5 for i in range(60)]
        spike_series[-1] = 82.0
        _add_series('DCOILWTICO', spike_series, end_date=end_date)
        _add_series('DCOILBRENTEU', [v + 4.0 for v in spike_series], end_date=end_date)

        snap_up = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertTrue(snap_up['available'])
        self.assertTrue(snap_up['is_fresh'])
        self.assertEqual(snap_up['oil_shock']['status'], 'SPIKE_UP')
        self.assertAlmostEqual(snap_up['oil_shock']['wti'], 82.0, places=2)
        self.assertAlmostEqual(snap_up['oil_shock']['brent'], 86.0, places=2)
        self.assertGreaterEqual(snap_up['oil_shock']['chg_5d_pct'], 8.0)
        self.assertGreaterEqual(snap_up['oil_shock']['zscore_60d'], 2.0)

        # Replace with a sharp drop to 60.0 (-14.3% over 5d, low zscore)
        MacroSeriesPoint.objects.all().delete()
        drop_series = [70.0 + ((i % 3) - 1) * 0.5 for i in range(60)]
        drop_series[-1] = 60.0
        _add_series('DCOILWTICO', drop_series, end_date=end_date)

        snap_down = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap_down['oil_shock']['status'], 'DROP')
        self.assertLessEqual(snap_down['oil_shock']['chg_5d_pct'], -8.0)
        self.assertLessEqual(snap_down['oil_shock']['zscore_60d'], -2.0)

    def test_macro_regime_risk_off_and_risk_on(self):
        end_date = date(2026, 3, 18)
        as_of = datetime(2026, 3, 19, 10, 0, 0, tzinfo=timezone.utc)

        # RISK_OFF scenario: VIX=31 (+25), DXY +3% 20d (+15), US10Y +0.40 pp 20d (+10) -> 40+50=90
        _add_series('VIXCLS', [20.0] * 25 + [31.0], end_date=end_date)
        _add_series('DTWEXBGS', [100.0] * 25 + [103.5], end_date=end_date)
        _add_series('DGS10', [4.00] * 25 + [4.45], end_date=end_date)
        _add_series('STABLECOIN_MCAP_USD', [200_000_000_000.0] * 31 + [196_000_000_000.0], end_date=end_date, source='defillama')
        _add_series('CRYPTO_FNG', [22.0], end_date=end_date, source='alternative_me')

        snap_off = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertTrue(snap_off['available'])
        self.assertEqual(snap_off['macro_regime'], 'RISK_OFF')
        self.assertGreaterEqual(snap_off['stress_score'], 60)
        self.assertLessEqual(snap_off['stress_score'], 100)
        self.assertEqual(snap_off['crypto_liquidity']['fear_greed'], 22)
        self.assertAlmostEqual(snap_off['crypto_liquidity']['stablecoin_7d_pct'], -2.0, places=1)
        self.assertTrue(len(snap_off['drivers']) >= 2)

        # RISK_ON scenario: VIX=13 (-15), DXY -3% 20d (-12), US10Y -0.40 pp 20d (-8) -> 40-35=5
        MacroSeriesPoint.objects.all().delete()
        _add_series('VIXCLS', [14.0] * 25 + [13.0], end_date=end_date)
        _add_series('DTWEXBGS', [100.0] * 25 + [96.5], end_date=end_date)
        _add_series('DGS10', [4.50] * 25 + [4.05], end_date=end_date)

        snap_on = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertTrue(snap_on['available'])
        self.assertEqual(snap_on['macro_regime'], 'RISK_ON')
        self.assertLessEqual(snap_on['stress_score'], 35)
        self.assertGreaterEqual(snap_on['stress_score'], 0)

    def test_geo_stress_uses_gpr_index_and_events(self):
        end_date = date(2026, 3, 18)
        as_of = datetime(2026, 3, 19, 10, 0, 0, tzinfo=timezone.utc)

        # Case 1: High GPR z-score -> HIGH
        gpr_vals = [100.0 + ((i % 4) - 1.5) * 2.0 for i in range(90)]
        gpr_vals[-1] = 240.0
        _add_series('GPR_INDEX', gpr_vals, end_date=end_date, source='gpr')

        snap_gpr = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap_gpr['geo_stress']['level'], 'HIGH')
        self.assertAlmostEqual(snap_gpr['geo_stress']['gpr_value'], 240.0, places=1)
        self.assertGreaterEqual(snap_gpr['geo_stress']['gpr_zscore_90d'], 2.0)

        # Case 2: Normal GPR, but surge in weighted events in last 7 days -> HIGH
        MacroSeriesPoint.objects.all().delete()
        _add_series('GPR_INDEX', [100.0 + (i % 3) for i in range(90)], end_date=end_date, source='gpr')

        # Baseline: 3 low-severity events spread over days -70..-30
        for idx, days_ago in enumerate((70, 50, 30)):
            ev_dt = as_of - timedelta(days=days_ago)
            GeopoliticalEvent.objects.create(
                external_id=f'base-{idx}',
                source='gdelt',
                event_date=ev_dt.date(),
                published_at=ev_dt,
                region='global',
                topic='sanctions_trade',
                title=f'Baseline trade notice {idx}',
                severity=1,
            )

        # Surge: 4 high-severity events in last 3 days (weighted = 18)
        for idx, hours_ago in enumerate((6, 18, 36, 54)):
            ev_dt = as_of - timedelta(hours=hours_ago)
            GeopoliticalEvent.objects.create(
                external_id=f'surge-{idx}',
                source='gdelt',
                event_date=ev_dt.date(),
                published_at=ev_dt,
                region='middle_east',
                topic='oil_energy',
                title=f'Major Strait of Hormuz escalation {idx}',
                severity=5 if idx < 2 else 4,
            )

        snap_events = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap_events['geo_stress']['level'], 'HIGH')
        self.assertEqual(snap_events['geo_stress']['events_7d_weighted'], 18.0)
        self.assertGreaterEqual(len(snap_events['geo_stress']['top_events']), 4)
        self.assertEqual(snap_events['geo_stress']['top_events'][0]['severity'], 5)

    def test_snapshot_respects_as_of_without_lookahead(self):
        # Historical calm data up to 2026-03-10
        calm_end = date(2026, 3, 10)
        as_of_past = datetime(2026, 3, 10, 23, 59, 59, tzinfo=timezone.utc)

        _add_series('DCOILWTICO', [70.0 + (i % 2) * 0.2 for i in range(30)], end_date=calm_end)
        _add_series('VIXCLS', [14.0] * 30, end_date=calm_end)

        # Future shock published on 2026-03-15 (must NOT leak into as_of_past)
        future_date = date(2026, 3, 15)
        future_pub = datetime(2026, 3, 15, 20, 0, 0, tzinfo=timezone.utc)
        MacroSeriesPoint.objects.create(
            series_code='DCOILWTICO',
            source='fred',
            observation_date=future_date,
            published_at=future_pub,
            value=Decimal('115.000000'),
        )
        MacroSeriesPoint.objects.create(
            series_code='VIXCLS',
            source='fred',
            observation_date=future_date,
            published_at=future_pub,
            value=Decimal('45.000000'),
        )
        for idx in range(5):
            GeopoliticalEvent.objects.create(
                external_id=f'future-ev-{idx}',
                source='gdelt',
                event_date=future_date,
                published_at=future_pub,
                region='middle_east',
                topic='armed_conflict',
                title=f'Future shock event {idx}',
                severity=5,
            )

        snap_past = FundamentalRegimeService.get_snapshot(as_of=as_of_past)
        self.assertEqual(snap_past['oil_shock']['status'], 'NORMAL')
        self.assertLess(snap_past['oil_shock']['wti'], 72.0)
        self.assertEqual(snap_past['macro_regime'], 'RISK_ON')
        self.assertEqual(snap_past['geo_stress']['events_7d_weighted'], 0.0)
        self.assertEqual(snap_past['geo_stress']['top_events'], [])

        # Same query after the future shock DOES see the shock
        snap_future = FundamentalRegimeService.get_snapshot(
            as_of=datetime(2026, 3, 16, 12, 0, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(snap_future['oil_shock']['status'], 'SPIKE_UP')
        self.assertAlmostEqual(snap_future['oil_shock']['wti'], 115.0, places=1)
        self.assertEqual(snap_future['macro_regime'], 'RISK_OFF')
        self.assertEqual(snap_future['geo_stress']['events_7d_weighted'], 25.0)

    def test_freshness_window_handles_weekend_grace_and_stale_data(self):
        # Friday 2026-03-13 20:00 UTC data point
        friday = date(2026, 3, 13)
        _add_series('DCOILWTICO', [72.0], end_date=friday, publish_hour=20)

        # Monday 2026-03-16 14:00 UTC -> 66 hours old, weekday() == 0 -> grace 96h -> fresh
        monday_ok = datetime(2026, 3, 16, 14, 0, 0, tzinfo=timezone.utc)
        snap_mon = FundamentalRegimeService.get_snapshot(as_of=monday_ok, freshness_hours=48)
        self.assertTrue(snap_mon['is_fresh'])

        # Wednesday 2026-03-18 22:00 UTC -> 122 hours old -> stale
        wed_stale = datetime(2026, 3, 18, 22, 0, 0, tzinfo=timezone.utc)
        snap_wed = FundamentalRegimeService.get_snapshot(as_of=wed_stale, freshness_hours=72)
        self.assertFalse(snap_wed['is_fresh'])

    def test_constant_series_and_short_series_do_not_divide_by_zero(self):
        end_date = date(2026, 3, 18)
        as_of = datetime(2026, 3, 19, 10, 0, 0, tzinfo=timezone.utc)

        # Constant WTI (stdev == 0) and very short GPR (len < 5)
        _add_series('DCOILWTICO', [70.0] * 30, end_date=end_date)
        _add_series('GPR_INDEX', [100.0, 100.0, 100.0], end_date=end_date, source='gpr')

        snap = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertTrue(snap['available'])
        self.assertEqual(snap['oil_shock']['status'], 'NORMAL')
        self.assertIsNone(snap['oil_shock']['zscore_60d'])
        self.assertIsNone(snap['geo_stress']['gpr_zscore_90d'])
        self.assertEqual(snap['geo_stress']['level'], 'LOW')

    def test_geo_stress_cold_start_does_not_escalate_without_prior_baseline(self):
        end_date = date(2026, 3, 18)
        as_of = datetime(2026, 3, 19, 10, 0, 0, tzinfo=timezone.utc)

        # Normal flat GPR index ending at mean (zscore ~ 0.0, no GPR spike)
        gpr_vals = [100.0 + (i % 3) for i in range(89)] + [101.0]
        _add_series('GPR_INDEX', gpr_vals, end_date=end_date, source='gpr')

        # Cold-start DB: only 4 days of high-severity GDELT events (no >= 14d prior baseline)
        for idx, hours_ago in enumerate((6, 24, 48, 72, 90)):
            ev_dt = as_of - timedelta(hours=hours_ago)
            GeopoliticalEvent.objects.create(
                external_id=f'cold-start-{idx}',
                source='gdelt',
                event_date=ev_dt.date(),
                published_at=ev_dt,
                region='middle_east',
                topic='oil_energy',
                title=f'Cold-start GDELT alert {idx}',
                severity=5,
            )

        snap = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap['geo_stress']['events_7d_weighted'], 25.0)
        self.assertLess(snap['geo_stress']['gpr_zscore_90d'], 1.0)
        self.assertEqual(snap['geo_stress']['level'], 'LOW')

        # Without GPR_INDEX at all during cold start -> also LOW (not HIGH or UNKNOWN)
        MacroSeriesPoint.objects.all().delete()
        snap_no_gpr = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap_no_gpr['geo_stress']['level'], 'LOW')

        # Steady-state events across 25 days (same weekly cadence) must also remain LOW
        GeopoliticalEvent.objects.all().delete()
        for day_ago in range(1, 26):
            ev_dt = as_of - timedelta(days=day_ago)
            GeopoliticalEvent.objects.create(
                external_id=f'steady-{day_ago}',
                source='gdelt',
                event_date=ev_dt.date(),
                published_at=ev_dt,
                region='global',
                topic='sanctions_trade',
                title=f'Steady event {day_ago}',
                severity=3,
            )

        snap_steady = FundamentalRegimeService.get_snapshot(as_of=as_of)
        self.assertEqual(snap_steady['geo_stress']['level'], 'LOW')

    def test_live_snapshot_cache_hits_invalidates_and_bypasses_as_of(self):
        FundamentalRegimeService.clear_live_cache()
        self.addCleanup(FundamentalRegimeService.clear_live_cache)

        today = dj_timezone.now().date()
        _add_series('DCOILWTICO', [70.0] * 10, end_date=today)

        with patch.object(
            FundamentalRegimeService,
            '_load_series',
            wraps=FundamentalRegimeService._load_series,
        ) as load_spy:
            snap1 = FundamentalRegimeService.get_snapshot()
            snap2 = FundamentalRegimeService.get_snapshot()
            self.assertEqual(load_spy.call_count, 1)
            self.assertEqual(snap1, snap2)

            # Returned copy must be isolated from caller mutations
            snap1['macro_regime'] = 'MUTATED'
            snap3 = FundamentalRegimeService.get_snapshot()
            self.assertNotEqual(snap3['macro_regime'], 'MUTATED')
            self.assertEqual(load_spy.call_count, 1)

            # Adding a MacroSeriesPoint invalidates immediately
            MacroSeriesPoint.objects.create(
                series_code='VIXCLS',
                source='fred',
                observation_date=today,
                published_at=dj_timezone.now(),
                value=Decimal('21.500000'),
            )
            FundamentalRegimeService.get_snapshot()
            self.assertEqual(load_spy.call_count, 2)

            # Adding a GeopoliticalEvent invalidates immediately
            GeopoliticalEvent.objects.create(
                external_id='cache-inv-ev-1',
                source='gdelt',
                event_date=today,
                published_at=dj_timezone.now(),
                region='global',
                topic='sanctions_trade',
                title='Cache invalidation test event',
                severity=3,
            )
            FundamentalRegimeService.get_snapshot()
            self.assertEqual(load_spy.call_count, 3)

            # Explicit as_of always bypasses the live cache
            past_as_of = datetime(2026, 3, 18, 12, 0, 0, tzinfo=timezone.utc)
            FundamentalRegimeService.get_snapshot(as_of=past_as_of)
            FundamentalRegimeService.get_snapshot(as_of=past_as_of)
            self.assertEqual(load_spy.call_count, 5)

            # In-place .update(value=...) on MacroSeriesPoint invalidates live cache immediately
            MacroSeriesPoint.objects.filter(series_code='VIXCLS').update(value=Decimal('35.000000'))
            snap_after_update = FundamentalRegimeService.get_snapshot()
            self.assertEqual(load_spy.call_count, 6)
            self.assertEqual(snap_after_update['macro_regime'], 'RISK_OFF')
