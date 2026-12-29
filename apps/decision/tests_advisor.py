import json
import subprocess
import tempfile
import threading
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.test.utils import tag
from django.utils import timezone

from apps.decision import advisor as advisor_module
from apps.decision.advisor import (
    NautilusAdvisorService,
    _call_opencode_cli,
    cancel_advisor_request,
    get_advisor_status,
    start_advisor_request,
)
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle


class AdvisorStructuredAnswerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('structured_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT',
        )

    def test_answer_has_structured_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                entry = NautilusAdvisorService.ask(
                    'разбор', account=self.account, save_history=False,
                )
        for key in ('verdict', 'risk_level', 'confidence', 'sources', 'gates'):
            self.assertIn(key, entry)
        self.assertIn(entry['confidence'], ('low', 'medium', 'high'))


class AdvisorConnectionTests(TestCase):
    def test_connection_check_does_not_call_llm(self):
        with patch('apps.decision.advisor._call_openai_compat') as call:
            result = NautilusAdvisorService.check_connection('openai_compat')
        call.assert_not_called()
        self.assertIn('ok', result)
        self.assertFalse(result['ok'])

    def test_connection_check_cli_without_binary(self):
        with patch('apps.decision.advisor.shutil.which', return_value=None):
            result = NautilusAdvisorService.check_connection('hermes_cli')
        self.assertFalse(result['ok'])
        self.assertIn('hermes', result['detail'].lower())

    def test_list_models_opencode_reads_cli_output(self):
        from apps.decision.advisor import _MODELS_CACHE

        with patch.dict(_MODELS_CACHE, {}, clear=True), \
             patch('apps.decision.advisor.shutil.which', return_value='opencode'), \
             patch('apps.decision.advisor._run_cli_models', return_value=['opencode/hy4-flash-free', 'opencode/beam-free']) as run:
            result = NautilusAdvisorService.list_models('opencode_cli')

        run.assert_called_once_with(['opencode', 'models'])
        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['opencode/hy4-flash-free', 'opencode/beam-free'])
        self.assertFalse(result['cached'])

    def test_list_models_are_cached_until_refresh(self):
        from apps.decision.advisor import _MODELS_CACHE

        with patch.dict(_MODELS_CACHE, {}, clear=True), \
             patch('apps.decision.advisor.shutil.which', return_value='opencode'), \
             patch('apps.decision.advisor._run_cli_models', return_value=['opencode/beam-free']) as run:
            first = NautilusAdvisorService.list_models('opencode_cli')
            second = NautilusAdvisorService.list_models('opencode_cli')
            third = NautilusAdvisorService.list_models('opencode_cli', refresh=True)

        self.assertFalse(first['cached'])
        self.assertTrue(second['cached'])
        self.assertFalse(third['cached'])
        self.assertEqual(run.call_count, 2)

    def test_list_models_unknown_backend(self):
        result = NautilusAdvisorService.list_models('nope')
        self.assertFalse(result['ok'])
        self.assertEqual(result['models'], [])

    def test_list_models_endpoint_returns_provider_models(self):
        user = User.objects.create_user(username='adv_models', password='pw')
        self.client.force_login(user)
        from apps.decision.advisor import _MODELS_CACHE

        with patch.dict(_MODELS_CACHE, {}, clear=True), \
             patch('apps.decision.advisor.shutil.which', return_value='opencode'), \
             patch('apps.decision.advisor._run_cli_models', return_value=['opencode/beam-free']):
            resp = self.client.get('/api/advisor/config/?action=models&backend=opencode_cli')

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['models'], ['opencode/beam-free'])


class AdvisorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='adv_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            symbol='SOL/USDT:USDT', exchange=self.account, base_asset='SOL', quote_asset='USDT', is_active=True,
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        start = now - timedelta(hours=4 * 70)
        objs = []
        price = 140.0
        for i in range(65):
            ts = start + timedelta(hours=4 * i)
            objs.append(Candle(
                pair=self.pair, timeframe='4h', timestamp=ts,
                open=Decimal(f"{price:.2f}"), high=Decimal(f"{price + 2:.2f}"),
                low=Decimal(f"{price - 1.5:.2f}"), close=Decimal(f"{price + 1:.2f}"),
                volume=Decimal('500.00'),
            ))
            price += 0.8
        Candle.objects.bulk_create(objs)

    def test_advisor_quant_local_mode_without_api_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                saved = NautilusAdvisorService.save_config({
                    'backend': 'quant_local',
                    'model': 'opencode/hy4-flash-free',
                    'attach_market_context': True,
                })
                self.assertEqual(saved['backend'], 'quant_local')

                res = NautilusAdvisorService.ask(
                    'Разбери SOL на 4h, стоит ли входить?',
                    account=self.account,
                    timeframe='4h',
                )
                self.assertEqual(res['symbol'], 'SOL/USDT:USDT')
                self.assertEqual(res['mode'], 'quant_local')
                self.assertIn('SOL/USDT:USDT', res['answer'])
                self.assertEqual(len(NautilusAdvisorService.get_history()), 1)

                # Test Hermes CLI dispatch path (mocked)
                NautilusAdvisorService.save_config({'backend': 'hermes_cli', 'model': 'test-model'})
                with patch('apps.decision.advisor._call_hermes_cli', return_value='Hermes анализ SOL готов'):
                    res2 = NautilusAdvisorService.ask('Дай итог по SOL', account=self.account)
                self.assertEqual(res2['mode'], 'hermes_cli')
                self.assertEqual(res2['answer'], 'Hermes анализ SOL готов')

    def test_advisor_all_symbol_mode_and_multi_chat_threads(self):
        from apps.market_data.models import DerivativesMetric

        TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(), funding_rate=Decimal('0.0001'),
            open_interest=Decimal('1000'), open_interest_usd=Decimal('100000'), mark_price=Decimal('190.0'),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                c1 = NautilusAdvisorService.create_chat(user=self.user)
                c2 = NautilusAdvisorService.create_chat(title='SOL анализ', user=self.user)

                # Explicit ALL without ticker in question -> market overview ('ВСЕ')
                r_all = NautilusAdvisorService.ask(
                    'Что происходит на рынке в целом?',
                    account=self.account,
                    symbol='ALL',
                    chat_id=c1['id'],
                    user=self.user,
                )
                self.assertEqual(r_all['symbol'], 'ВСЕ')
                self.assertEqual(r_all['chat_id'], c1['id'])
                self.assertIn('ВСЕ', r_all['answer'])

                # Explicit ALL with ticker in question -> resolves SOL
                r_sol = NautilusAdvisorService.ask(
                    'Что по SOL сейчас?',
                    account=self.account,
                    symbol='ALL',
                    chat_id=c2['id'],
                    user=self.user,
                )
                self.assertEqual(r_sol['symbol'], 'SOL/USDT:USDT')
                self.assertEqual(len(NautilusAdvisorService.get_history(chat_id=c1['id'], user=self.user)), 1)
                self.assertEqual(len(NautilusAdvisorService.get_history(chat_id=c2['id'], user=self.user)), 1)

                renamed = NautilusAdvisorService.rename_chat(c1['id'], 'Обзор рынка', user=self.user)
                self.assertEqual(renamed['title'], 'Обзор рынка')

                fallback_chat = NautilusAdvisorService.delete_chat(c2['id'], user=self.user)
                self.assertEqual(fallback_chat['id'], c1['id'])

    def test_advisor_timeframe_follows_working_set(self):
        from apps.strategies.models import SignalPlanLink

        SignalPlanLink.objects.create(
            pair=self.pair, strategy='volatility_squeeze', timeframe='12h',
        )
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                page = self.client.get(f'/advisor/?account_id={self.account.id}')

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['advisor_default_tf'], '12h')
        self.assertEqual(page.context['advisor_plan_tf'], {self.pair.symbol: '12h'})
        self.assertContains(page, 'id="advisorPlanTfData"')
        self.assertContains(page, '<option value="12h" selected>12h</option>')

    def test_advisor_timeframe_defaults_to_daily_without_plan(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                page = self.client.get(f'/advisor/?account_id={self.account.id}')

        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['advisor_default_tf'], '1d')
        self.assertEqual(page.context['advisor_plan_tf'], {})
        self.assertContains(page, '<option value="1d" selected>1d</option>')

    def test_advisor_view_and_chat_api_endpoints(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                page = self.client.get(f'/advisor/?account_id={self.account.id}')
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, '<option value="ALL" selected>ВСЕ (весь рынок)</option>')
                self.assertContains(page, 'advThreadsList')
                self.assertContains(page, 'adv-md-table')

                r_new = self.client.post(
                    '/api/advisor/ask/',
                    data='{"action": "new_chat", "title": "Тест чат"}',
                    content_type='application/json',
                )
                self.assertEqual(r_new.status_code, 200)
                cid = r_new.json()['chat']['id']

                r_ask = self.client.post(
                    '/api/advisor/ask/',
                    data=(
                        f'{{"account_id": {self.account.id}, "chat_id": "{cid}", '
                        f'"symbol": "ALL", "timeframe": "4h", "question": "Краткий срез рынка"}}'
                    ),
                    content_type='application/json',
                )
                self.assertEqual(r_ask.status_code, 200)
                payload = r_ask.json()
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['entry']['symbol'], 'ВСЕ')
                self.assertGreaterEqual(len(payload['chats']), 2)

    def test_market_context_includes_fundamental_regime_summary(self):
        fake_snap = {
            'available': True,
            'is_fresh': True,
            'macro_regime': 'RISK_OFF',
            'stress_score': 68,
            'oil_shock': {'status': 'SPIKE_UP', 'wti': 94.0},
            'geo_stress': {'level': 'ELEVATED'},
            'summary_line': 'Режим: RISK_OFF (стресс 68/100) | Нефть: SPIKE_UP (WTI $94.0) | Геополитика: ELEVATED | Данные: свежие',
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.fundamentals.FundamentalRegimeService.get_snapshot', return_value=fake_snap):
                ctx = NautilusAdvisorService._build_market_context(
                    'Что по SOL?', self.account, symbol='SOL/USDT:USDT', tf='4h',
                )
        self.assertEqual(ctx['fundamentals'], fake_snap)
        self.assertIn(f"Фундаментальный режим: {fake_snap['summary_line']}", ctx['facts_text'])

    def test_market_context_all_prioritizes_majors_and_includes_coin_bias_and_source_diversity(self):
        from datetime import timedelta
        from apps.market_data.models import Candle, DerivativesMetric

        aave_pair = TradingPair.objects.create(
            symbol='AAVE/USDT:USDT', exchange=self.account, base_asset='AAVE', quote_asset='USDT', is_active=True,
        )
        btc_pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        btc_spot_dup = TradingPair.objects.create(
            symbol='BTC/USDT', exchange=self.account, base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        vet_pair = TradingPair.objects.create(
            symbol='VET/USDT:USDT', exchange=self.account, base_asset='VET', quote_asset='USDT', is_active=True,
        )
        ton_empty = TradingPair.objects.create(
            symbol='TON/USDT:USDT', exchange=self.account, base_asset='TON', quote_asset='USDT', is_active=True,
        )
        now = timezone.now()
        for pair_obj, px in (
            (aave_pair, '180.0'), (btc_pair, '90000.0'), (btc_spot_dup, '89950.0'),
            (self.pair, '190.0'), (vet_pair, '0.00485'),
        ):
            DerivativesMetric.objects.create(
                pair=pair_obj, timestamp=now, funding_rate=Decimal('0.0001'),
                open_interest=Decimal('1000'), open_interest_usd=Decimal('100000'), mark_price=Decimal(px),
            )
            p_f = float(px)
            for idx in range(8, 0, -1):
                ts = now - timedelta(hours=4 * idx)
                Candle.objects.create(
                    pair=pair_obj, timeframe='4h', timestamp=ts,
                    open=Decimal(str(p_f * 0.99)), high=Decimal(str(p_f * 1.02)),
                    low=Decimal(str(p_f * 0.98)), close=Decimal(str(p_f)),
                    volume=Decimal('100'),
                )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'recent_frontman').mkdir(parents=True)
            (root / 'recent_frontman' / '20261126_btc00001_BTC Short Setup.txt').write_text(
                'По BTC сохраняется медвежий тренд, давление продавцов и коррекция вниз.',
                encoding='utf-8',
            )
            (root / 'recent_pifagortrade').mkdir(parents=True)
            (root / 'recent_pifagortrade' / '20261125_pif00001_Полное обучение скринер.txt').write_text(
                '[музыка] Обучение скринеру на рынке прямо сейчас.',
                encoding='utf-8',
            )
            (root / 'news').mkdir(parents=True)
            (root / 'news' / 'rss_coindesk.json').write_text(
                '{"source_name":"CoinDesk","items":[{"title":"Bitcoin bearish pressure","summary":"BTC drop risk continues","url":"https://coindesk.com/b1","published":"Thu, 26 Nov 2026 09:00:00 GMT","source":"CoinDesk"}]}',
                encoding='utf-8',
            )
            with patch('apps.decision.rag._memory_root', return_value=root):
                ctx = NautilusAdvisorService._build_market_context(
                    'Что по рынку сейчас?', self.account, symbol='ALL', tf='4h',
                )
        facts = ctx['facts_text']
        btc_idx = facts.index('BTC last=$90,000.00')
        aave_idx = facts.index('AAVE last=$180')
        self.assertLess(btc_idx, aave_idx)
        self.assertIn('VET last=$0.00485', facts)
        self.assertIn('H24=', facts)
        self.assertIn('Дедупликация дублей', facts)
        self.assertIn('BTC/USDT', facts)
        self.assertIn('Исключены без закрытых свечей 4h: TON/USDT:USDT', facts)
        self.assertIn('Режим стратегии:', facts)
        self.assertIn('Параметры Studio', facts)
        self.assertIn('Готовые входы по стратегии:', facts)
        self.assertIn('SOL last=$190', facts)
        self.assertIn('Источники RAG (разбивка', facts)
        self.assertIn('Упоминания и сентимент по монетам (RAG):', facts)
        self.assertRegex(facts, r'BTC \(\d+ — [А-Яа-яA-Za-zёЁ ]+\)')
        self.assertGreaterEqual(len({h['source'] for h in ctx['rag_hits']}), 2)

    def test_advisor_reasoning_effort_think_extraction_delete_message_and_ui(self):
        self.client.force_login(self.user)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli', 'model': 'm1'})
                with patch(
                    'apps.decision.advisor._call_hermes_cli',
                    return_value='<think>Проверка EMA200 и RSI(14)</think>\nИтоговый вывод по SOL.',
                ):
                    r_ask = self.client.post(
                        '/api/advisor/ask/',
                        data=(
                            f'{{"account_id": {self.account.id}, "symbol": "SOL/USDT:USDT", '
                            f'"timeframe": "4h", "effort": "high", "show_reasoning": true, "question": "Оцени SOL"}}'
                        ),
                        content_type='application/json',
                    )
                self.assertEqual(r_ask.status_code, 200)
                entry = r_ask.json()['entry']
                self.assertEqual(entry['effort'], 'high')
                self.assertEqual(entry['reasoning'], 'Проверка EMA200 и RSI(14)')
                self.assertEqual(entry['answer'], 'Итоговый вывод по SOL.')
                self.assertTrue(entry['id'])

                page = self.client.get(f'/advisor/?account_id={self.account.id}')
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, 'advQueuePanel')
                self.assertContains(page, 'advEffortGroup')
                self.assertContains(page, 'advShowReasoning')
                self.assertContains(page, 'Проверка EMA200 и RSI(14)')

                # Hidden reasoning mode strips reasoning field from new entry
                with patch(
                    'apps.decision.advisor._call_hermes_cli',
                    return_value='<think>Скрытая мысль</think>\nКороткий ответ.',
                ):
                    r_low = self.client.post(
                        '/api/advisor/ask/',
                        data=(
                            f'{{"account_id": {self.account.id}, "symbol": "ALL", '
                            f'"effort": "low", "show_reasoning": false, "question": "Кратко"}}'
                        ),
                        content_type='application/json',
                    )
                self.assertEqual(r_low.status_code, 200)
                self.assertEqual(r_low.json()['entry']['effort'], 'low')
                self.assertEqual(r_low.json()['entry']['reasoning'], '')
                self.assertEqual(r_low.json()['entry']['answer'], 'Короткий ответ.')

                # Delete individual message from thread
                del_resp = self.client.post(
                    '/api/advisor/ask/',
                    data=f'{{"action": "delete_message", "msg_id": "{entry["id"]}"}}',
                    content_type='application/json',
                )
                self.assertEqual(del_resp.status_code, 200)
                kept_ids = [m['id'] for m in del_resp.json()['chat']['messages']]
                self.assertNotIn(entry['id'], kept_ids)
                self.assertEqual(len(kept_ids), 1)


class AdvisorExpandedContractTests(TestCase):
    """Расширенный контракт советника: вложения, стадии, отмена и чаты."""

    def setUp(self):
        self.user = User.objects.create_user('expanded_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='SOL/USDT:USDT', base_asset='SOL',
            quote_asset='USDT', is_active=True,
        )
        self.client.force_login(self.user)

    def _post(self, payload, url='/api/advisor/ask/'):
        return self.client.post(url, data=json.dumps(payload), content_type='application/json')

    def test_ask_entry_fields_and_confidence_explanation(self):
        hit = {
            'id': 'rag-1', 'title': 'Обзор рынка', 'source': 'CoinDesk',
            'date': '2026-11-27', 'snippet': 'Короткая выдержка', 'url': 'https://example.com/1',
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'), \
                 patch('apps.decision.advisor.KnowledgeRAGService.search', return_value={'results': [hit]}):
                entry = NautilusAdvisorService.ask(
                    'Кратко по рынку', account=self.account, save_history=False,
                )
                self.assertTrue(entry['sources'])
                self.assertEqual(entry['sources'][0]['date'], '2026-11-27')
                for src in entry['sources']:
                    self.assertIn('date', src)
                self.assertIn('RAG', entry['confidence_reason'])
                self.assertIn('Качество данных', entry['confidence_reason'])
                self.assertIn('Арбитр', entry['confidence_reason'])
                self.assertFalse(entry['fallback'])
                self.assertEqual(entry['usage']['provider'], 'quant_local')
                self.assertEqual(entry['usage']['requested_provider'], 'quant_local')
                self.assertIsNone(entry['usage']['tokens_in'])
                self.assertIsNone(entry['usage']['tokens_out'])
                self.assertIsNone(entry['usage']['cost_usd'])
                # Время ожидания провайдера — чтобы деградацию модели было видно.
                self.assertIsInstance(entry['usage']['latency_sec'], float)
                self.assertGreaterEqual(entry['usage']['latency_sec'], 0.0)
                self.assertEqual(entry['attachments_summary'], '')

    @tag('network')
    def test_provider_failure_sets_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli'})
                with patch('apps.decision.advisor._call_hermes_cli', side_effect=RuntimeError('сбой провайдера')):
                    entry = NautilusAdvisorService.ask('Разбор', account=self.account, save_history=False)
        self.assertTrue(entry['fallback'])
        self.assertEqual(entry['mode'], 'quant_local')
        # Провайдер в usage — фактический автор ответа, запрошенный сохраняется отдельно.
        self.assertEqual(entry['usage']['provider'], 'quant_local')
        self.assertEqual(entry['usage']['requested_provider'], 'hermes_cli')
        self.assertIsNone(entry['usage']['tokens_in'])
        self.assertEqual(entry['fallback_reason'], 'сбой провайдера')

    @tag('network')
    def test_provider_timeout_is_reported_without_technical_dump(self):
        """Сырой TimeoutExpired содержит командную строку CLI — пользователю его не показываем."""
        long_cmd = ['C:\\Users\\user\\AppData\\Roaming\\npm\\opencode.CMD', 'run', '--auto', '-f', 'C:\\Temp\\x.md']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'opencode_cli'})
                with patch(
                    'apps.decision.advisor._call_opencode_cli',
                    side_effect=subprocess.TimeoutExpired(long_cmd, 90),
                ):
                    entry = NautilusAdvisorService.ask('Разбор', account=self.account, save_history=False)
        self.assertTrue(entry['fallback'])
        self.assertEqual(entry['fallback_reason'], 'провайдер не ответил за 90 с')
        self.assertNotIn('opencode.CMD', entry['answer'])
        self.assertNotIn('AppData', entry['answer'])
        self.assertIn('Резервный режим', entry['answer'])
        self.assertIn('провайдер не ответил за 90 с', entry['answer'])

    def test_describe_provider_error_shortens_long_messages(self):
        from apps.decision.advisor import _describe_provider_error

        self.assertEqual(
            _describe_provider_error(subprocess.TimeoutExpired(['x'], 90)),
            'провайдер не ответил за 90 с',
        )
        self.assertEqual(_describe_provider_error(RuntimeError('')), 'провайдер вернул пустой ответ')
        long_text = 'OpenCode CLI: ' + ('очень длинный хвост ' * 40)
        shortened = _describe_provider_error(RuntimeError(long_text))
        self.assertLessEqual(len(shortened), 160)
        self.assertTrue(shortened.startswith('OpenCode CLI:'))

    @tag('network')
    def test_opencode_cli_retries_once_after_timeout(self):
        """Зависший первый вызов не должен сразу отдавать fallback: есть вторая попытка."""
        with patch('apps.decision.advisor._call_opencode_cli_once', side_effect=[
            subprocess.TimeoutExpired(['opencode'], 75), 'Ответ со второй попытки',
        ]) as once:
            out = _call_opencode_cli('вопрос')
        self.assertEqual(out, 'Ответ со второй попытки')
        self.assertEqual(once.call_count, 2)

    @tag('network')
    def test_opencode_cli_retries_empty_answer(self):
        from apps.decision.advisor import ProviderEmptyAnswerError

        with patch('apps.decision.advisor._call_opencode_cli_once', side_effect=[
            ProviderEmptyAnswerError('пусто'), 'Ответ',
        ]) as once:
            self.assertEqual(_call_opencode_cli('вопрос'), 'Ответ')
        self.assertEqual(once.call_count, 2)

    def test_opencode_cli_does_not_retry_on_cancel(self):
        from apps.decision.advisor import AdvisorCancelledError

        with patch(
            'apps.decision.advisor._call_opencode_cli_once',
            side_effect=AdvisorCancelledError('отмена'),
        ) as once:
            with self.assertRaises(AdvisorCancelledError):
                _call_opencode_cli('вопрос')
        self.assertEqual(once.call_count, 1)

    def test_opencode_cli_does_not_retry_on_fatal_error(self):
        from apps.decision.advisor import ProviderFatalError

        with patch(
            'apps.decision.advisor._call_opencode_cli_once',
            side_effect=ProviderFatalError('OpenCode CLI: model not found'),
        ) as once:
            with self.assertRaises(ProviderFatalError):
                _call_opencode_cli('вопрос')
        self.assertEqual(once.call_count, 1)

    @tag('network')
    def test_opencode_cli_stops_after_two_attempts_and_reports_attempts(self):
        from apps.decision.advisor import _describe_provider_error

        with patch(
            'apps.decision.advisor._call_opencode_cli_once',
            side_effect=subprocess.TimeoutExpired(['opencode'], 75),
        ) as once:
            with self.assertRaises(subprocess.TimeoutExpired) as ctx:
                _call_opencode_cli('вопрос')
        self.assertEqual(once.call_count, 2)
        self.assertEqual(ctx.exception.attempts, 2)
        self.assertIn('2 попытки', _describe_provider_error(ctx.exception))

    def test_opencode_cli_classifies_errors_for_retry(self):
        from apps.decision.advisor import (
            ProviderEmptyAnswerError,
            ProviderFatalError,
            ProviderTransientError,
        )

        def proc(returncode, stdout='', stderr=''):
            fake = MagicMock()
            fake.poll.return_value = returncode
            fake.returncode = returncode
            fake.communicate.return_value = (stdout, stderr)
            return fake

        cases = [
            (proc(0, '', ''), ProviderEmptyAnswerError),
            (proc(1, '', 'Error: model not found'), ProviderFatalError),
            (proc(1, '', 'Connection reset by peer'), ProviderTransientError),
        ]
        for fake_proc, expected in cases:
            with patch('apps.decision.advisor.shutil.which', return_value='/bin/opencode'), \
                 patch('apps.decision.advisor.subprocess.Popen', return_value=fake_proc):
                with self.assertRaises(expected):
                    advisor_module._call_opencode_cli_once('вопрос')

    def test_google_usage_is_captured(self):
        import sys
        import types

        fake_google = types.ModuleType('google')
        fake_google.genai = MagicMock()
        response = MagicMock()
        response.text = 'Ответ Google'
        response.usage_metadata.prompt_token_count = 11
        response.usage_metadata.candidates_token_count = 7
        fake_google.genai.Client.return_value.models.generate_content.return_value = response
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'), \
                 patch.dict(sys.modules, {'google': fake_google}):
                NautilusAdvisorService.save_config({'backend': 'google', 'api_key': 'test-key'})
                entry = NautilusAdvisorService.ask('Разбор', account=self.account, save_history=False)
        self.assertEqual(entry['answer'], 'Ответ Google')
        self.assertEqual(entry['usage']['provider'], 'google')
        self.assertEqual(entry['usage']['tokens_in'], 11)
        self.assertEqual(entry['usage']['tokens_out'], 7)
        self.assertIsNone(entry['usage']['cost_usd'])

    def test_attachments_reach_provider_and_regenerate_replaces_last_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli'})
                chat = NautilusAdvisorService.create_chat(user=self.user)
                prompts = []

                def fake_call(prompt, model='', base_url=''):
                    prompts.append(prompt)
                    return 'Ответ советника'

                with patch('apps.decision.advisor._call_hermes_cli', side_effect=fake_call):
                    first = NautilusAdvisorService.ask(
                        'Первый вопрос', account=self.account, chat_id=chat['id'], user=self.user,
                        attachments=[{'name': 'report.txt', 'text': 'Данные из отчёта: рост 5%'}],
                        request_id='req-attachments-first',
                    )
                    NautilusAdvisorService.ask(
                        'Второй вопрос', account=self.account, chat_id=chat['id'], user=self.user,
                        regenerate=True,
                    )
                self.assertIn('[Приложенные материалы]', prompts[0])
                self.assertIn('report.txt', prompts[0])
                self.assertIn('Данные из отчёта', prompts[0])
                self.assertIn('report.txt', first['attachments_summary'])
                self.assertEqual(get_advisor_status('req-attachments-first')['stage'], 'done')
                msgs = NautilusAdvisorService.get_history(chat_id=chat['id'], user=self.user)
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0]['question'], 'Второй вопрос')

    def test_request_registry_stages_and_cancel(self):
        rid = 'req-cancel-direct'
        start_advisor_request(rid)
        self.assertEqual(get_advisor_status(rid), {
            'stage': 'context', 'done': False, 'cancelled': False,
        })
        advisor_module.set_advisor_stage(rid, 'rag')
        self.assertEqual(get_advisor_status(rid)['stage'], 'rag')
        self.assertTrue(cancel_advisor_request(rid))
        self.assertTrue(get_advisor_status(rid)['cancelled'])
        self.assertFalse(cancel_advisor_request('req-does-not-exist'))
        # STOP, нажатый до старта обработки, не должен теряться.
        self.assertTrue(get_advisor_status('req-does-not-exist')['cancelled'])
        start_advisor_request('req-does-not-exist')
        self.assertTrue(get_advisor_status('req-does-not-exist')['cancelled'])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                with self.assertRaises(RuntimeError):
                    NautilusAdvisorService.ask(
                        'Отменённый запрос', account=self.account, save_history=False, request_id=rid,
                    )
                with self.assertRaises(RuntimeError):
                    NautilusAdvisorService.ask(
                        'Отмена пришла раньше старта', account=self.account,
                        save_history=False, request_id='req-does-not-exist',
                    )
        status = get_advisor_status(rid)
        self.assertTrue(status['done'])
        self.assertTrue(status['cancelled'])
        self.assertEqual(get_advisor_status(None)['done'], True)

    def test_opencode_cli_popen_cancel_and_success(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.communicate.return_value = ('', '')
        with patch('apps.decision.advisor.shutil.which', return_value='/bin/opencode'), \
             patch('apps.decision.advisor.subprocess.Popen', return_value=proc), \
             patch('apps.decision.advisor.time.sleep'):
            start_advisor_request('req-cli-cancel')
            cancel_advisor_request('req-cli-cancel')
            with self.assertRaises(RuntimeError):
                _call_opencode_cli('вопрос', request_id='req-cli-cancel')
        proc.kill.assert_called_once()

        success_proc = MagicMock()
        success_proc.poll.return_value = 0
        success_proc.communicate.return_value = ('Ответ CLI', '')
        success_proc.returncode = 0
        with patch('apps.decision.advisor.shutil.which', return_value='/bin/opencode'), \
             patch('apps.decision.advisor.subprocess.Popen', return_value=success_proc), \
             patch('apps.decision.advisor.time.sleep'):
            self.assertEqual(_call_opencode_cli('вопрос'), 'Ответ CLI')

        # Процесс, который «висит»: communicate не возвращается до kill.
        hung = MagicMock()
        hung.poll.return_value = None
        release = threading.Event()

        def _hang():
            release.wait(5)
            return ('', '')

        hung.communicate.side_effect = _hang
        clock = {'t': 0.0}

        def fast_clock():
            # Часы прыгают вперёд: таймаут срабатывает без реального ожидания.
            clock['t'] += 100.0
            return clock['t']

        with patch('apps.decision.advisor.shutil.which', return_value='/bin/opencode'), \
             patch('apps.decision.advisor.subprocess.Popen', return_value=hung), \
             patch('apps.decision.advisor.time.sleep'), \
             patch('apps.decision.advisor._kill_process_tree', side_effect=lambda p: release.set()), \
             patch('apps.decision.advisor.time.monotonic', side_effect=fast_clock):
            with self.assertRaises(subprocess.TimeoutExpired):
                _call_opencode_cli('вопрос')

    def test_timeout_kills_whole_process_tree(self):
        """Регресс: proc.kill() убивал только .CMD-обёртку, opencode.exe оставался жить."""
        proc = MagicMock()
        proc.pid = 4321
        with patch('apps.decision.advisor.os.name', 'nt'), \
             patch('apps.decision.advisor.subprocess.run') as run:
            advisor_module._kill_process_tree(proc)
        args = run.call_args[0][0]
        self.assertEqual(args[:3], ['taskkill', '/F', '/T'])
        self.assertIn('4321', args)
        proc.kill.assert_not_called()

    def test_timeout_kills_process_when_taskkill_unavailable(self):
        proc = MagicMock()
        proc.pid = 99
        with patch('apps.decision.advisor.os.name', 'posix'):
            advisor_module._kill_process_tree(proc)
        proc.kill.assert_called_once()

    def test_opencode_cli_reads_large_stdout_without_deadlock(self):
        """Регресс: без вычитывания пайпов CLI блокировался на буфере и уходил в таймаут."""
        import sys

        real_popen = subprocess.Popen
        script = "import sys; sys.stdout.write('x' * 200000); sys.stdout.flush()"

        def fake_popen(cmd, **kwargs):  # noqa: ANN001 - тестовая обёртка
            return real_popen([sys.executable, '-c', script], **kwargs)

        started = time.monotonic()
        with patch('apps.decision.advisor.shutil.which', return_value='/bin/opencode'), \
             patch('apps.decision.advisor.subprocess.Popen', side_effect=fake_popen):
            out = _call_opencode_cli('вопрос')
        elapsed = time.monotonic() - started
        self.assertEqual(len(out.strip()), 200000)
        self.assertLess(elapsed, 60, 'ответ должен приходить, а не уходить в таймаут')

    def test_chat_settings_tags_search_export_and_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                chat = NautilusAdvisorService.create_chat(title='Биткоин обзор', user=self.user)
                updated = NautilusAdvisorService.set_chat_settings(chat['id'], {
                    'model': 'm1', 'effort': 'high',
                    'attach_context': False, 'show_reasoning': False,
                }, user=self.user)
                self.assertEqual(updated['settings']['model'], 'm1')
                self.assertFalse(updated['settings']['attach_context'])
                tagged = NautilusAdvisorService.set_chat_tags(
                    chat['id'], ['Крипто', 'обзор', 'Крипто'], user=self.user,
                )
                self.assertEqual(tagged['tags'], ['Крипто', 'обзор'])
                self.assertEqual(len(NautilusAdvisorService.search_chats('ОБЗОР', user=self.user)), 1)
                self.assertEqual(NautilusAdvisorService.search_chats('нет-такого', user=self.user), [])

                NautilusAdvisorService._append_history({
                    'id': 'msg-1', 'question': 'Что по BTC?',
                    'verdict': 'HOLD', 'confidence': 'medium',
                    'answer': 'Держим позицию.', 'timestamp': '2026-11-27T10:00:00+00:00',
                    'sources': [{'title': 'Материал', 'source': 'CoinDesk', 'date': '2026-11-26'}],
                }, chat_id=chat['id'], user=self.user)
                markdown = NautilusAdvisorService.export_chat_markdown(chat['id'], user=self.user)
                for fragment in ('Биткоин обзор', 'Что по BTC?', 'HOLD', 'medium',
                                 'Держим позицию.', 'CoinDesk', '2026-11-26'):
                    self.assertIn(fragment, markdown)
                with self.assertRaises(ValueError):
                    NautilusAdvisorService.set_message_feedback(chat['id'], 'msg-1', 'maybe', user=self.user)
                rated = NautilusAdvisorService.set_message_feedback(chat['id'], 'msg-1', 'up', user=self.user)
                self.assertEqual(rated['messages'][0]['feedback'], 'up')

    def test_api_actions_for_expanded_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                new_chat = self._post({'action': 'new_chat', 'title': 'Тест расширенного чата'})
                self.assertEqual(new_chat.status_code, 200)
                cid = new_chat.json()['chat']['id']

                asked = self._post({
                    'account_id': self.account.id, 'chat_id': cid, 'symbol': 'SOL/USDT:USDT',
                    'question': 'Разбор с вложением', 'request_id': 'req-api-ask',
                    'attachments': [{'name': 'notes.md', 'text': 'Заметки по сделке'}],
                })
                self.assertEqual(asked.status_code, 200)
                entry = asked.json()['entry']
                self.assertIn('notes.md', entry['attachments_summary'])
                self.assertIn('confidence_reason', entry)
                self.assertEqual(entry['usage']['provider'], 'quant_local')

                status = self._post({'action': 'status', 'request_id': 'req-api-ask'})
                self.assertTrue(status.json()['ok'])
                self.assertEqual(status.json()['status']['stage'], 'done')
                self.assertTrue(status.json()['done'])

                start_advisor_request('req-api-cancel', owner_id=self.user.id)
                cancelled = self._post({'action': 'cancel', 'request_id': 'req-api-cancel'})
                self.assertTrue(cancelled.json()['cancelled'])
                self.assertTrue(cancelled.json()['status']['cancelled'])
                unknown = self._post({'action': 'cancel', 'request_id': 'req-unknown'})
                self.assertFalse(unknown.json()['cancelled'])

                msg_id = entry['id']
                feedback = self._post({
                    'action': 'feedback', 'chat_id': cid, 'msg_id': msg_id, 'rating': 'down',
                })
                self.assertEqual(feedback.status_code, 200)
                rated = next(m for m in feedback.json()['chat']['messages'] if m['id'] == msg_id)
                self.assertEqual(rated['feedback'], 'down')

                exported = self._post({'action': 'export_chat', 'chat_id': cid})
                self.assertIn('Разбор с вложением', exported.json()['markdown'])

                settings = self._post({
                    'action': 'set_chat_settings', 'chat_id': cid,
                    'settings': {'model': 'gpt-test', 'effort': 'low', 'show_reasoning': False},
                })
                self.assertEqual(settings.json()['settings']['model'], 'gpt-test')
                tags = self._post({
                    'action': 'set_chat_tags', 'chat_id': cid, 'tags': ['btc', 'обзор'],
                })
                self.assertEqual(tags.json()['tags'], ['btc', 'обзор'])
                found = self._post({'action': 'search_chats', 'q': 'ОБЗОР'})
                self.assertEqual(len(found.json()['chats']), 1)

                with patch('apps.execution.mvp_views.RuntimeServiceManager.status', return_value={
                    'telegram_advisor': {
                        'running': True, 'last_status': 'Слушает сообщения',
                        'last_run': '2026-11-27T10:00:00+00:00', 'queue': 3,
                    },
                }):
                    tg = self._post({'action': 'telegram_status'})
                self.assertEqual(tg.status_code, 200)
                self.assertTrue(tg.json()['enabled'])
                self.assertEqual(tg.json()['status'], 'Слушает сообщения')
                self.assertEqual(tg.json()['last_message_at'], '2026-11-27T10:00:00+00:00')
                self.assertEqual(tg.json()['queue'], 3)

                bad_rating = self._post({
                    'action': 'feedback', 'chat_id': cid, 'msg_id': msg_id, 'rating': 'sideways',
                })
                self.assertEqual(bad_rating.status_code, 400)


class AdvisorRegenerateTargetTests(TestCase):
    """Перегенерация должна удалять именно то сообщение, у которого нажата кнопка."""

    def setUp(self):
        self.user = User.objects.create_user('adv_regen_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )

    def test_regenerate_msg_id_keeps_newest_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli'})
                chat = NautilusAdvisorService.create_chat(user=self.user)
                with patch('apps.decision.advisor._call_hermes_cli', return_value='Ответ'):
                    first = NautilusAdvisorService.ask(
                        'Вопрос 1', account=self.account, chat_id=chat['id'], user=self.user,
                    )
                    second = NautilusAdvisorService.ask(
                        'Вопрос 2', account=self.account, chat_id=chat['id'], user=self.user,
                    )
                    NautilusAdvisorService.ask(
                        'Вопрос 1', account=self.account, chat_id=chat['id'], user=self.user,
                        regenerate=True, regenerate_msg_id=first['id'],
                    )
                msgs = NautilusAdvisorService.get_history(chat_id=chat['id'], user=self.user)
                ids = [m['id'] for m in msgs]
                self.assertNotIn(first['id'], ids, 'старое сообщение должно быть заменено')
                self.assertIn(second['id'], ids, 'последнее сообщение не должно пострадать')
                self.assertEqual([m['question'] for m in msgs], ['Вопрос 2', 'Вопрос 1'])

    def test_unknown_regenerate_msg_id_keeps_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli'})
                chat = NautilusAdvisorService.create_chat(user=self.user)
                with patch('apps.decision.advisor._call_hermes_cli', return_value='Ответ'):
                    NautilusAdvisorService.ask(
                        'Единственный вопрос', account=self.account, chat_id=chat['id'], user=self.user,
                    )
                    NautilusAdvisorService._drop_last_message(
                        chat['id'], user=self.user, msg_id='несуществующий',
                    )
                msgs = NautilusAdvisorService.get_history(chat_id=chat['id'], user=self.user)
                self.assertEqual(len(msgs), 1)


class AdvisorChatOverridesTests(TestCase):
    """Настройки чата (модель, подмешивание контекста) должны реально применяться."""

    def setUp(self):
        self.user = User.objects.create_user('adv_override_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )

    def test_chat_model_and_context_flag_are_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                NautilusAdvisorService.save_config({'backend': 'hermes_cli', 'model': 'global-model'})
                chat = NautilusAdvisorService.create_chat(user=self.user)
                seen = {}

                def fake_call(prompt, model='', base_url=''):
                    seen['model'] = model
                    seen['prompt'] = prompt
                    return 'Ответ'

                with patch('apps.decision.advisor._call_hermes_cli', side_effect=fake_call):
                    NautilusAdvisorService.ask(
                        'Проверка', account=self.account, chat_id=chat['id'], user=self.user,
                        model_override='chat-model', attach_context=False,
                    )
                self.assertEqual(seen['model'], 'chat-model')
                self.assertNotIn('Живой контекст терминала', seen['prompt'])

    def test_telegram_queue_absent_is_not_faked(self):
        client = Client()
        client.force_login(self.user)
        with patch('apps.execution.mvp_views.RuntimeServiceManager.status', return_value={
            'telegram_advisor': {'running': False, 'last_status': 'Остановлен'},
        }):
            resp = client.post(
                '/api/advisor/ask/',
                data=json.dumps({'action': 'telegram_status'}),
                content_type='application/json',
            )
        payload = resp.json()
        self.assertIsNone(payload['queue'])
        self.assertIsInstance(payload['advisor_queue'], int)

    def test_parallel_history_appends_do_not_lose_messages(self):
        """Два одновременных запроса не должны затирать сообщения друг друга."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch('apps.decision.advisor._history_path', return_value=root / 'advisor_history.json'), \
                 patch('apps.decision.advisor._config_path', return_value=root / 'advisor_config.json'):
                chat = NautilusAdvisorService.create_chat(user=self.user)
                errors = []

                def append(idx):
                    try:
                        NautilusAdvisorService._append_history({
                            'id': f'msg-{idx}',
                            'question': f'Вопрос {idx}',
                            'answer': 'Ответ',
                            'timestamp': f'2026-11-28T10:00:{idx:02d}+00:00',
                        }, chat_id=chat['id'], user=self.user)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)

                threads = [threading.Thread(target=append, args=(i,)) for i in range(10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(20)
                self.assertEqual(errors, [])
                msgs = NautilusAdvisorService.get_history(chat_id=chat['id'], user=self.user)
                ids = {m['id'] for m in msgs}
                self.assertEqual(len(ids), 10, f'потеряны сообщения: {sorted(ids)}')

class AdvisorLegacyKeyPortabilityTests(TestCase):
    """Ключ одного вендора не должен переезжать на хост другого.

    Легаси-движок хранит единственный ключ в AdvisorCredential, без привязки
    к движку. Поэтому смена движка между двумя ключевыми провайдерами обязана
    стереть сохранённый ключ, если новый не задан.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        patcher = patch(
            'apps.decision.advisor._config_path',
            return_value=root / 'advisor_config.json',
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        from apps.decision.models import AdvisorCredential

        self.credential = AdvisorCredential
        self.credential.objects.all().delete()

    def test_backend_change_between_key_engines_clears_stored_key(self):
        NautilusAdvisorService.save_config({'backend': 'google', 'api_key': 'google-key'})
        self.assertEqual(self.credential.get_key(), 'google-key')

        NautilusAdvisorService.save_config({'backend': 'openai_compat', 'api_key': ''})

        self.assertEqual(self.credential.get_key(), '')

    def test_backend_change_with_typed_key_stores_typed_key(self):
        NautilusAdvisorService.save_config({'backend': 'google', 'api_key': 'google-key'})

        NautilusAdvisorService.save_config({'backend': 'openai_compat', 'api_key': 'openai-key'})

        self.assertEqual(self.credential.get_key(), 'openai-key')

    def test_switch_to_keyless_engine_keeps_stored_key(self):
        NautilusAdvisorService.save_config({'backend': 'openai_compat', 'api_key': 'openai-key'})

        NautilusAdvisorService.save_config({'backend': 'quant_local', 'api_key': ''})

        self.assertEqual(self.credential.get_key(), 'openai-key')

    def test_same_engine_with_empty_key_keeps_stored_key(self):
        NautilusAdvisorService.save_config({'backend': 'openai_compat', 'api_key': 'openai-key'})

        NautilusAdvisorService.save_config({'backend': 'openai_compat', 'api_key': ''})

        self.assertEqual(self.credential.get_key(), 'openai-key')

    def test_switch_from_keyless_engine_does_not_invent_key(self):
        # Из бесключевого движка в ключевой: сохранённого ключа нет, и
        # придумывать его из ниоткуда нельзя.
        NautilusAdvisorService.save_config({'backend': 'quant_local', 'api_key': ''})

        NautilusAdvisorService.save_config({'backend': 'google', 'api_key': ''})

        self.assertEqual(self.credential.get_key(), '')


class AdvisorMultiTickerAndCancelTests(TestCase):
    def setUp(self):
        from datetime import datetime, timedelta, timezone
        from apps.exchanges.models import ExchangeAccount, TradingPair
        from apps.market_data.models import Candle

        self.user = User.objects.create_user(username='adv_multi_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.xrp_spot = TradingPair.objects.create(
            exchange=self.account, symbol='XRP/USDT', base_asset='XRP', quote_asset='USDT', is_active=True,
        )
        self.xrp_perp = TradingPair.objects.create(
            exchange=self.account, symbol='XRP/USDT:USDT', base_asset='XRP', quote_asset='USDT', is_active=True,
        )
        base_dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        rows = []
        for idx in range(40):
            ts = base_dt + timedelta(days=idx)
            rows.append(Candle(
                pair=self.btc, timeframe='1d', timestamp=ts,
                open=50000 + idx * 100, high=50100 + idx * 100, low=49900 + idx * 100, close=50050 + idx * 100, volume=100,
            ))
            rows.append(Candle(
                pair=self.xrp_perp, timeframe='1d', timestamp=ts,
                open=0.80 + idx * 0.002, high=0.82 + idx * 0.002, low=0.79 + idx * 0.002, close=0.81 + idx * 0.002, volume=1000,
            ))
        Candle.objects.bulk_create(rows)

    def test_detect_pair_prefers_usdt_perp_over_spot(self):
        from apps.decision.advisor import _detect_pair_from_question
        from apps.exchanges.models import TradingPair

        pairs = TradingPair.objects.filter(exchange=self.account, is_active=True).order_by('symbol')
        picked = _detect_pair_from_question('Что по XRP сейчас?', pairs, self.btc)
        self.assertEqual(picked, self.xrp_perp)

    def test_build_market_context_includes_extra_mentioned_pair_technicals(self):
        with patch('apps.decision.rag._memory_root', return_value=Path(tempfile.gettempdir()) / 'nonexistent_kn_dir'):
            ctx = NautilusAdvisorService._build_market_context(
                'Брат, оцени btc и xrp', self.account, 'BTC/USDT:USDT', '1d',
            )
        self.assertEqual(ctx['pair_symbol'], 'BTC/USDT:USDT')
        joined = '\n'.join(ctx['tech_lines'])
        self.assertIn('Дополнительные упомянутые в вопросе инструменты (1d):', joined)
        self.assertIn('XRP/USDT:USDT last=', joined)
        self.assertIn('свечей: 40', joined)

    def test_ask_endpoint_returns_200_when_cancelled_by_user(self):
        from apps.decision.advisor import AdvisorCancelledError

        client = Client()
        client.force_login(self.user)
        with patch('apps.decision.advisor.NautilusAdvisorService.ask', side_effect=AdvisorCancelledError('Запрос отменён пользователем.')):
            resp = client.post(
                '/api/advisor/ask/',
                data=json.dumps({'action': 'ask', 'account_id': self.account.id, 'question': 'BTC'}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertFalse(payload['ok'])
        self.assertTrue(payload['cancelled'])

    def test_context_includes_atr_risk_plan_pending_and_broad_market_detection(self):
        from datetime import timedelta
        from django.utils import timezone
        from apps.execution.models import TradeProposal

        TradeProposal.objects.create(
            account=self.account,
            pair=self.xrp_perp,
            mode='MANUAL',
            side='LONG',
            size_usd=100,
            entry_price=0.81,
            stop_loss_price=0.78,
            take_profit_price=0.87,
            status='PENDING',
            signal={'strategy_label': 'Triple SuperTrend'},
            expires_at=timezone.now() + timedelta(hours=12),
        )
        with patch('apps.decision.rag._memory_root', return_value=Path(tempfile.gettempdir()) / 'nonexistent_kn_dir'):
            single_ctx = NautilusAdvisorService._build_market_context(
                'Оцени BTC и XRP: где уровни?', self.account, 'BTC/USDT:USDT', '1d',
            )
            broad_ctx = NautilusAdvisorService._build_market_context(
                'Куда сейчас зайти в лонг?', self.account, 'BTC/USDT:USDT', '1d',
            )
        self.assertIn('Волатильность ATR(14):', single_ctx['facts_text'])
        self.assertIn('Ориентир риск-плана', single_ctx['facts_text'])
        self.assertIn('ATR14=', '\n'.join(single_ctx['tech_lines']))
        self.assertIn('Активные торговые предложения (PENDING', single_ctx['facts_text'])
        self.assertIn('LONG XRP/USDT:USDT', single_ctx['facts_text'])
        self.assertEqual(broad_ctx['pair_symbol'], 'ВСЕ')
        self.assertIn('Режим обзора: ВСЕ уникальные пары', broad_ctx['facts_text'])

    def test_signal_arbiter_noop_embeddings_flag(self):
        from apps.decision.arbiter import SignalArbiter
        from apps.decision.vector_store import NoopEmbeddingProvider

        with patch('apps.decision.rag.KnowledgeRAGService.search', return_value={'results': []}) as mock_search:
            SignalArbiter.evaluate(
                {'action': 'HOLD', 'pair': 'BTC/USDT:USDT', 'strategy': 'test'},
                use_remote_embeddings=False,
            )
        self.assertIsInstance(mock_search.call_args.kwargs.get('embedding_provider'), NoopEmbeddingProvider)

    def test_same_provider_fallback_models_prefers_paid_after_free(self):
        import time as _time
        from apps.decision.advisor import _MODELS_CACHE, _same_provider_fallback_models

        base = 'https://plusvibe.example/v1'
        _MODELS_CACHE[('openai_compat', base)] = (
            _time.monotonic(),
            {
                'ok': True,
                'backend': 'openai_compat',
                'models': ['deepseek-v4-flash-0731:free', 'deepseek-v4.1-flash-1017', 'glm-5.3-flash:free'],
            },
        )
        try:
            fallbacks = _same_provider_fallback_models(base, 'k', 'deepseek-v4-flash-0731:free')
        finally:
            _MODELS_CACHE.pop(('openai_compat', base), None)
        self.assertEqual(fallbacks, ['deepseek-v4.1-flash-1017', 'glm-5.3-flash:free'])
