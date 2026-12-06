import json
import urllib.error
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.decision.llm_client import chat_completions_with_fallback, fallback_models


def _http_error(code: int, body: str = 'error') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url='https://test/v1/chat/completions', code=code, msg=body,
        hdrs=None, fp=None,
    )


class _FakeResp:
    def __init__(self, payload: dict):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self._payload).encode('utf-8')


def _ok_payload(model: str, content: str) -> dict:
    return {
        'choices': [{'message': {'content': content}}],
        'usage': {'prompt_tokens': 11, 'completion_tokens': 7},
    }


class FallbackModelsTests(SimpleTestCase):
    def test_primary_first_then_env_chain_without_duplicates(self):
        with patch.dict('os.environ', {'NAUTILUS_LLM_FALLBACK_MODELS': 'b, a, a2 ,a'}, clear=True):
            self.assertEqual(fallback_models('a'), ['a', 'b', 'a2'])

    def test_default_fallback_when_env_unset(self):
        with patch.dict('os.environ', {}, clear=True):
            chain = fallback_models('main')
        self.assertEqual(chain[0], 'main')
        self.assertGreaterEqual(len(chain), 2)

    def test_empty_primary_still_uses_chain(self):
        with patch.dict('os.environ', {'NAUTILUS_LLM_FALLBACK_MODELS': 'b'}, clear=True):
            self.assertEqual(fallback_models(''), ['b'])
            self.assertEqual(fallback_models(None), ['b'])


class ChatCompletionsFallbackTests(SimpleTestCase):
    MESSAGES = [{'role': 'user', 'content': 'тест'}]
    BASE = 'https://test/v1/'

    def test_http_404_falls_back_to_next_model(self):
        seen_models = []

        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode('utf-8'))
            seen_models.append(body['model'])
            if body['model'] == 'primary':
                raise _http_error(404, 'page not found')
            return _FakeResp(_ok_payload(body['model'], 'ответ'))

        with patch('apps.decision.llm_client.urllib.request.urlopen', side_effect=fake_urlopen):
            used = {}
            answer = chat_completions_with_fallback(
                self.BASE, 'key', ['primary', 'backup'], self.MESSAGES,
                used_model_out=used,
            )
        self.assertEqual(answer, 'ответ')
        self.assertEqual(seen_models, ['primary', 'backup'])
        self.assertEqual(used.get('model'), 'backup')

    def test_empty_content_falls_back_to_next_model(self):
        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode('utf-8'))
            if body['model'] == 'primary':
                return _FakeResp(_ok_payload(body['model'], ''))
            return _FakeResp(_ok_payload(body['model'], 'жить'))

        with patch('apps.decision.llm_client.urllib.request.urlopen', side_effect=fake_urlopen):
            answer = chat_completions_with_fallback(
                self.BASE, 'key', ['primary', 'backup'], self.MESSAGES,
            )
        self.assertEqual(answer, 'жить')

    def test_all_models_fail_raises_with_notes(self):
        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode('utf-8'))
            raise _http_error(404, 'page not found')

        with patch('apps.decision.llm_client.urllib.request.urlopen', side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                chat_completions_with_fallback(
                    self.BASE, 'key', ['primary', 'backup'], self.MESSAGES,
                )
        self.assertIn('primary', str(ctx.exception))
        self.assertIn('backup', str(ctx.exception))

    def test_usage_and_reasoning_captured(self):
        def fake_urlopen(req, timeout=None):
            payload = _ok_payload('primary', 'ответ')
            payload['choices'][0]['message']['reasoning_content'] = 'шаги'
            return _FakeResp(payload)

        with patch('apps.decision.llm_client.urllib.request.urlopen', side_effect=fake_urlopen):
            usage, used, reasoning = {}, {}, {}
            answer = chat_completions_with_fallback(
                self.BASE, 'key', ['primary'], self.MESSAGES,
                usage_out=usage, used_model_out=used, reasoning_out=reasoning,
            )
        self.assertEqual(answer, 'ответ')
        self.assertEqual(usage.get('tokens_in'), 11)
        self.assertEqual(usage.get('tokens_out'), 7)
        self.assertEqual(used.get('model'), 'primary')
        self.assertEqual(reasoning.get('reasoning'), 'шаги')

    def test_response_format_sent_when_given(self):
        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append(json.loads(req.data.decode('utf-8')))
            return _FakeResp(_ok_payload('primary', '{"a": 1}'))

        with patch('apps.decision.llm_client.urllib.request.urlopen', side_effect=fake_urlopen):
            chat_completions_with_fallback(
                self.BASE, 'key', ['primary'], self.MESSAGES,
                response_format={'type': 'json_object'},
            )
        self.assertEqual(captured[0].get('response_format'), {'type': 'json_object'})
