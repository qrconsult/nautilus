import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.decision.arbiter import SignalArbiter


class SignalArbiterTests(SimpleTestCase):
    def test_approve_when_aligned_and_no_macro_risk(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('apps.decision.rag._memory_root', return_value=Path(tmp)):
                res = SignalArbiter.evaluate(
                    {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.01}},
                    influencer_ctx={'bias': 'BULLISH', 'risk_flags': []},
                )
        self.assertEqual(res['verdict'], 'APPROVE')
        self.assertEqual(res['size_multiplier'], 1.0)
        self.assertEqual(res['risk_level'], 'LOW')

    def test_reduce_50_on_bias_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('apps.decision.rag._memory_root', return_value=Path(tmp)):
                res = SignalArbiter.evaluate(
                    {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.01}},
                    influencer_ctx={'bias': 'BEARISH', 'risk_flags': []},
                )
        self.assertEqual(res['verdict'], 'REDUCE_50')
        self.assertEqual(res['size_multiplier'], 0.5)

    def test_veto_on_triple_conflict_bias_macro_and_funding(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('apps.decision.rag._memory_root', return_value=Path(tmp)):
                res = SignalArbiter.evaluate(
                    {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.08}},
                    influencer_ctx={'bias': 'BEARISH', 'risk_flags': ['ФРС / ставка']},
                )
        self.assertEqual(res['verdict'], 'VETO')
        self.assertEqual(res['size_multiplier'], 0.0)
        self.assertEqual(res['risk_level'], 'HIGH')

    def test_fresh_risk_off_penalizes_long_but_not_short_and_replaces_keywords(self):
        fresh_risk_off = {
            'available': True,
            'is_fresh': True,
            'macro_regime': 'RISK_OFF',
            'stress_score': 72,
            'oil_shock': {'status': 'NORMAL'},
            'geo_stress': {'level': 'LOW'},
            'summary_line': 'Режим: RISK_OFF (стресс 72/100) | Нефть: NORMAL | Геополитика: LOW | Данные: свежие',
        }
        rag_with_macro_kw = {
            'results': [
                {'title': 'ФРС повышает ставку на фоне инфляции', 'snippet': 'FOMC CPI', 'source': 'rss', 'date': '2026-03-01'},
            ],
        }
        with patch('apps.decision.arbiter.KnowledgeRAGService.search', return_value=rag_with_macro_kw):
            long_res = SignalArbiter.evaluate(
                {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.01}},
                influencer_ctx={'bias': 'BULLISH', 'risk_flags': ['ФРС / ставка']},
                fundamental_snapshot=fresh_risk_off,
            )
            short_res = SignalArbiter.evaluate(
                {'action': 'SHORT', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': -0.01}},
                influencer_ctx={'bias': 'BEARISH', 'risk_flags': ['ФРС / ставка']},
                fundamental_snapshot=fresh_risk_off,
            )

        self.assertEqual(long_res['verdict'], 'REDUCE_50')
        self.assertEqual(long_res['size_multiplier'], 0.5)
        self.assertIn('fundamental_regime', long_res)
        self.assertEqual(long_res['fundamental_regime']['macro_regime'], 'RISK_OFF')
        self.assertTrue(any('RISK_OFF' in r for r in long_res['reasons']))
        self.assertFalse(any('RAG:' in r for r in long_res['reasons']))

        # SHORT is not penalized in RISK_OFF (when oil/geo not spiking), and RAG keywords are replaced
        self.assertEqual(short_res['verdict'], 'APPROVE')
        self.assertEqual(short_res['size_multiplier'], 1.0)
        self.assertEqual(short_res['fundamental_regime']['macro_regime'], 'RISK_OFF')

    def test_oil_spike_or_high_geo_penalizes_both_long_and_short(self):
        oil_spike_snap = {
            'available': True,
            'is_fresh': True,
            'macro_regime': 'NEUTRAL',
            'stress_score': 55,
            'oil_shock': {'status': 'SPIKE_UP', 'wti': 98.5, 'chg_5d_pct': 11.2},
            'geo_stress': {'level': 'LOW'},
            'summary_line': 'Режим: NEUTRAL | Нефть: SPIKE_UP',
        }
        high_geo_snap = {
            'available': True,
            'is_fresh': True,
            'macro_regime': 'NEUTRAL',
            'stress_score': 58,
            'oil_shock': {'status': 'NORMAL'},
            'geo_stress': {'level': 'HIGH'},
            'summary_line': 'Режим: NEUTRAL | Геополитика: HIGH',
        }
        with patch('apps.decision.arbiter.KnowledgeRAGService.search', return_value={'results': []}):
            for snap in (oil_spike_snap, high_geo_snap):
                long_res = SignalArbiter.evaluate(
                    {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.0}},
                    influencer_ctx={'bias': 'BULLISH', 'risk_flags': []},
                    fundamental_snapshot=snap,
                )
                short_res = SignalArbiter.evaluate(
                    {'action': 'SHORT', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.0}},
                    influencer_ctx={'bias': 'BEARISH', 'risk_flags': []},
                    fundamental_snapshot=snap,
                )
                self.assertEqual(long_res['verdict'], 'REDUCE_50')
                self.assertEqual(short_res['verdict'], 'REDUCE_50')

    def test_stale_or_missing_fundamentals_falls_back_to_rag_keywords(self):
        stale_snap = {
            'available': True,
            'is_fresh': False,
            'macro_regime': 'RISK_ON',
            'stress_score': 20,
            'oil_shock': {'status': 'NORMAL'},
            'geo_stress': {'level': 'LOW'},
            'summary_line': 'Режим: RISK_ON | Данные: устаревшие',
        }
        missing_snap = {
            'available': False,
            'is_fresh': False,
            'macro_regime': 'UNKNOWN',
            'stress_score': 40,
            'oil_shock': {'status': 'UNKNOWN'},
            'geo_stress': {'level': 'UNKNOWN'},
            'summary_line': 'Фундаментальный фон: данных нет',
        }
        rag_with_macro_kw = {
            'results': [
                {'title': 'Заседание ФРС по ставке', 'snippet': 'ожидания рынка', 'source': 'rss', 'date': '2026-03-01'},
            ],
        }
        with patch('apps.decision.arbiter.KnowledgeRAGService.search', return_value=rag_with_macro_kw):
            stale_res = SignalArbiter.evaluate(
                {'action': 'SHORT', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.0}},
                influencer_ctx={'bias': 'BEARISH', 'risk_flags': []},
                fundamental_snapshot=stale_snap,
            )
            missing_res = SignalArbiter.evaluate(
                {'action': 'SHORT', 'pair': 'BTC/USDT:USDT', 'metrics': {'funding_rate_pct': 0.0}},
                influencer_ctx={'bias': 'BEARISH', 'risk_flags': []},
                fundamental_snapshot=missing_snap,
            )

        self.assertEqual(stale_res['verdict'], 'REDUCE_50')
        self.assertTrue(any('RAG' in r for r in stale_res['reasons']))
        self.assertEqual(missing_res['verdict'], 'REDUCE_50')
        self.assertIsNone(missing_res['fundamental_regime'])
