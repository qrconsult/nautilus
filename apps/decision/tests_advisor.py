import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.decision.advisor import NautilusAdvisorService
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
