from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.core.runtime_manager import RuntimeServiceManager
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint
from scripts.nautilus_mcp import TOOLS, call_tool


class McpSchemaTests(SimpleTestCase):
    def test_open_trade_schema_matches_handler(self):
        tool = next(t for t in TOOLS if t['name'] == 'nautilus_open_trade')
        self.assertEqual(
            set(tool['inputSchema']['properties']['mode']['enum']),
            {'MANUAL', 'PAPER'},
        )

    def test_live_trade_is_not_exposed_by_mcp_schema(self):
        tool = next(t for t in TOOLS if t['name'] == 'nautilus_open_trade')
        self.assertNotIn('LIVE', tool['inputSchema']['properties']['mode']['enum'])


class FundamentalMcpAndRuntimeTests(TestCase):
    def test_fundamental_mcp_tools_registered_and_callable(self):
        tool_names = {t['name'] for t in TOOLS}
        expected_tools = {
            'nautilus_get_macro_context',
            'nautilus_get_geopolitical_events',
            'nautilus_oil_shock_analysis',
            'nautilus_similar_historical_regimes',
        }
        self.assertTrue(expected_tools.issubset(tool_names))

        now = datetime.now(timezone.utc)
        today = now.date()
        MacroSeriesPoint.objects.create(
            series_code='DCOILWTICO',
            source='fred',
            observation_date=today,
            published_at=now,
            value=Decimal('82.500000'),
        )
        MacroSeriesPoint.objects.create(
            series_code='VIXCLS',
            source='fred',
            observation_date=today,
            published_at=now,
            value=Decimal('19.200000'),
        )
        GeopoliticalEvent.objects.create(
            external_id='gdelt:test-1',
            source='gdelt',
            event_date=today,
            published_at=now,
            region='middle_east',
            topic='oil_energy',
            title='Oil supply tension in Hormuz',
            severity=4,
        )

        macro_ctx = call_tool('nautilus_get_macro_context', {'lookback_days': 30})
        self.assertTrue(macro_ctx['available'])
        self.assertIn('series', macro_ctx)
        self.assertIn('DCOILWTICO', macro_ctx['series'])

        events_res = call_tool(
            'nautilus_get_geopolitical_events',
            {'region': 'middle_east', 'topic': 'oil_energy', 'min_severity': 3, 'days': 14},
        )
        self.assertEqual(events_res['count'], 1)
        self.assertEqual(events_res['events'][0]['title'], 'Oil supply tension in Hormuz')

        oil_res = call_tool('nautilus_oil_shock_analysis', {})
        self.assertIn('oil_shock', oil_res)
        self.assertIn('macro_regime', oil_res)
        self.assertIn('geo_stress', oil_res)
        self.assertIn('drivers', oil_res)

        sim_res = call_tool(
            'nautilus_similar_historical_regimes',
            {'symbol': 'BTC/USDT:USDT', 'horizon_days': 14},
        )
        self.assertFalse(sim_res['available'])
        self.assertEqual(sim_res['match_level'], 'insufficient')
        self.assertEqual(sim_res['symbol'], 'BTC/USDT:USDT')

    def test_runtime_manager_fundamentals_service(self):
        st = RuntimeServiceManager.status()
        self.assertIn('fundamentals', st)
        self.assertEqual(st['fundamentals']['interval_min'], 60)

        RuntimeServiceManager._last_fundamentals_daily_sync = None
        with patch('apps.market_data.fundamentals_ingestion.FundamentalIngestionService.sync_all',
                   return_value={'results': {'fred': {'count': 5}}, 'errors': {}, 'total_count': 5}) as mock_sync, \
             patch('apps.decision.vector_store.index_rag_documents',
                   return_value={'docs': 2, 'chunks_indexed': 3, 'chunks_skipped': 0, 'embedding_model': 'none', 'error': None}) as mock_idx:
            msg1 = RuntimeServiceManager._run_fundamentals_once()
            self.assertIn('5', msg1)
            mock_sync.assert_called_once_with(backfill_days=30, include_daily=True)
            mock_idx.assert_called_once()

            # Second run immediately after should set include_daily=False
            RuntimeServiceManager._run_fundamentals_once()
            self.assertEqual(mock_sync.call_count, 2)
            self.assertEqual(mock_sync.call_args.kwargs['include_daily'], False)

    def test_runtime_manager_offline_daily_sync_does_not_lock_out_retry(self):
        RuntimeServiceManager._last_fundamentals_daily_sync = None
        offline_res = {
            'results': {},
            'errors': {
                'fred': 'ConnectionError',
                'gpr': 'ConnectionError',
                'defillama': 'ConnectionError',
                'fng': 'ConnectionError',
            },
            'total_count': 0,
        }
        with patch('apps.market_data.fundamentals_ingestion.FundamentalIngestionService.sync_all',
                   return_value=offline_res) as mock_sync, \
             patch('apps.decision.vector_store.index_rag_documents',
                   return_value={'docs': 0, 'chunks_indexed': 0, 'chunks_skipped': 0, 'embedding_model': 'none', 'error': 'offline'}):
            msg = RuntimeServiceManager._run_fundamentals_once()
            self.assertIn('Ошибок: 5', msg)
            self.assertIsNone(RuntimeServiceManager._last_fundamentals_daily_sync)

            # Next run must retry include_daily=True instead of locking out for 20 hours
            RuntimeServiceManager._run_fundamentals_once()
            self.assertEqual(mock_sync.call_count, 2)
            self.assertEqual(mock_sync.call_args.kwargs['include_daily'], True)

    def test_mcp_similar_historical_regimes_preserves_14d_horizon(self):
        with patch('apps.decision.macro_analogs.MacroAnalogService.find_similar_regimes', return_value={'available': False}) as mock_find:
            call_tool('nautilus_similar_historical_regimes', {'symbol': 'BTC/USDT:USDT', 'horizon_days': 30})
        mock_find.assert_called_once_with('BTC/USDT:USDT', as_of=None, horizons=(3, 7, 14, 30))

    def test_date_only_as_of_includes_same_day_end_of_day_observations(self):
        target_day = date(2026, 3, 1)
        eod_utc = datetime(2026, 3, 1, 23, 59, 59, tzinfo=timezone.utc)
        MacroSeriesPoint.objects.create(
            series_code='DCOILWTICO',
            source='fred',
            observation_date=target_day,
            published_at=eod_utc,
            value=Decimal('85.250000'),
        )

        macro_ctx = call_tool('nautilus_get_macro_context', {'as_of': '2026-03-01', 'lookback_days': 7})
        self.assertTrue(macro_ctx['available'])
        self.assertIn('DCOILWTICO', macro_ctx['series'])
        self.assertEqual(macro_ctx['series']['DCOILWTICO'][-1]['date'], '2026-03-01')
        self.assertAlmostEqual(macro_ctx['oil_shock']['wti'], 85.25)

        oil_res = call_tool('nautilus_oil_shock_analysis', {'as_of': '2026-03-01'})
        self.assertTrue(oil_res['available'])
        self.assertAlmostEqual(oil_res['oil_shock']['wti'], 85.25)

    def test_mcp_get_market_strategies_tool(self):
        import tempfile
        from pathlib import Path
        from django.contrib.auth.models import User

        self.assertIn('nautilus_get_market_strategies', {t['name'] for t in TOOLS})
        user = User.objects.create_user('mcp_strat_user', password='pw')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root):
                res = call_tool('nautilus_get_market_strategies', {'timeframe': '4h'}, username=user.username)
        self.assertGreater(res['pairs_count'], 0)
        joined = '\n'.join(res['tech_lines'])
        self.assertIn('Режим стратегии:', joined)
        self.assertIn('Готовые входы по стратегии:', joined)
