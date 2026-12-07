import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.decision.rag import KnowledgeRAGService
from apps.decision.sources import KnowledgeSourcesService, parse_rss_or_atom


class PerUserRAGTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User

        from apps.accounts.models import SystemGlobalSettings

        self.user1 = User.objects.create_user('rag_user_1', password='pw')
        self.user2 = User.objects.create_user('rag_user_2', password='pw')
        self.settings = SystemGlobalSettings.get_settings()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        recent = root / 'recent_frontman'
        recent.mkdir(parents=True)
        (recent / '20261121_abc12345_BTC Breakdown.txt').write_text(
            'РазборFunding и ставки ФРС по биткоину.', encoding='utf-8',
        )
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_shared_corpus_by_default(self):
        self.settings.rag_per_user = False
        self.settings.save(update_fields=['rag_per_user'])
        docs = KnowledgeRAGService.list_documents(user=self.user1)
        self.assertTrue(any(d['source'] != 'note' for d in docs))

    def test_search_respects_per_user_filter(self):
        self.settings.rag_per_user = True
        self.settings.save(update_fields=['rag_per_user'])
        KnowledgeRAGService.add_note(
            title='Private searchable', body='COREMLSEARCH', category='macro',
            user_id=self.user1.id,
        )
        own = KnowledgeRAGService.search('COREMLSEARCH', user=self.user1)
        foreign = KnowledgeRAGService.search('COREMLSEARCH', user=self.user2)
        self.assertTrue(any(r['title'] == 'Private searchable' for r in own['results']))
        self.assertFalse(any(r['title'] == 'Private searchable' for r in foreign['results']))

    def test_flag_isolates_new_notes_without_retroactive_change(self):
        self.settings.rag_per_user = True
        self.settings.save(update_fields=['rag_per_user'])
        KnowledgeRAGService.add_note(
            title='Private one', body='COREML', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='Private two', body='COREML', category='macro', user_id=self.user2.id,
        )
        titles = [d['title'] for d in KnowledgeRAGService.list_documents(user=self.user1)]
        self.assertIn('Private one', titles)
        self.assertNotIn('Private two', titles)
        self.assertTrue(any(d['source'] != 'note' for d in titles and KnowledgeRAGService.list_documents(user=self.user1)))


class KnowledgeRAGCitationTests(SimpleTestCase):
    def test_search_returns_citations_with_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('apps.decision.rag._memory_root', return_value=root):
                KnowledgeRAGService.add_note(
                    title='Funding note',
                    body='funding — ключевой показатель carry',
                    category='macro',
                    tags='funding',
                )
                res = KnowledgeRAGService.search('funding', limit=5)
            self.assertIn('citations', res)
            self.assertTrue(all('date' in c and 'title' in c for c in res['citations']))
            self.assertTrue(all('freshness_weight' in r for r in res['results']))


class KnowledgeRAGTests(SimpleTestCase):
    def test_add_note_and_search_transcripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recent_dir = root / 'recent_frontman'
            recent_dir.mkdir(parents=True)
            (recent_dir / '20261121_abc12345_BTC Breakdown Analysis.txt').write_text(
                "Сегодня разбираем ФРС, ставку и уровень 69000 по биткоину. Медвежий сценарий сохраняется.",
                encoding='utf-8',
            )

            with patch('apps.decision.rag._memory_root', return_value=root):
                note = KnowledgeRAGService.add_note(
                    title='Заседание ФРС',
                    body='Ожидаем паузу по ставке и рост волатильности перед публикацией CPI.',
                    category='macro',
                    tags='ФРС, ставка, макро',
                )
                self.assertEqual(note['category'], 'macro')

                res = KnowledgeRAGService.search('ставка ФРС', limit=5)
                self.assertGreaterEqual(len(res['results']), 2)
                self.assertEqual(res['notes_count'], 1)
                self.assertEqual(res['transcripts_count'], 1)

                deleted = KnowledgeRAGService.delete_note(note['id'])
                self.assertTrue(deleted)
                res_after = KnowledgeRAGService.search('CPI', limit=5)
                self.assertEqual(len(res_after['results']), 0)

    def test_sources_pifagortrade_and_rss_news_indexed(self):
        defaults = KnowledgeSourcesService.list_sources()
        names = [s['name'] for s in defaults]
        self.assertIn('@crypto_frontman', names)
        self.assertIn('@Pifagortrade', names)
        self.assertIn('CoinDesk', names)

        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>CoinDesk</title>
        <item><title>Fed Signals Rate Pause Ahead of Bitcoin Rally</title>
        <link>https://www.coindesk.com/markets/test</link>
        <description>Macro liquidity improves after Fed decision.</description>
        <pubDate>Thu, 26 Nov 2026 09:00:00 GMT</pubDate></item>
        </channel></rss>"""
        parsed = parse_rss_or_atom(rss_xml, 'CoinDesk')
        self.assertEqual(len(parsed), 1)
        self.assertIn('Fed Signals', parsed[0]['title'])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pif_dir = root / 'recent_pifagortrade'
            pif_dir.mkdir(parents=True)
            (pif_dir / '20261125_xyz98765_Pifagor Trade BTC Setup.txt').write_text(
                "Пифагор разбирает альткоины и биткоин на 4h.", encoding='utf-8'
            )
            news_dir = root / 'news'
            news_dir.mkdir(parents=True)
            (news_dir / 'rss_coindesk.json').write_text(
                '{"source_name":"CoinDesk","items":[{"title":"Fed Rate Decision","summary":"Bitcoin reacts to Fed","url":"https://coindesk.com/1","published":"2026-11-26","source":"CoinDesk"}]}',
                encoding='utf-8',
            )
            with patch('apps.decision.rag._memory_root', return_value=root):
                r1 = KnowledgeRAGService.search('Пифагор', limit=5)
                self.assertEqual(len(r1['results']), 1)
                self.assertEqual(r1['results'][0]['source'], '@Pifagortrade')
                r2 = KnowledgeRAGService.search('Fed Rate', limit=5)
                self.assertEqual(len(r2['results']), 1)
                self.assertEqual(r2['results'][0]['category'], 'news')

                # Filtering by source and category
                r_src = KnowledgeRAGService.search('', source='@Pifagortrade')
                self.assertEqual(len(r_src['results']), 1)
                r_cat = KnowledgeRAGService.search('', category='news')
                self.assertEqual(len(r_cat['results']), 1)

                # Upload .vtt file and verify clean text indexing
                vtt = b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nSolana breakout target 280\n"
                up = KnowledgeRAGService.upload_text_document('sol_setup.vtt', vtt)
                self.assertTrue(up['filename'].endswith('.txt'))
                r_up = KnowledgeRAGService.search('Solana breakout')
                self.assertEqual(len(r_up['results']), 1)

                # Multi-source context aggregation without single-channel hardcode
                from apps.decision.influencer_context import InfluencerContextService
                ctx = InfluencerContextService.get_multi_source_context(watchlist_bases=['BTC', 'SOL'])
                self.assertTrue(ctx['available'])
                self.assertGreaterEqual(len(ctx['sources_breakdown']), 2)
                mentioned_syms = [m['symbol'] for m in ctx['ticker_mentions']]
                self.assertIn('SOL', mentioned_syms)

    def test_rfc2822_freshness_clean_snippets_and_source_diversity(self):
        from datetime import date
        from apps.decision.rag import _freshness_weight

        ref = date(2026, 11, 27)
        self.assertGreater(_freshness_weight('Thu, 26 Nov 2026 09:00:00 GMT', ref_date=ref), 0.99)
        self.assertGreater(_freshness_weight('Thu, 26 Nov 2026', ref_date=ref), 0.99)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pif_dir = root / 'recent_pifagortrade'
            pif_dir.mkdir(parents=True)
            for idx in range(3):
                (pif_dir / f'20261125_tut0000{idx}_Полное обучение скринер {idx}.txt').write_text(
                    '[музыка] Сегодня посмотрим рынок сейчас обучение скринер ' * 8,
                    encoding='utf-8',
                )
            front_dir = root / 'recent_frontman'
            front_dir.mkdir(parents=True)
            (front_dir / '20261126_frnt0001_BTC Market Outlook.txt').write_text(
                'По рынку BTC ожидается снижение ликвидности и давление продавцов.',
                encoding='utf-8',
            )
            news_dir = root / 'news'
            news_dir.mkdir(parents=True)
            (news_dir / 'rss_coindesk.json').write_text(
                '{"source_name":"CoinDesk","items":[{"title":"Bitcoin market selloff","summary":"BTC market pressured ahead of Fed","url":"https://coindesk.com/2","published":"Thu, 26 Nov 2026 09:00:00 GMT","source":"CoinDesk"}]}',
                encoding='utf-8',
            )
            with patch('apps.decision.rag._memory_root', return_value=root):
                res = KnowledgeRAGService.search('рынок BTC сейчас', limit=3, as_of=ref)
            hit_sources = {r['source'] for r in res['results']}
            self.assertGreaterEqual(len(hit_sources), 2)
            self.assertTrue(all('[музыка]' not in r['snippet'].lower() for r in res['results']))
            news_hits = [r for r in res['results'] if r['source'] == 'CoinDesk']
            self.assertTrue(news_hits and news_hits[0]['freshness_weight'] > 0.99)

            # Inflected query "рынку" should still match "рынок"/"market" across sources
            with patch('apps.decision.rag._memory_root', return_value=root):
                inflected = KnowledgeRAGService.search('рынку сейчас', limit=3, as_of=ref)
            self.assertIn('CoinDesk', {r['source'] for r in inflected['results']})

    def test_list_documents_reuses_file_cache_across_different_as_of_dates(self):
        from datetime import date

        KnowledgeRAGService.clear_cache()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_dir = root / 'news'
            news_dir.mkdir(parents=True)
            (news_dir / 'rss_test.json').write_text(
                '{"source_name":"Test","items":[{"title":"Alpha","summary":"Body","url":"","published":"2026-01-01","source":"Test"}]}',
                encoding='utf-8',
            )
            with patch('apps.decision.rag._memory_root', return_value=root), \
                 patch.object(
                     KnowledgeRAGService,
                     '_load_file_documents',
                     wraps=KnowledgeRAGService._load_file_documents,
                 ) as spy_load:
                docs_a = KnowledgeRAGService.list_documents(as_of=date(2026, 2, 1))
                docs_b = KnowledgeRAGService.list_documents(as_of=date(2026, 3, 1))
                docs_c = KnowledgeRAGService.list_documents(as_of=date(2026, 4, 1))

        self.assertEqual(spy_load.call_count, 1)
        self.assertEqual(len(docs_a), len(docs_b))
        self.assertEqual(len(docs_b), len(docs_c))
