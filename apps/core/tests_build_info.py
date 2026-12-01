from datetime import timedelta
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from apps.core import build_info


class BuildInfoTests(SimpleTestCase):
    def test_reads_commit_from_repository(self):
        commit = build_info.current_commit()
        self.assertIsNotNone(commit)
        self.assertEqual(len(commit), build_info.SHORT_LEN)
        self.assertTrue(all(ch in '0123456789abcdef' for ch in commit))

    def test_process_commit_is_cached(self):
        build_info.process_commit.cache_clear()
        first = build_info.process_commit()
        second = build_info.process_commit()
        self.assertEqual(first, second)

    def test_no_warning_when_versions_match(self):
        actual = build_info.current_commit()
        self.assertIsNone(
            build_info.describe_stale_process({'git_commit': actual}, timezone.now())
        )

    def test_warning_when_process_runs_older_commit(self):
        stale = build_info.describe_stale_process(
            {'git_commit': 'deadbeef1234', 'workdir': 'D:\\other\\copy'},
            timezone.now(),
        )
        self.assertIsNotNone(stale)
        self.assertEqual(stale['running_commit'], 'deadbeef1234')
        self.assertEqual(stale['repo_commit'], build_info.current_commit())
        self.assertEqual(stale['workdir'], 'D:\\other\\copy')

    def test_no_warning_when_process_is_not_running(self):
        # Остановленный воркер оставляет последнюю запись с прежним коммитом.
        # Экран не должен утверждать, что процесс работает на старом коде,
        # если процесса нет вовсе.
        stale = build_info.describe_stale_process(
            {'git_commit': 'deadbeef1234'},
            timezone.now() - timedelta(minutes=40),
        )
        self.assertIsNone(stale)

    def test_no_warning_when_process_pid_is_gone(self):
        # Свежая метка от процесса, которого уже нет: он не перезапущен,
        # он просто остановлен. Предупреждение о старой версии тут неуместно.
        with patch('apps.core.scheduler_worker.pid_alive', return_value=False):
            stale = build_info.describe_stale_process(
                {'git_commit': 'deadbeef1234', 'pid': 29728},
                timezone.now(),
            )
        self.assertIsNone(stale)

    def test_warning_when_process_pid_is_alive(self):
        with patch('apps.core.scheduler_worker.pid_alive', return_value=True):
            stale = build_info.describe_stale_process(
                {'git_commit': 'deadbeef1234', 'pid': 29728},
                timezone.now(),
            )
        self.assertIsNotNone(stale)

    def test_no_warning_without_heartbeat_time(self):
        self.assertIsNone(
            build_info.describe_stale_process({'git_commit': 'deadbeef1234'}, None)
        )

    def test_heartbeat_freshness_threshold(self):
        self.assertTrue(build_info._heartbeat_is_fresh(timezone.now()))
        self.assertTrue(
            build_info._heartbeat_is_fresh(timezone.now() - timedelta(minutes=14))
        )
        self.assertFalse(
            build_info._heartbeat_is_fresh(timezone.now() - timedelta(minutes=16))
        )
        self.assertFalse(build_info._heartbeat_is_fresh(None))

    def test_no_warning_without_recorded_commit(self):
        # Старые heartbeat не знают о коммите: молчим, а не пугаем зря.
        self.assertIsNone(build_info.describe_stale_process({}, timezone.now()))
        self.assertIsNone(build_info.describe_stale_process(None, timezone.now()))

    def test_build_details_contains_commit_and_workdir(self):
        details = build_info.build_details()
        self.assertIn('git_commit', details)
        self.assertIn('workdir', details)
        self.assertEqual(details['git_commit'], build_info.process_commit())

    def test_unreadable_git_falls_back_to_none(self):
        with patch.object(build_info, '_resolve_git_dir', return_value=None), \
                patch.object(build_info, '_commit_from_git', return_value=None):
            self.assertIsNone(build_info.current_commit())
