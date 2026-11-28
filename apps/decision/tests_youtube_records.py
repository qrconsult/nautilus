"""Тесты управления записями YouTube: дедупликация, список файлов, удаление.

Скрипт выгрузки складывает субтитры в подпапку канала (`custom/clean_txt`),
поэтому проверяем, что поиск уже скачанного идёт рекурсивно, а удаление
затрагивает только файлы субтитров, не трогая события в базе.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.decision.sources import KnowledgeSourcesService

SOURCE = {
    'id': 'youtube_test',
    'kind': 'youtube',
    'name': 'Test Channel',
    'url': 'https://www.youtube.com/@testchannel/videos',
    'folder': 'youtube/Test Channel',
    'builtin': False,
}


class YoutubeRecordsTests(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='nautilus_yt_'))
        self.addCleanup(self._cleanup)
        self.src_dir = self.tmp / 'youtube' / 'Test Channel'
        self.clean = self.src_dir / 'custom' / 'clean_txt'
        self.clean.mkdir(parents=True, exist_ok=True)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_video(self, vid: str, title: str, date: str = '20261120'):
        txt = self.clean / f'{date}_[{vid}]_{title}.txt'
        txt.write_text('текст субтитров', encoding='utf-8')
        (self.clean / f'{date}_[{vid}]_{title}.meta.json').write_text(
            json.dumps({
                'video_id': vid,
                'channel': 'Test Channel',
                'title': title,
                'upload_date': date,
                'published_at_iso': f"{date[:4]}-{date[4:6]}-{date[6:8]}T00:00:00+00:00",
                'duration_sec': 600,
            }, ensure_ascii=False),
            encoding='utf-8',
        )
        return txt

    def _patches(self):
        return (
            patch('apps.decision.sources._memory_root', return_value=self.tmp),
            patch.object(KnowledgeSourcesService, 'list_sources', return_value=[SOURCE]),
        )

    def test_existing_ids_found_in_nested_folder(self):
        """Регресс: раньше искали только `<источник>/clean_txt` и качали заново."""
        self._write_video('abc123', 'First Video')
        with patch('apps.decision.models.TimelineEvent.objects') as fake_objects:
            fake_objects.filter.return_value.values_list.return_value = []
            ids = KnowledgeSourcesService._existing_youtube_video_ids(
                self.src_dir, SOURCE,
            )
        self.assertIn('abc123', ids)

    def test_archive_file_is_not_a_subtitle(self):
        (self.clean / 'downloaded_archive.txt').write_text('youtube abc\n', encoding='utf-8')
        with patch('apps.decision.models.TimelineEvent.objects') as fake_objects:
            fake_objects.filter.return_value.values_list.return_value = []
            ids = KnowledgeSourcesService._existing_youtube_video_ids(self.src_dir, SOURCE)
        self.assertNotIn('downloaded_archive', ids)

    def test_list_files_returns_saved_subtitles(self):
        self._write_video('abc123', 'First Video')
        self._write_video('def456', 'Second Video', date='20261121')
        p1, p2 = self._patches()
        with p1, p2:
            res = KnowledgeSourcesService.list_youtube_files('youtube_test')
        self.assertEqual(res['total'], 2)
        self.assertGreater(res['total_bytes'], 0)
        titles = [f['title'] for f in res['files']]
        self.assertEqual(titles, ['Second Video', 'First Video'])

    def test_delete_removes_only_chosen_files(self):
        self._write_video('abc123', 'First Video')
        self._write_video('def456', 'Second Video', date='20261121')
        archive = self.src_dir / 'downloaded_archive.txt'
        archive.write_text('youtube abc123\nyoutube def456\n', encoding='utf-8')
        p1, p2 = self._patches()
        with p1, p2:
            res = KnowledgeSourcesService.delete_youtube_files('youtube_test', ['abc123'])
        self.assertEqual(res['removed_videos'], 1)
        self.assertEqual(res['removed_files'], 2)  # .txt + .meta.json
        remaining = sorted(p.name for p in self.clean.iterdir())
        self.assertTrue(all('abc123' not in n for n in remaining))
        self.assertTrue(any('def456' in n for n in remaining))
        self.assertNotIn('abc123', archive.read_text(encoding='utf-8'))
        self.assertIn('def456', archive.read_text(encoding='utf-8'))

    def test_delete_reports_missing_ids(self):
        p1, p2 = self._patches()
        with p1, p2:
            res = KnowledgeSourcesService.delete_youtube_files('youtube_test', ['nope'])
        self.assertEqual(res['removed_videos'], 0)
        self.assertEqual(res['missing'], ['nope'])

    def test_delete_requires_ids(self):
        p1, p2 = self._patches()
        with p1, p2:
            with self.assertRaises(ValueError):
                KnowledgeSourcesService.delete_youtube_files('youtube_test', [])


class ChannelPublishDatesTests(SimpleTestCase):
    def test_parses_rss_entries(self):
        xml = (
            '<feed><entry><yt:videoId>abc</yt:videoId>'
            '<published>2026-11-28T10:00:00+00:00</published></entry>'
            '<entry><yt:videoId>def</yt:videoId>'
            '<published>2026-11-27T09:00:00+00:00</published></entry></feed>'
        )

        class FakeResp:
            def read(self):
                return xml.encode('utf-8')

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with patch('apps.decision.sources.urllib.request.urlopen', return_value=FakeResp()):
            got = KnowledgeSourcesService._channel_publish_dates('UC123')
        self.assertEqual(got, {'abc': '2026-11-28', 'def': '2026-11-27'})

    def test_empty_channel_id_returns_empty(self):
        self.assertEqual(KnowledgeSourcesService._channel_publish_dates(''), {})
