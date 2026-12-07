import json
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import AdvisorCredential, KnowledgeChunk
from apps.decision.rag import KnowledgeRAGService, _freshness_weight
from apps.decision.sources import parse_rss_or_atom
from apps.decision.vector_store import (
    EmbeddingProvider,
    GoogleEmbeddingProvider,
    NoopEmbeddingProvider,
    OpenAICompatEmbeddingProvider,
    SQLiteVectorStore,
    chunk_text,
    cosine_similarity,
    get_embedding_provider,
    index_rag_documents,
    pack_embedding,
    parse_doc_datetime,
    unpack_embedding,
)
from apps.market_data.models import GeopoliticalEvent


class DeterministicMockEmbeddingProvider(EmbeddingProvider):
    """Deterministic offline embedding provider mapping semantic topics to orthogonal axes."""

    model_name = 'mock-semantic-v1'

    TOPIC_KEYWORDS = {
        0: ('rate', 'fed', 'ставка', 'фрс', 'центральный', 'инфляция', 'inflation', 'monetary'),
        1: ('war', 'conflict', 'sanctions', 'война', 'конфликт', 'санкции', 'geopolit', 'iran'),
        2: ('bitcoin', 'btc', 'halving', 'биткоин', 'крипто', 'etf', 'funding'),
        3: ('liquidity', 'm2', 'tvl', 'ликвидность', 'денежная', 'supply'),
    }

    def __init__(self):
        self.calls: list[list[str]] = []
        self.input_types: list[str | None] = []

    def embed(self, texts: list[str], input_type: str | None = None) -> list[list[float]] | None:
        self.calls.append(list(texts))
        self.input_types.append(input_type)
        vectors: list[list[float]] = []
        for text in texts:
            lower = (text or '').lower()
            vec = [0.0] * len(self.TOPIC_KEYWORDS)
            for axis, keywords in self.TOPIC_KEYWORDS.items():
                for kw in keywords:
                    if kw in lower:
                        vec[axis] += 1.0
            if all(v == 0.0 for v in vec):
                vec[0] = 0.01
            vectors.append(vec)
        return vectors


class FailingEmbeddingProvider(EmbeddingProvider):
    """Embedding provider that simulates a network / API outage."""

    model_name = 'mock-failing-v1'

    def embed(self, texts: list[str], input_type: str | None = None) -> list[list[float]] | None:
        raise RuntimeError('Simulated embedding API timeout')


class NoneReturningEmbeddingProvider(EmbeddingProvider):
    """Embedding provider that returns None on transient failure."""

    model_name = 'mock-semantic-v1'

    def embed(self, texts: list[str], input_type: str | None = None) -> list[list[float]] | None:
        return None


class WrongLengthEmbeddingProvider(EmbeddingProvider):
    """Embedding provider that returns a mismatched vector count."""

    model_name = 'mock-semantic-v1'

    def embed(self, texts: list[str], input_type: str | None = None) -> list[list[float]] | None:
        return [[1.0, 0.0, 0.0, 0.0]] * (len(texts) + 1)


class VectorStoreUtilsTests(TestCase):
    def test_pack_unpack_and_cosine_similarity(self):
        vec = [0.5, -1.25, 3.0, 0.0]
        blob = pack_embedding(vec)
        unpacked = unpack_embedding(blob)
        self.assertEqual(len(unpacked), len(vec))
        for a, b in zip(vec, unpacked):
            self.assertAlmostEqual(a, b, places=5)

        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0, places=5)
        self.assertAlmostEqual(cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0, places=5)
        self.assertEqual(cosine_similarity([], []), 0.0)

    def test_chunk_text_respects_max_chars_and_overlap(self):
        text = ' '.join(f'word{i}' for i in range(400))
        chunks = chunk_text(text, max_chars=200, overlap=40)
        self.assertGreater(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(ch), 200)

    def test_get_embedding_provider_and_vector_store_env_routing(self):
        from apps.decision.vector_store import (
            GoogleEmbeddingProvider,
            OpenAICompatEmbeddingProvider,
            OpenAIEmbeddingProvider,
            get_embedding_provider,
            get_vector_store,
        )

        with patch.dict('os.environ', {}, clear=True):
            self.assertIsInstance(get_embedding_provider(), NoopEmbeddingProvider)
            self.assertIsInstance(get_vector_store(), SQLiteVectorStore)

        with patch.dict('os.environ', {'NAUTILUS_EMBEDDING_BACKEND': 'openai'}, clear=True):
            # Missing API key falls back to NoopEmbeddingProvider
            self.assertIsInstance(get_embedding_provider(), NoopEmbeddingProvider)

        with patch.dict(
            'os.environ',
            {'NAUTILUS_EMBEDDING_BACKEND': 'openai', 'NAUTILUS_EMBEDDING_API_KEY': 'sk-test'},
            clear=True,
        ):
            prov = get_embedding_provider()
            self.assertIsInstance(prov, OpenAIEmbeddingProvider)

        with patch.dict(
            'os.environ',
            {'NAUTILUS_EMBEDDING_BACKEND': 'google', 'GEMINI_API_KEY': 'gm-test'},
            clear=True,
        ):
            prov = get_embedding_provider()
            self.assertIsInstance(prov, GoogleEmbeddingProvider)

        with patch.dict('os.environ', {'NAUTILUS_EMBEDDING_BACKEND': 'openai_compat'}, clear=True):
            prov = get_embedding_provider()
            self.assertIsInstance(prov, OpenAICompatEmbeddingProvider)

    def test_sync_fundamentals_reindex_rag_flag(self):
        from io import StringIO
        from django.core.management import call_command

        out = StringIO()
        with (
            patch(
                'apps.market_data.fundamentals_ingestion.FundamentalIngestionService.sync_all',
                return_value={'results': {}, 'errors': {}, 'total_count': 0},
            ),
            patch(
                'apps.decision.vector_store.index_rag_documents',
                return_value={'docs': 1, 'chunks_indexed': 1, 'chunks_skipped': 0, 'embedding_model': 'none', 'error': None},
            ) as mock_idx,
        ):
            call_command('sync_fundamentals', '--reindex-rag', stdout=out)
        mock_idx.assert_called_once()
        self.assertIn('rag: reindexed', out.getvalue())


class HybridVectorRAGTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.provider = DeterministicMockEmbeddingProvider()
        self.store = SQLiteVectorStore()

    def test_semantic_search_finds_cross_lingual_match_without_keyword_overlap(self):
        KnowledgeRAGService.add_note(
            title='ФРС и инфляция',
            body='Центральный банк сохраняет жёсткую ставку из-за высокой инфляции.',
            category='macro',
        )
        index_rag_documents(provider=self.provider, store=self.store)

        # English query has zero lexical overlap with the Russian note
        res = KnowledgeRAGService.search(
            'Fed monetary policy rate outlook',
            limit=5,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles = [r['title'] for r in res['results']]
        self.assertIn('ФРС и инфляция', titles)

    def test_hybrid_rrf_combines_keyword_and_vector_ranks(self):
        # Doc A: matches BOTH keyword ("funding") and vector (bitcoin/funding axis)
        KnowledgeRAGService.add_note(
            title='BTC Funding Carry',
            body='Bitcoin funding rate spike signals crowded longs.',
            category='macro',
        )
        # Doc B: matches keyword ("funding") weakly without crypto axis? Wait: "funding" is in axis 2,
        # so use a separate keyword "carry" that is NOT in TOPIC_KEYWORDS.
        KnowledgeRAGService.add_note(
            title='Pure Keyword Carry Note',
            body='Carry trade mechanics explained in detail with carry examples.',
            category='macro',
        )
        # Doc C: matches ONLY vector (Russian bitcoin note, no English "carry" or "bitcoin" keyword)
        KnowledgeRAGService.add_note(
            title='Биткоин обзор',
            body='Крипто рынок и биткоин готовятся к движению.',
            category='macro',
        )
        # Add a doc that matches BOTH "carry" (keyword) and "bitcoin" (vector)
        KnowledgeRAGService.add_note(
            title='Hybrid Winner',
            body='Bitcoin carry trade strategy with positive yield.',
            category='macro',
        )
        index_rag_documents(provider=self.provider, store=self.store)

        res = KnowledgeRAGService.search(
            'bitcoin carry',
            limit=5,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        self.assertGreaterEqual(len(res['results']), 3)
        # Hybrid Winner matches both keyword ("bitcoin" + "carry") and vector (axis 2)
        top_titles = [r['title'] for r in res['results'][:2]]
        self.assertIn('Hybrid Winner', top_titles)
        # Cross-lingual vector-only doc should also be surfaced
        all_titles = [r['title'] for r in res['results']]
        self.assertIn('Биткоин обзор', all_titles)

    def test_search_as_of_filters_out_future_documents_and_chunks(self):
        GeopoliticalEvent.objects.create(
            external_id='geo-past-1',
            source='gdelt',
            event_date=date(2025, 3, 10),
            published_at=datetime(2025, 3, 10, 10, 0, tzinfo=timezone.utc),
            region='middle_east',
            topic='conflict',
            title='Past Sanctions Escalation',
            summary='Sanctions conflict tensions rise in March 2025.',
        )
        GeopoliticalEvent.objects.create(
            external_id='geo-future-1',
            source='gdelt',
            event_date=date(2025, 6, 20),
            published_at=datetime(2025, 6, 20, 15, 0, tzinfo=timezone.utc),
            region='middle_east',
            topic='conflict',
            title='Future Sanctions Shock',
            summary='Major war and sanctions conflict erupts in June 2025.',
        )
        index_rag_documents(provider=self.provider, store=self.store)

        as_of = datetime(2025, 4, 1, 0, 0, tzinfo=timezone.utc)
        res = KnowledgeRAGService.search(
            'sanctions conflict',
            limit=10,
            as_of=as_of,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles = [r['title'] for r in res['results']]
        self.assertIn('Past Sanctions Escalation', titles)
        self.assertNotIn('Future Sanctions Shock', titles)

        # Also verify direct vector_store.search_similar enforces as_of
        q_vec = self.provider.embed(['sanctions conflict'])[0]
        vec_hits = self.store.search_similar(q_vec, limit=10, as_of=as_of)
        vec_titles = [h['title'] for h in vec_hits]
        self.assertIn('Past Sanctions Escalation', vec_titles)
        self.assertNotIn('Future Sanctions Shock', vec_titles)

        # Verify _freshness_weight uses ref_date=as_of
        fw_past = _freshness_weight('2025-03-10', ref_date=as_of)
        self.assertGreater(fw_past, 0.9)

    def test_embedding_provider_error_falls_back_to_keyword_search(self):
        KnowledgeRAGService.add_note(
            title='Fallback Liquidity Note',
            body='Global M2 liquidity expansion supports risk assets.',
            category='macro',
        )
        failing = FailingEmbeddingProvider()

        # Indexing with failing provider must not raise
        idx_res = index_rag_documents(provider=failing, store=self.store)
        self.assertIsNotNone(idx_res['error'])

        # Search with failing provider must silently fall back to keyword results
        res = KnowledgeRAGService.search(
            'M2 liquidity',
            limit=5,
            embedding_provider=failing,
            vector_store=self.store,
        )
        self.assertEqual(len(res['results']), 1)
        self.assertEqual(res['results'][0]['title'], 'Fallback Liquidity Note')

        # NoopEmbeddingProvider also works cleanly in keyword mode
        res_noop = KnowledgeRAGService.search(
            'M2 liquidity',
            limit=5,
            embedding_provider=NoopEmbeddingProvider(),
            vector_store=self.store,
        )
        self.assertEqual(len(res_noop['results']), 1)

    def test_index_rag_documents_skips_unchanged_content_hash(self):
        KnowledgeRAGService.add_note(
            title='Stable Thesis',
            body='Bitcoin ETF inflows remain strong.',
            category='macro',
        )
        first = index_rag_documents(provider=self.provider, store=self.store)
        self.assertEqual(first['chunks_indexed'], 1)
        self.assertEqual(first['chunks_skipped'], 0)
        calls_after_first = len(self.provider.calls)

        second = index_rag_documents(provider=self.provider, store=self.store)
        self.assertEqual(second['chunks_indexed'], 0)
        self.assertEqual(second['chunks_skipped'], 1)
        self.assertEqual(len(self.provider.calls), calls_after_first)

        # force=True re-indexes even if hash unchanged
        forced = index_rag_documents(provider=self.provider, store=self.store, force=True)
        self.assertEqual(forced['chunks_indexed'], 1)
        self.assertGreater(len(self.provider.calls), calls_after_first)

    def test_vector_search_respects_per_user_isolation(self):
        user1 = User.objects.create_user('vec_user_1', password='pw')
        user2 = User.objects.create_user('vec_user_2', password='pw')
        gs = SystemGlobalSettings.get_settings()
        gs.rag_per_user = True
        gs.save(update_fields=['rag_per_user'])

        KnowledgeRAGService.add_note(
            title='User1 Private Fed Note',
            body='Центральный банк и ставка ФРС — личная заметка пользователя 1.',
            category='macro',
            user_id=user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Private Fed Note',
            body='Центральный банк и инфляция — личная заметка пользователя 2.',
            category='macro',
            user_id=user2.id,
        )

        # Index for all users (user=None indexes all notes with their respective user_id)
        index_rag_documents(user=None, provider=self.provider, store=self.store)
        self.assertEqual(KnowledgeChunk.objects.count(), 2)

        # Cross-lingual search by user1 must see ONLY user1's private note
        res1 = KnowledgeRAGService.search(
            'Fed rate monetary policy',
            limit=10,
            user=user1,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles1 = [r['title'] for r in res1['results']]
        self.assertIn('User1 Private Fed Note', titles1)
        self.assertNotIn('User2 Private Fed Note', titles1)

        # Cross-lingual search by user2 must see ONLY user2's private note
        res2 = KnowledgeRAGService.search(
            'Fed rate monetary policy',
            limit=10,
            user=user2,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles2 = [r['title'] for r in res2['results']]
        self.assertIn('User2 Private Fed Note', titles2)
        self.assertNotIn('User1 Private Fed Note', titles2)

    def test_list_documents_and_search_as_of_not_truncated_by_500_newer_geo_events(self):
        GeopoliticalEvent.objects.create(
            external_id='geo-old-2024',
            source='gdelt',
            event_date=date(2024, 1, 15),
            published_at=datetime(2024, 1, 15, 12, 0, tzinfo=timezone.utc),
            region='middle_east',
            topic='energy',
            title='Historical Oil Embargo 2024',
            summary='Shipping disruption in January 2024.',
        )
        newer_events = [
            GeopoliticalEvent(
                external_id=f'geo-new-{i}',
                source='gdelt',
                event_date=date(2026, 1, 10),
                published_at=datetime(2026, 1, 10, 0, 0, tzinfo=timezone.utc),
                region='global',
                topic='other',
                title=f'Newer Event {i}',
                summary='Routine update.',
            )
            for i in range(505)
        ]
        GeopoliticalEvent.objects.bulk_create(newer_events)

        cutoff = datetime(2024, 6, 1, 0, 0, tzinfo=timezone.utc)
        docs = KnowledgeRAGService.list_documents(as_of=cutoff)
        doc_titles = [d['title'] for d in docs]
        self.assertIn('Historical Oil Embargo 2024', doc_titles)
        self.assertFalse(any(t.startswith('Newer Event ') for t in doc_titles))

        res = KnowledgeRAGService.search(
            'Historical Oil Embargo',
            limit=5,
            as_of=cutoff,
            embedding_provider=NoopEmbeddingProvider(),
        )
        self.assertEqual([r['title'] for r in res['results']], ['Historical Oil Embargo 2024'])

    def test_force_reindex_embedding_failure_preserves_existing_embeddings(self):
        KnowledgeRAGService.add_note(
            title='Resilient Vector Note',
            body='Bitcoin ETF inflows and liquidity.',
            category='macro',
        )
        first = index_rag_documents(provider=self.provider, store=self.store)
        self.assertEqual(first['chunks_indexed'], 1)
        chunk_before = KnowledgeChunk.objects.get()
        original_blob = bytes(chunk_before.embedding_blob)
        self.assertTrue(len(original_blob) > 0)
        self.assertEqual(chunk_before.embedding_model, 'mock-semantic-v1')

        # 1) Provider exception during force=True reindex
        err_res = index_rag_documents(force=True, provider=FailingEmbeddingProvider(), store=self.store)
        self.assertIsNotNone(err_res['error'])
        self.assertEqual(err_res['chunks_indexed'], 0)
        chunk_after_exc = KnowledgeChunk.objects.get()
        self.assertEqual(bytes(chunk_after_exc.embedding_blob), original_blob)
        self.assertEqual(chunk_after_exc.embedding_model, 'mock-semantic-v1')

        # 2) Provider returning None during force=True reindex
        none_res = index_rag_documents(force=True, provider=NoneReturningEmbeddingProvider(), store=self.store)
        self.assertIsNotNone(none_res['error'])
        self.assertEqual(none_res['chunks_indexed'], 0)
        chunk_after_none = KnowledgeChunk.objects.get()
        self.assertEqual(bytes(chunk_after_none.embedding_blob), original_blob)
        self.assertEqual(chunk_after_none.embedding_model, 'mock-semantic-v1')

    def test_embedding_length_mismatch_treated_as_failure_and_preserves_existing(self):
        KnowledgeRAGService.add_note(
            title='Length Mismatch Guard',
            body='Fed monetary policy rate outlook.',
            category='macro',
        )
        index_rag_documents(provider=self.provider, store=self.store)
        chunk_before = KnowledgeChunk.objects.get()
        original_blob = bytes(chunk_before.embedding_blob)

        mismatch_res = index_rag_documents(
            force=True,
            provider=WrongLengthEmbeddingProvider(),
            store=self.store,
        )
        self.assertIsNotNone(mismatch_res['error'])
        self.assertEqual(mismatch_res['chunks_indexed'], 0)
        chunk_after = KnowledgeChunk.objects.get()
        self.assertEqual(bytes(chunk_after.embedding_blob), original_blob)
        self.assertEqual(chunk_after.embedding_model, 'mock-semantic-v1')

    def test_rss_rfc2822_and_undated_docs_filtered_under_as_of(self):
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>MacroFeed</title>
        <item>
          <title>Past Fed Rate Signal</title>
          <link>https://example.test/past-fed</link>
          <description>Central bank keeps rate steady in early 2025.</description>
          <pubDate>Thu, 13 Mar 2025 09:00:00 +0300</pubDate>
        </item>
        <item>
          <title>Future Fed Rate Shock</title>
          <link>https://example.test/future-fed</link>
          <description>Emergency rate hike later in 2025.</description>
          <pubDate>Fri, 20 Jun 2025 18:00:00 -0500</pubDate>
        </item>
        </channel></rss>"""
        parsed_items = parse_rss_or_atom(rss_xml, 'MacroFeed')
        self.assertEqual(parsed_items[0]['published'], 'Thu, 13 Mar 2025 09:00:00 +0300')
        self.assertEqual(parsed_items[1]['published'], 'Fri, 20 Jun 2025 18:00:00 -0500')
        self.assertEqual(
            parse_doc_datetime(parsed_items[0]['published']),
            datetime(2025, 3, 13, 6, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parse_doc_datetime('Thu, 13 Mar 2025 09:00:00 -0000'),
            datetime(2025, 3, 13, 9, 0, tzinfo=timezone.utc),
        )

        news_dir = self.root / 'news'
        news_dir.mkdir(parents=True, exist_ok=True)
        (news_dir / 'rss_macro.json').write_text(
            json.dumps({'source_name': 'MacroFeed', 'items': parsed_items}),
            encoding='utf-8',
        )
        knowledge_dir = self.root / 'knowledge'
        knowledge_dir.mkdir(parents=True, exist_ok=True)
        (knowledge_dir / 'undated_fed_memo.txt').write_text(
            'Undated Fed monetary rate playbook.', encoding='utf-8',
        )

        index_rag_documents(provider=self.provider, store=self.store)

        as_of = datetime(2025, 4, 1, 0, 0, tzinfo=timezone.utc)
        res = KnowledgeRAGService.search(
            'Fed rate',
            limit=10,
            as_of=as_of,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles = [r['title'] for r in res['results']]
        self.assertIn('Past Fed Rate Signal', titles)
        self.assertNotIn('Future Fed Rate Shock', titles)
        self.assertNotIn('undated_fed_memo', titles)

        # Empty query with as_of must also exclude undated and future docs
        empty_res = KnowledgeRAGService.search('', limit=10, as_of=as_of)
        empty_titles = [r['title'] for r in empty_res['results']]
        self.assertIn('Past Fed Rate Signal', empty_titles)
        self.assertNotIn('Future Fed Rate Shock', empty_titles)
        self.assertNotIn('undated_fed_memo', empty_titles)

        # Direct vector search must exclude NULL published_at chunks under as_of
        q_vec = self.provider.embed(['Fed rate'])[0]
        vec_hits = self.store.search_similar(q_vec, limit=10, as_of=as_of)
        vec_titles = [h['title'] for h in vec_hits]
        self.assertIn('Past Fed Rate Signal', vec_titles)
        self.assertNotIn('Future Fed Rate Shock', vec_titles)
        self.assertNotIn('undated_fed_memo', vec_titles)

        # Without as_of, undated docs remain searchable
        res_unbounded = KnowledgeRAGService.search(
            'Fed rate',
            limit=10,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        self.assertIn('undated_fed_memo', [r['title'] for r in res_unbounded['results']])

    def test_deleted_note_disappears_from_vector_and_hybrid_search(self):
        note_del = KnowledgeRAGService.add_note(
            title='Obsolete Fed Pivot Thesis',
            body='ФРС и инфляция — устаревший тезис к удалению.',
            category='macro',
        )
        note_keep = KnowledgeRAGService.add_note(
            title='Active Fed Outlook',
            body='ФРС сохраняет ставку стабильной.',
            category='macro',
        )
        index_rag_documents(provider=self.provider, store=self.store)
        self.assertEqual(KnowledgeChunk.objects.filter(doc_id=f"note:{note_del['id']}").count(), 1)

        deleted = KnowledgeRAGService.delete_note(note_del['id'])
        self.assertTrue(deleted)
        self.assertEqual(KnowledgeChunk.objects.filter(doc_id=f"note:{note_del['id']}").count(), 0)

        res = KnowledgeRAGService.search(
            'Fed rate monetary policy',
            limit=10,
            embedding_provider=self.provider,
            vector_store=self.store,
        )
        titles = [r['title'] for r in res['results']]
        self.assertNotIn('Obsolete Fed Pivot Thesis', titles)
        self.assertIn('Active Fed Outlook', titles)

    def test_index_rag_documents_prunes_vanished_rss_files_and_respects_user_and_geo(self):
        user1 = User.objects.create_user('prune_u1', password='pw')
        user2 = User.objects.create_user('prune_u2', password='pw')
        gs = SystemGlobalSettings.get_settings()
        gs.rag_per_user = True
        gs.save(update_fields=['rag_per_user'])

        n1 = KnowledgeRAGService.add_note(
            title='User1 Temp Note', body='Fed rate note 1.', user_id=user1.id,
        )
        n2 = KnowledgeRAGService.add_note(
            title='User2 Keep Note', body='Fed rate note 2.', user_id=user2.id,
        )
        news_dir = self.root / 'news'
        news_dir.mkdir(parents=True, exist_ok=True)
        news_file = news_dir / 'rss_test.json'
        news_file.write_text(
            json.dumps({
                'source_name': 'TestRSS',
                'items': [
                    {'title': 'Item Zero', 'summary': 'Fed rate item 0', 'published': '2026-03-01'},
                    {'title': 'Item Vanished', 'summary': 'Fed rate item 1', 'published': '2026-03-02'},
                ],
            }),
            encoding='utf-8',
        )
        k_dir = self.root / 'knowledge'
        k_dir.mkdir(parents=True, exist_ok=True)
        temp_file = k_dir / '20260301_abc123_TempFile.txt'
        temp_file.write_text('Bitcoin halving memo.', encoding='utf-8')

        index_rag_documents(user=None, provider=self.provider, store=self.store)
        KnowledgeChunk.objects.create(
            doc_id='geo:999999',
            chunk_index=0,
            source='gdelt',
            category='geopolitics',
            title='Archived Geo Event',
            text='Older geopolitical event beyond 500 cap.',
            published_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
            content_hash='c' * 64,
            embedding_model=self.provider.model_name,
            embedding_dim=4,
            embedding_blob=pack_embedding([0.0, 1.0, 0.0, 0.0]),
        )

        # Simulate vanished RSS item #1, deleted file, and deleted note for user1 in notes.json
        news_file.write_text(
            json.dumps({
                'source_name': 'TestRSS',
                'items': [
                    {'title': 'Item Zero', 'summary': 'Fed rate item 0', 'published': '2026-03-01'},
                ],
            }),
            encoding='utf-8',
        )
        temp_file.unlink()
        notes_path = self.root / 'knowledge' / 'notes.json'
        kept_notes = [n for n in json.loads(notes_path.read_text(encoding='utf-8')) if n['id'] != n1['id']]
        notes_path.write_text(json.dumps(kept_notes), encoding='utf-8')

        index_rag_documents(user=user1, provider=self.provider, store=self.store)

        self.assertFalse(KnowledgeChunk.objects.filter(doc_id=f"note:{n1['id']}").exists())
        self.assertFalse(KnowledgeChunk.objects.filter(doc_id='news:rss_test:1').exists())
        self.assertFalse(KnowledgeChunk.objects.filter(doc_id='file:knowledge/20260301_abc123_TempFile.txt').exists())
        # User2's isolated note and historical geo: chunks must NOT be pruned
        self.assertTrue(KnowledgeChunk.objects.filter(doc_id=f"note:{n2['id']}").exists())
        self.assertTrue(KnowledgeChunk.objects.filter(doc_id='geo:999999').exists())

    def test_openai_compat_does_not_leak_openai_key_or_advisor_credential(self):
        AdvisorCredential.set_key('sk-advisor-do-not-leak')
        with patch.dict(
            'os.environ',
            {
                'NAUTILUS_EMBEDDING_BACKEND': 'openai_compat',
                'NAUTILUS_EMBEDDING_BASE_URL': 'http://localhost:11434/v1',
                'OPENAI_API_KEY': 'sk-openai-do-not-leak',
            },
            clear=True,
        ):
            prov = get_embedding_provider()
            self.assertEqual(prov.api_key, '')

            captured_reqs = []

            class _FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return json.dumps({'data': [{'index': 0, 'embedding': [0.1, 0.2]}]}).encode('utf-8')

            def _fake_urlopen(req, timeout=20.0):
                captured_reqs.append(req)
                return _FakeResp()

            with patch('apps.decision.vector_store.urllib.request.urlopen', side_effect=_fake_urlopen):
                vecs = prov.embed(['hello'])
            self.assertEqual(vecs, [[0.1, 0.2]])
            self.assertEqual(len(captured_reqs), 1)
            headers_lower = {k.lower(): v for k, v in captured_reqs[0].header_items()}
            self.assertNotIn('authorization', headers_lower)

        with patch.dict(
            'os.environ',
            {
                'NAUTILUS_EMBEDDING_BACKEND': 'openai_compat',
                'NAUTILUS_EMBEDDING_API_KEY': 'sk-compat-explicit',
                'OPENAI_API_KEY': 'sk-openai-do-not-leak',
            },
            clear=True,
        ):
            prov_explicit = get_embedding_provider()
            self.assertEqual(prov_explicit.api_key, 'sk-compat-explicit')

    def test_openai_compat_sends_input_type_for_asymmetric_models(self):
        """NVIDIA NIM требует input_type: провайдер передаёт его в тело запроса."""
        captured_bodies: list[dict] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'data': [{'index': 0, 'embedding': [0.1, 0.2]}]}).encode('utf-8')

        def _fake_urlopen(req, timeout=20.0):
            captured_bodies.append(json.loads(req.data.decode('utf-8')))
            return _FakeResp()

        prov = OpenAICompatEmbeddingProvider(
            base_url='https://integrate.api.nvidia.com/v1',
            model_name='nvidia/nemotron-3.5-embed-8b',
            api_key='nvapi-test',
        )
        with patch('apps.decision.vector_store.urllib.request.urlopen', side_effect=_fake_urlopen):
            prov.embed(['текст документа'], input_type='passage')
            prov.embed(['текст запроса'], input_type='query')
            prov.embed(['без роли'])

        self.assertEqual(len(captured_bodies), 3)
        self.assertEqual(captured_bodies[0].get('input_type'), 'passage')
        self.assertEqual(captured_bodies[1].get('input_type'), 'query')
        self.assertNotIn('input_type', captured_bodies[2])
        for body in captured_bodies:
            self.assertEqual(body['model'], 'nvidia/nemotron-3.5-embed-8b')

    def test_rag_and_indexer_pass_retrieval_roles(self):
        """Запрос индексируется как 'query', документы — как 'passage'."""
        with patch.dict('os.environ', {}, clear=True):
            pass
        provider = DeterministicMockEmbeddingProvider()
        docs = [{
            'id': 'doc:role-check',
            'source': 'test',
            'category': 'news',
            'title': 'Заголовок',
            'text': 'Текст про ставку ФРС и инфляцию.',
            'url': '',
            'published_at': None,
            'date': None,
            'user_id': None,
        }]
        with patch(
            'apps.decision.rag.KnowledgeRAGService.list_documents',
            return_value=docs,
        ):
            index_rag_documents(user=None, provider=provider, store=self.store)
            KnowledgeRAGService.search(
                'ставка фрс', limit=3, user=None, embedding_provider=provider, vector_store=self.store,
            )
        self.assertEqual(provider.input_types, ['passage', 'query'])

    def test_google_embedding_provider_batches_100_items_per_request(self):
        batch_sizes: list[int] = []

        class _FakeModels:
            def embed_content(self, model, contents):
                batch_sizes.append(len(contents))
                return SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[float(len(c)), 1.0]) for c in contents],
                )

        fake_client = SimpleNamespace(models=_FakeModels())
        fake_genai = MagicMock()
        fake_genai.Client.return_value = fake_client

        texts = [f'chunk-{i}' for i in range(250)]
        with patch.dict('sys.modules', {'google': SimpleNamespace(genai=fake_genai), 'google.genai': fake_genai}):
            prov = GoogleEmbeddingProvider(api_key='gm-test-key')
            vectors = prov.embed(texts)

        self.assertEqual(batch_sizes, [100, 100, 50])
        self.assertIsNotNone(vectors)
        self.assertEqual(len(vectors), 250)
        self.assertEqual(vectors[0], [float(len('chunk-0')), 1.0])
        self.assertEqual(vectors[-1], [float(len('chunk-249')), 1.0])

    def test_openai_compat_caps_interactive_query_timeout_but_keeps_passage_timeout(self):
        seen_timeouts: list[float] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({'data': [{'index': 0, 'embedding': [0.1, 0.2]}]}).encode('utf-8')

        def _fake_urlopen(req, timeout=20.0):
            seen_timeouts.append(timeout)
            return _FakeResp()

        prov = OpenAICompatEmbeddingProvider(
            base_url='https://integrate.api.nvidia.com/v1',
            model_name='nvidia/nemotron-3.5-embed-8b',
            api_key='nvapi-test',
            timeout=60.0,
        )
        with patch('apps.decision.vector_store.urllib.request.urlopen', side_effect=_fake_urlopen):
            prov.embed(['запрос'], input_type='query')
            prov.embed(['документ'], input_type='passage')

        self.assertEqual(len(seen_timeouts), 2)
        self.assertLessEqual(seen_timeouts[0], 8.0)
        self.assertEqual(seen_timeouts[1], 60.0)
