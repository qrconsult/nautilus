"""Security and validation regression tests for LLMSanityChecker and LLMVerdict."""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from pydantic import ValidationError

from apps.decision.services import LLM_REQUEST_TIMEOUT_SEC, LLMSanityChecker, LLMVerdict


class LLMSanityCheckerSecurityTests(SimpleTestCase):
    def _signal(self):
        return {
            'pair': 'BTC/USDT:USDT',
            'action': 'LONG',
            'reason': 'breakout',
            'metrics': {'funding_rate_pct': 0.01, 'oi_usd': 1000000},
        }

    def test_provider_key_isolation_no_cross_vendor_leak(self):
        fake_settings = SimpleNamespace(
            default_llm_provider='openai',
            default_model_name='gpt-4o-mini',
            global_system_prompt='system',
        )
        fake_openai_mod = MagicMock()
        with patch('apps.decision.services.SystemGlobalSettings.get_settings', return_value=fake_settings), \
             patch.dict(os.environ, {'GEMINI_API_KEY': 'gemini-only-key'}, clear=True), \
             patch.dict('sys.modules', {'openai': fake_openai_mod}):
            verdict = LLMSanityChecker.evaluate_signal(self._signal())

        self.assertFalse(verdict.is_approved)
        self.assertFalse(verdict.available)
        fake_openai_mod.OpenAI.assert_not_called()

        # override_global_ai branch must also isolate keys by provider.
        profile = SimpleNamespace(
            override_global_ai=True,
            custom_llm_provider='anthropic',
            custom_model_name='claude-3-5-haiku-20241022',
            custom_api_key='',
            custom_prompt='custom',
        )
        fake_anthropic_mod = MagicMock()
        with patch('apps.decision.services.SystemGlobalSettings.get_settings', return_value=fake_settings), \
             patch.dict(os.environ, {'GEMINI_API_KEY': 'gemini-key', 'OPENAI_API_KEY': 'openai-key'}, clear=True), \
             patch.dict('sys.modules', {'anthropic': fake_anthropic_mod}):
            verdict2 = LLMSanityChecker.evaluate_signal(self._signal(), user_profile=profile)

        self.assertFalse(verdict2.is_approved)
        self.assertFalse(verdict2.available)
        fake_anthropic_mod.Anthropic.assert_not_called()

    def test_llm_verdict_rejects_invalid_confidence_and_risk_level(self):
        with self.assertRaises(ValidationError):
            LLMVerdict(is_approved=True, confidence=1.5, risk_level='LOW', reasoning='bad')
        with self.assertRaises(ValidationError):
            LLMVerdict(is_approved=True, confidence=-0.1, risk_level='LOW', reasoning='bad')
        with self.assertRaises(ValidationError):
            LLMVerdict(is_approved=True, confidence=0.5, risk_level='EXTREME', reasoning='bad')

        ok = LLMVerdict(is_approved=True, confidence=0.8, risk_level='MEDIUM', reasoning='ok')
        self.assertEqual(ok.confidence, 0.8)
        self.assertEqual(ok.risk_level, 'MEDIUM')

    def test_llm_clients_receive_explicit_timeout(self):
        payload = json.dumps({
            'is_approved': True,
            'confidence': 0.75,
            'risk_level': 'LOW',
            'reasoning': 'valid',
        })

        # OpenAI timeout
        openai_settings = SimpleNamespace(
            default_llm_provider='openai',
            default_model_name='gpt-4o-mini',
            global_system_prompt='system',
        )
        fake_openai_mod = MagicMock()
        fake_openai_mod.OpenAI.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=payload))],
        )
        with patch('apps.decision.services.SystemGlobalSettings.get_settings', return_value=openai_settings), \
             patch.dict(os.environ, {'OPENAI_API_KEY': 'sk-test'}, clear=True), \
             patch.dict('sys.modules', {'openai': fake_openai_mod}):
            verdict = LLMSanityChecker.evaluate_signal(self._signal())
        self.assertTrue(verdict.is_approved)
        self.assertEqual(fake_openai_mod.OpenAI.call_args.kwargs.get('timeout'), LLM_REQUEST_TIMEOUT_SEC)

        # Anthropic timeout
        anthropic_settings = SimpleNamespace(
            default_llm_provider='anthropic',
            default_model_name='claude-3-5-haiku-20241022',
            global_system_prompt='system',
        )
        fake_anthropic_mod = MagicMock()
        fake_anthropic_mod.Anthropic.return_value.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(text=payload)],
        )
        with patch('apps.decision.services.SystemGlobalSettings.get_settings', return_value=anthropic_settings), \
             patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'ant-test'}, clear=True), \
             patch.dict('sys.modules', {'anthropic': fake_anthropic_mod}):
            verdict = LLMSanityChecker.evaluate_signal(self._signal())
        self.assertTrue(verdict.is_approved)
        self.assertEqual(fake_anthropic_mod.Anthropic.call_args.kwargs.get('timeout'), LLM_REQUEST_TIMEOUT_SEC)

        # Google GenAI timeout
        google_settings = SimpleNamespace(
            default_llm_provider='google',
            default_model_name='gemini-2.5-flash',
            global_system_prompt='system',
        )
        fake_genai = MagicMock()
        fake_genai.Client.return_value.models.generate_content.return_value = SimpleNamespace(text=payload)
        fake_google = SimpleNamespace(genai=fake_genai)
        with patch('apps.decision.services.SystemGlobalSettings.get_settings', return_value=google_settings), \
             patch.dict(os.environ, {'GEMINI_API_KEY': 'gem-test'}, clear=True), \
             patch.dict('sys.modules', {'google': fake_google, 'google.genai': fake_genai}):
            verdict = LLMSanityChecker.evaluate_signal(self._signal())
        self.assertTrue(verdict.is_approved)
        self.assertEqual(
            fake_genai.Client.call_args.kwargs.get('http_options'),
            {'timeout': int(LLM_REQUEST_TIMEOUT_SEC * 1000)},
        )
