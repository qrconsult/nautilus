from unittest.mock import patch

from django.test import SimpleTestCase

from apps.decision import advisor


class AdvisorReasoningWrapperTests(SimpleTestCase):
    def test_reasoning_from_provider_field_is_split_from_visible_answer(self):
        def fake_client(base_url, api_key, models, messages, **kwargs):
            kwargs['used_model_out'].update({'model': 'backup-model'})
            kwargs['reasoning_out'].update({'reasoning': 'Цепочка рассуждений модели'})
            return 'Итоговый ответ на русском'

        with patch('apps.decision.llm_client.chat_completions_with_fallback', side_effect=fake_client):
            used, reasoning_out = {}, {}
            raw = advisor._call_openai_compat(
                'https://test/v1', 'key', 'primary-model',
                [{'role': 'user', 'content': 'вопрос'}],
                used_model_out=used, reasoning_out=reasoning_out,
            )

        self.assertEqual(used['model'], 'backup-model')
        reasoning, answer = advisor._extract_reasoning_and_answer(raw)
        self.assertEqual(reasoning, 'Цепочка рассуждений модели')
        self.assertEqual(answer, 'Итоговый ответ на русском')
