import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import UserTradingProfile
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.core.runtime_manager import RuntimeServiceManager
from apps.strategies.models import LabJob
from scripts.nautilus_mcp import handle_rpc


class MVPIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='mvp_trader', password='pw')
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.client.force_login(self.user)

    def test_multi_exchange_list_and_keyless_switch(self):
        resp = self.client.get('/api/terminal/exchanges/?q=bin')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('binance', resp.json()['exchanges'])

        sw = self.client.post(
            '/api/terminal/exchange-switch/',
            data=json.dumps({'exchange_id': 'okx'}),
            content_type='application/json',
        )
        self.assertEqual(sw.status_code, 200)
        payload = sw.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['account']['exchange_id'], 'okx')
        self.assertFalse(payload['account']['has_api_keys'])
        self.assertTrue(ExchangeAccount.objects.filter(user=self.user, exchange_id='okx').exists())

        bad = self.client.post(
            '/api/terminal/exchange-switch/',
            data=json.dumps({'exchange_id': 'nonexistent_ex_999'}),
            content_type='application/json',
        )
        self.assertEqual(bad.status_code, 400)

    def test_arbitrage_page_and_api_scan(self):
        page = self.client.get('/arbitrage/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Межбиржевой арбитраж')

        mock_snaps = {
            'bybit': {'exchange': 'bybit', 'error': None, 'quotes': {'BTC/USDT:USDT': {'bid': 90000.0, 'ask': 90010.0, 'last': 90005.0, 'funding_rate': 0.0001}}},
            'binance': {'exchange': 'binance', 'error': None, 'quotes': {'BTC/USDT:USDT': {'bid': 90250.0, 'ask': 90260.0, 'last': 90255.0, 'funding_rate': 0.0005}}},
        }
        with patch('apps.strategies.arbitrage._fetch_exchange_snapshot', side_effect=lambda ex, syms: mock_snaps[ex]):
            resp = self.client.post(
                '/api/arbitrage/scan/',
                data=json.dumps({'exchanges': ['bybit', 'binance'], 'symbols': ['BTC/USDT:USDT'], 'notional_usd': 1000}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['price_opportunities']), 1)

        # Cached scan is immediately available on /arbitrage/
        page_cached = self.client.get('/arbitrage/')
        self.assertEqual(page_cached.status_code, 200)
        self.assertContains(page_cached, 'BTC/USDT:USDT')
        self.assertContains(page_cached, 'renderScanData(cachedScan, true)')

    def test_knowledge_page_and_rag_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('apps.decision.rag._memory_root', return_value=Path(tmp)):
                page = self.client.get('/knowledge/')
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, 'База знаний')

                add = self.client.post(
                    '/api/knowledge/note/',
                    data=json.dumps({'action': 'add', 'title': 'FOMC', 'body': 'Ставка без изменений', 'category': 'macro'}),
                    content_type='application/json',
                )
                self.assertEqual(add.status_code, 200)
                search = self.client.get('/api/knowledge/search/?q=FOMC')
                self.assertEqual(search.status_code, 200)
                self.assertEqual(len(search.json()['results']), 1)

                fund = self.client.get('/api/knowledge/fundamentals/?symbol=BTC/USDT:USDT')
                self.assertEqual(fund.status_code, 200)
                payload = fund.json()
                self.assertTrue(payload['ok'])
                self.assertIn('fundamentals', payload)
                self.assertIn('analogs', payload)
                self.assertIn('arbiter_explain', payload)
                self.assertIn('series_trace', payload)
                self.assertIn('geo_events', payload)
                self.assertIn('human', payload)
                self.assertContains(page, 'Влияние на SignalArbiter')
                self.assertContains(page, 'Исторические аналоги')

                self.user.is_staff = True
                self.user.save(update_fields=['is_staff'])
                with patch(
                    'apps.market_data.fundamentals_ingestion.FundamentalIngestionService.sync_all',
                    return_value={'total_count': 42, 'errors': {}},
                ), patch(
                    'apps.decision.vector_store.index_rag_documents',
                    return_value={'chunks_indexed': 7},
                ):
                    sync_resp = self.client.post(
                        '/api/knowledge/fundamentals/',
                        data=json.dumps({'action': 'sync', 'symbol': 'BTC/USDT:USDT'}),
                        content_type='application/json',
                    )
                self.assertEqual(sync_resp.status_code, 200)
                self.assertEqual(sync_resp.json()['sync']['total_count'], 42)
                self.assertEqual(sync_resp.json()['rag_index']['chunks_indexed'], 7)

    def test_agents_page_and_mcp_stdio_rpc(self):
        page = self.client.get('/agents/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'nautilus_mcp.py')

        init_resp = handle_rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}, username=self.user.username)
        self.assertEqual(init_resp['result']['serverInfo']['name'], 'nautilus-mcp')

        tools_resp = handle_rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, username=self.user.username)
        tool_names = [t['name'] for t in tools_resp['result']['tools']]
        self.assertIn('nautilus_get_watchlist', tool_names)
        self.assertIn('nautilus_scan_arbitrage', tool_names)
        self.assertIn('nautilus_open_trade', tool_names)

        watch_resp = handle_rpc(
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'nautilus_get_watchlist', 'arguments': {}}},
            username=self.user.username,
        )
        parsed = json.loads(watch_resp['result']['content'][0]['text'])
        self.assertIn('BTC/USDT:USDT', parsed['pairs'])

    def test_system_services_api_start_stop_and_history(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        st = self.client.get('/api/system/services/')
        self.assertEqual(st.status_code, 200)
        self.assertIn('scheduler', st.json()['services'])
        self.assertIn('arbitrage_rss', st.json()['services'])
        self.assertIn('sync_history', st.json()['services'])

        with patch('apps.core.runtime_manager.RuntimeServiceManager._run_scheduler_once', return_value='ok'):
            r1 = self.client.post(
                '/api/system/services/',
                data=json.dumps({'service': 'scheduler', 'action': 'start', 'interval_min': 5}),
                content_type='application/json',
            )
            self.assertEqual(r1.status_code, 200)
            r2 = self.client.post(
                '/api/system/services/',
                data=json.dumps({'service': 'scheduler', 'action': 'stop'}),
                content_type='application/json',
            )
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json()['services']['scheduler']['running'])

        with patch('apps.core.runtime_manager.call_command') as mock_cmd:
            r3 = self.client.post(
                '/api/system/services/',
                data=json.dumps({'service': 'sync_history', 'days': 30, 'timeframe': '4h'}),
                content_type='application/json',
            )
            self.assertEqual(r3.status_code, 200)
            self.assertTrue(r3.json()['ok'])

    def test_system_services_api_fundamentals_start_stop(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.addCleanup(RuntimeServiceManager.stop_loop, 'fundamentals')

        st = self.client.get('/api/system/services/')
        self.assertEqual(st.status_code, 200)
        self.assertIn('fundamentals', st.json()['services'])

        with patch('apps.core.runtime_manager.RuntimeServiceManager._run_fundamentals_once', return_value='ok'):
            r1 = self.client.post(
                '/api/system/services/',
                data=json.dumps({'service': 'fundamentals', 'action': 'start', 'interval_min': 30}),
                content_type='application/json',
            )
            self.assertEqual(r1.status_code, 200)
            self.assertTrue(r1.json()['services']['fundamentals']['running'])
            self.assertEqual(r1.json()['services']['fundamentals']['interval_min'], 30)

            r2 = self.client.post(
                '/api/system/services/',
                data=json.dumps({'service': 'fundamentals', 'action': 'stop'}),
                content_type='application/json',
            )
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json()['services']['fundamentals']['running'])

    def test_sync_history_accepts_symbol_list(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
        )
        pair = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )
        with patch('apps.execution.mvp_views.RuntimeServiceManager.start_history_sync') as mock_start:
            mock_start.return_value = {'running': False, 'last_status': 'Ожидает'}
            resp = self.client.post(
                '/api/system/services/',
                data=json.dumps({
                    'service': 'sync_history', 'days': 30,
                    'symbols': [pair.symbol],
                }),
                content_type='application/json',
            )
        mock_start.assert_called_once_with(days=30, timeframe='4h', symbols=[pair.symbol])
        self.assertEqual(resp.status_code, 200)
        self.assertIn('running', resp.json()['services']['sync_history'])

    def test_studio_run_preview_uses_arbiter_with_account(self):
        cfg = {
            'id': 'preview_test',
            'name': 'Превью',
            'timeframe': '4h',
            'min_votes': 1,
            'rules': {'ema_trend': {'enabled': True, 'period': 50}},
        }
        live = {'action': 'HOLD', 'symbol': 'BTC/USDT:USDT', 'arbiter': {'label': 'Проверка'}}
        with patch(
            'apps.execution.mvp_views.StrategyStudioService.evaluate_with_arbiter',
            return_value=live,
        ) as mock_eval, patch(
            'apps.execution.mvp_views.StrategyStudioService.backtest',
            return_value={'ok': True},
        ):
            resp = self.client.post(
                '/api/studio/run/',
                data=json.dumps({'strategy': cfg, 'symbol': 'BTC/USDT:USDT'}),
                content_type='application/json',
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['live']['arbiter']['label'], 'Проверка')
        args = mock_eval.call_args.args
        self.assertEqual(args[0], cfg)
        self.assertEqual(args[1].symbol, 'BTC/USDT:USDT')
        self.assertEqual(args[2].user, self.user)
        self.assertIsNotNone(mock_eval.call_args.kwargs['settings'])

    def test_studio_walk_forward_button_enqueues_job(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.force_login(self.user)
        resp = self.client.post('/api/studio/strategies/', data=json.dumps({
            'action': 'walk_forward', 'symbol': 'BTC/USDT:USDT', 'id': 'preset_triple_st',
        }), content_type='application/json')
        assert resp.json()['job_id']
        assert LabJob.objects.filter(kind='research_wf').exists()


class GlobalAdminEndpointPermissionTests(TestCase):
    """Global controls must not be reachable by an ordinary authenticated user."""

    def setUp(self):
        self.user = User.objects.create_user(username='gate_user', password='pw')
        self.client.force_login(self.user)

    def _post_json(self, url, payload):
        return self.client.post(
            url, data=json.dumps(payload), content_type='application/json',
        )

    def test_staff_controls_hidden_from_regular_user(self):
        UserTradingProfile.objects.update_or_create(
            user=self.user, defaults={'has_completed_onboarding': True},
        )
        html = self.client.get('/overview/').content.decode('utf-8', 'replace')
        self.assertNotIn('id="btnSvcScheduler"', html)
        self.assertNotIn('id="btnSvcArb"', html)
        self.assertNotIn('id="btnSvcHistory"', html)

    def test_non_staff_cannot_control_background_services(self):
        response = self._post_json(
            '/api/system/services/', {'service': 'scheduler', 'action': 'start'},
        )
        self.assertEqual(response.status_code, 403)

    def test_non_staff_cannot_change_global_knowledge_sources(self):
        response = self._post_json(
            '/api/knowledge/sources/',
            {'action': 'add', 'kind': 'rss', 'name': 'test', 'url': 'https://example.com/rss'},
        )
        self.assertEqual(response.status_code, 403)
        fund_post = self._post_json('/api/knowledge/fundamentals/', {'action': 'sync'})
        self.assertEqual(fund_post.status_code, 403)

    def test_non_staff_cannot_change_global_advisor_config(self):
        response = self._post_json('/api/advisor/config/', {'provider': 'google'})
        self.assertEqual(response.status_code, 403)

    def test_non_staff_can_still_read_status_and_config(self):
        for url in (
            '/api/system/services/',
            '/api/knowledge/sources/',
            '/api/knowledge/fundamentals/',
            '/api/advisor/config/',
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_staff_can_control_background_services(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        with patch('apps.core.runtime_manager.RuntimeServiceManager._run_scheduler_once', return_value='ok'):
            started = self._post_json(
                '/api/system/services/', {'service': 'scheduler', 'action': 'start'},
            )
            self.assertEqual(started.status_code, 200)
            stopped = self._post_json(
                '/api/system/services/', {'service': 'scheduler', 'action': 'stop'},
            )
        self.assertEqual(stopped.status_code, 200)
