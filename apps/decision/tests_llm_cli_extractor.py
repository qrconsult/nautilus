"""Тесты CLI-провайдера советника в извлекателе событий и выбора объёма переразбора.

Советник может быть настроен на CLI-бэкенд (opencode/hermes), где нет API-ключа.
Раньше такой конфиг считался «не настроенным», и кнопка «Переразобрать LLM»
падала с ошибкой при полностью рабочем советнике.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.test.utils import tag

from apps.decision.event_extractor import (
    CLI_LLM_BACKENDS,
    LLM_BACKENDS,
    ExtractedClaimPayload,
    ExtractedEventPayload,
    LLMExtractorClient,
    _parse_json_payload,
)


class TolerantSchemaTests(SimpleTestCase):
    """Нестандартный ответ модели не должен выбрасывать всё событие.

    Живой случай: модель вернула claim_type='price_target' и
    horizon_hours=8760 — pydantic отклонил событие целиком, и оно ушло
    в правила. Поля со списком допустимых значений и числа теперь
    приводятся к ближайшему допустимому, а не отбрасываются.
    """

    def test_unknown_claim_type_falls_back(self):
        claim = ExtractedClaimPayload(asset='BTC', claim_type='price_target')
        self.assertEqual(claim.claim_type, 'direction_call')

    def test_claim_type_with_spaces_and_dashes_is_normalized(self):
        claim = ExtractedClaimPayload(asset='BTC', claim_type='Risk-Warning')
        self.assertEqual(claim.claim_type, 'risk_warning')

    def test_known_claim_type_is_preserved(self):
        claim = ExtractedClaimPayload(asset='ETH', claim_type='onchain_flow')
        self.assertEqual(claim.claim_type, 'onchain_flow')

    def test_horizon_hours_are_clamped_instead_of_rejected(self):
        # Год в часах: модель вправе так ответить, схема не должна падать.
        self.assertEqual(ExtractedClaimPayload(asset='BTC', horizon_hours=8760).horizon_hours, 2160)
        self.assertEqual(ExtractedClaimPayload(asset='BTC', horizon_hours=0).horizon_hours, 1)

    def test_confidence_is_clamped(self):
        self.assertEqual(ExtractedClaimPayload(asset='BTC', confidence=1.7).confidence, 1.0)
        self.assertEqual(ExtractedClaimPayload(asset='BTC', confidence=-2).confidence, 0.0)

    def test_unknown_topic_falls_back(self):
        self.assertEqual(ExtractedEventPayload(topic='bitcoin_news').topic, 'other')

    def test_unknown_horizon_tag_falls_back(self):
        self.assertEqual(ExtractedEventPayload(horizon_tag='long term').horizon_tag, 'swing')

    def test_event_numbers_are_clamped(self):
        event = ExtractedEventPayload(importance=9, sentiment_score=-4)
        self.assertEqual(event.importance, 5)
        self.assertEqual(event.sentiment_score, -1.0)

    def test_full_llm_answer_with_odd_values_is_accepted(self):
        event = ExtractedEventPayload(
            topic='macro',
            sentiment='bullish',
            importance='4',
            horizon_tag='medium-term',
            summary_ru='  Сжатый   пересказ  ',
            claims=[{'asset': 'btc', 'claim_type': 'price target', 'horizon_hours': '8760'}],
        )
        self.assertEqual(event.topic, 'other')
        self.assertEqual(event.sentiment, 'BULLISH')
        self.assertEqual(event.importance, 4)
        self.assertEqual(event.horizon_tag, 'swing')
        self.assertEqual(event.claims[0].asset, 'BTC')
        self.assertEqual(event.claims[0].claim_type, 'direction_call')
        self.assertEqual(event.claims[0].horizon_hours, 2160)


class CliBackendConfigTests(SimpleTestCase):
    def test_cli_backends_are_supported(self):
        self.assertIn('opencode_cli', LLM_BACKENDS)
        self.assertIn('hermes_cli', LLM_BACKENDS)
        self.assertIn('agy_cli', LLM_BACKENDS)
        self.assertEqual(set(CLI_LLM_BACKENDS), {'opencode_cli', 'hermes_cli', 'agy_cli'})

    def test_opencode_cli_config_is_enabled_without_api_key(self):
        advisor_cfg = {
            'backend': 'opencode_cli',
            'model': 'opencode/nemotron-3.5-lightning-free',
            'base_url': '',
            'api_key': '',
        }
        env = {'NAUTILUS_LLM_EXTRACTOR_BACKEND': ''}
        with patch.dict('os.environ', env, clear=False), patch(
            'apps.decision.advisor.NautilusAdvisorService.get_config',
            return_value=advisor_cfg,
        ):
            cfg = LLMExtractorClient.resolve_runtime_config(force_llm=True)
        self.assertTrue(cfg['enabled'])
        self.assertEqual(cfg['backend'], 'opencode_cli')
        self.assertEqual(cfg['model'], 'opencode/nemotron-3.5-lightning-free')
        self.assertTrue(cfg.get('cli'))
        self.assertEqual(cfg['reason'], 'cli_configured')

    def test_status_summary_reports_llm_mode_for_cli(self):
        advisor_cfg = {
            'backend': 'opencode_cli',
            'model': 'opencode/nemotron-3.5-lightning-free',
            'base_url': '',
            'api_key': '',
        }
        with patch.dict('os.environ', {'NAUTILUS_LLM_EXTRACTOR_BACKEND': ''}, clear=False), patch(
            'apps.decision.advisor.NautilusAdvisorService.get_config',
            return_value=advisor_cfg,
        ):
            status = LLMExtractorClient.status_summary()
        self.assertEqual(status['mode'], 'llm')
        self.assertIn('nemotron', status['label'])

    def test_unknown_backend_stays_disabled(self):
        with patch.dict('os.environ', {'NAUTILUS_LLM_EXTRACTOR_BACKEND': ''}, clear=False), patch(
            'apps.decision.advisor.NautilusAdvisorService.get_config',
            return_value={'backend': 'mystery', 'model': 'x', 'base_url': '', 'api_key': ''},
        ):
            cfg = LLMExtractorClient.resolve_runtime_config(force_llm=True)
        self.assertFalse(cfg['enabled'])
        self.assertEqual(cfg['reason'], 'unsupported_backend:mystery')


class CliCallRoutingTests(SimpleTestCase):
    def test_opencode_route_passes_json_instruction(self):
        cfg = {'backend': 'opencode_cli', 'model': 'opencode/x', 'cli': True}
        with patch('apps.decision.advisor._call_opencode_cli', return_value='{"ok": true}') as fake:
            out = LLMExtractorClient._call_cli(cfg, 'текст события')
        self.assertEqual(out, '{"ok": true}')
        args, kwargs = fake.call_args
        self.assertIn('текст события', args[0])
        self.assertEqual(kwargs['model'], 'opencode/x')
        self.assertIn('JSON', kwargs['instruction'])

    def test_hermes_route_uses_hermes_cli(self):
        cfg = {'backend': 'hermes_cli', 'model': 'hermes/x', 'cli': True}
        with patch('apps.decision.advisor._call_hermes_cli', return_value='{"ok": true}') as fake:
            out = LLMExtractorClient._call_cli(cfg, 'текст')
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(fake.call_args.kwargs['model'], 'hermes/x')

    def test_agy_route_uses_agy_cli(self):
        cfg = {'backend': 'agy_cli', 'model': 'gemini-4-neon-high', 'cli': True}
        with patch('apps.decision.advisor._call_agy_cli', return_value='{"ok": true}') as fake:
            out = LLMExtractorClient._call_cli(cfg, 'текст события')
        self.assertEqual(out, '{"ok": true}')
        args, kwargs = fake.call_args
        self.assertIn('текст события', args[0])
        self.assertIn('JSON', args[0])
        self.assertEqual(kwargs['model'], 'gemini-4-neon-high')


class JsonPayloadParsingTests(SimpleTestCase):
    def test_plain_json(self):
        self.assertEqual(_parse_json_payload('{"a": 1}'), {'a': 1})

    def test_fenced_json(self):
        raw = '```json\n{"a": 1, "b": "тест"}\n```'
        self.assertEqual(_parse_json_payload(raw), {'a': 1, 'b': 'тест'})

    def test_json_after_reasoning_text(self):
        raw = 'Думаю, что ответ такой:\n{"topic": "macro_rates", "importance": 3}\nГотово.'
        parsed = _parse_json_payload(raw)
        self.assertEqual(parsed['topic'], 'macro_rates')
        self.assertEqual(parsed['importance'], 3)

    def test_missing_json_raises(self):
        with self.assertRaises(ValueError):
            _parse_json_payload('никакого JSON здесь нет')


class LlmErrorMessageTests(SimpleTestCase):
    """Ошибки провайдера должны объясняться пользователю по-русски."""

    def test_free_limit_message_is_humanized(self):
        from apps.decision.pipeline import _humanize_llm_error

        raw = 'LLM extraction failed (opencode_cli): Error: Free usage limit reached. Connect a provider.'
        msg = _humanize_llm_error(raw)
        self.assertIn('лимит бесплатной модели', msg)
        self.assertNotIn('opencode_cli', msg)

    def test_unknown_model_message_is_humanized(self):
        from apps.decision.pipeline import _humanize_llm_error

        msg = _humanize_llm_error("Model 'qwen3.8-flash-free' is not supported or not configured")
        self.assertIn('модель недоступна', msg)

    def test_unknown_error_kept_short(self):
        from apps.decision.pipeline import _humanize_llm_error

        msg = _humanize_llm_error('x' * 900)
        self.assertLessEqual(len(msg), 300)


class FatalLlmErrorTests(TestCase):
    """Сбой провайдера должен останавливать переразбор сразу, а не для каждого события."""

    def test_fatal_markers_recognized(self):
        from apps.decision.event_extractor import _is_fatal_llm_error

        for text in (
            'Error: Free usage limit reached.',
            'quota exceeded',
            'Insufficient balance',
            'invalid api key',
            "Model 'x' is not supported or not configured",
        ):
            self.assertTrue(_is_fatal_llm_error(text), text)

    def test_transient_error_not_fatal(self):
        from apps.decision.event_extractor import _is_fatal_llm_error

        self.assertFalse(_is_fatal_llm_error('request timed out'))
        self.assertFalse(_is_fatal_llm_error('JSON parse error'))

    @tag('network')
    def test_extraction_stops_after_first_provider_error(self):
        """Без остановки код пробовал бы LLM для каждого события (часы работы)."""
        from apps.decision.event_extractor import EventExtractionService

        docs = [
            {
                'id': f'file:youtube/A/2026112{i}_[v{i}]_T{i}.txt',
                'source': 'youtube:A', 'source_id': 'youtube_A', 'video_id': f'v{i}',
                'category': 'influencer', 'title': f'Video {i}',
                'published_at': f'2026-11-2{i}T00:00:00+00:00',
                'date_precision': 'exact', 'url': '', 'text': f'текст {i}',
            }
            for i in range(1, 6)
        ]
        calls = {'n': 0}

        def boom(**kwargs):
            calls['n'] += 1
            raise RuntimeError('Error: Free usage limit reached.')

        cfg = {'enabled': True, 'backend': 'opencode_cli', 'model': 'x', 'cli': True}
        with patch(
            'apps.decision.rag.KnowledgeRAGService.list_documents', return_value=docs,
        ), patch.object(
            LLMExtractorClient, 'resolve_runtime_config', return_value=cfg,
        ), patch.object(
            LLMExtractorClient, 'extract', side_effect=boom,
        ):
            res = EventExtractionService.extract_pending(
                source_kinds=('youtube', 'rss'),
                use_llm=True,
                upgrade_to_llm=True,
                batch_size=50,
            )

        # Одна попытка на всю задачу, а не пять.
        self.assertEqual(calls['n'], 1)
        self.assertEqual(res['llm_attempts'], 1)
        self.assertEqual(res['llm_used'], 0)
        self.assertIn('Free usage limit', res['fatal_llm_error'])


class SelectionFilterTests(TestCase):
    """Фильтры объёма: конкретные события, источник и период публикации."""

    def _docs(self):
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        return [
            {
                'id': 'file:youtube/A/20261127_[aaa]_Old.txt',
                'source': 'youtube:A', 'source_id': 'youtube_A', 'video_id': 'aaa',
                'category': 'influencer', 'title': 'Old video',
                'published_at': (now - timedelta(days=40)).isoformat(),
                'date_precision': 'exact', 'url': '', 'text': 'текст A',
            },
            {
                'id': 'file:youtube/A/20261128_[bbb]_New.txt',
                'source': 'youtube:A', 'source_id': 'youtube_A', 'video_id': 'bbb',
                'category': 'influencer', 'title': 'New video',
                'published_at': now.isoformat(),
                'date_precision': 'exact', 'url': '', 'text': 'текст B',
            },
            {
                'id': 'news:rss_x:0',
                'source': 'CoinDesk', 'source_id': 'rss_x', 'category': 'news',
                'title': 'RSS item', 'published_at': now.isoformat(),
                'date_precision': 'exact', 'url': 'https://example.com/1',
                'text': 'новость',
            },
        ]

    def _run(self, **kwargs):
        from apps.decision.event_extractor import EventExtractionService

        with patch(
            'apps.decision.rag.KnowledgeRAGService.list_documents',
            return_value=self._docs(),
        ), patch.object(
            LLMExtractorClient, 'resolve_runtime_config',
            return_value={'enabled': False, 'backend': 'rules', 'model': ''},
        ):
            return EventExtractionService.extract_pending(
                source_kinds=('youtube', 'rss'),
                use_llm=False,
                **kwargs,
            )

    def test_period_filter_limits_documents(self):
        res = self._run(since=datetime(2026, 11, 20, tzinfo=timezone.utc))
        # Старое видео (40 дней назад) отфильтровано, остались новое видео и RSS.
        self.assertEqual(res['processed'], 2)

    def test_source_filter_limits_documents(self):
        res = self._run(source_ids=['youtube_A'])
        self.assertEqual(res['processed'], 2)

    def test_external_keys_pick_single_event(self):
        res = self._run(external_keys=['yt:bbb'])
        self.assertEqual(res['processed'], 1)
