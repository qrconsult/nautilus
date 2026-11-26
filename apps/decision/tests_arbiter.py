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
