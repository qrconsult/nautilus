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
