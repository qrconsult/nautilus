import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.core import scheduler_worker
from apps.core.models import SystemHeartbeat


class WorkerPidRegistrationTests(TestCase):
    """Воркер записывает собственный PID, чтобы кнопка «Стоп» находила процесс."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.launch_file = Path(self.tmp.name) / 'scheduler_worker.json'
        self.launch_lock_file = Path(self.tmp.name) / 'scheduler_worker.lock'
        for name, value in (
            ('LAUNCH_FILE', self.launch_file),
            ('LAUNCH_LOCK_FILE', self.launch_lock_file),
        ):
            patcher = patch.object(scheduler_worker, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_register_worker_pid_replaces_launcher_pid(self):
        self.launch_file.write_text(json.dumps({
            'pid': 111, 'started_at': '2026-11-28T17:00:00+00:00',
        }), encoding='utf-8')

        result = scheduler_worker.register_worker_pid(pid=222, timeout_sec=0.2)

        self.assertEqual(result, 222)
        payload = json.loads(self.launch_file.read_text(encoding='utf-8'))
        self.assertEqual(payload['pid'], 222)
        self.assertEqual(payload['launcher_pid'], 111)
        self.assertEqual(payload['started_at'], '2026-11-28T17:00:00+00:00')

    def test_register_worker_pid_is_idempotent(self):
        self.launch_file.write_text(json.dumps({
            'pid': 222, 'started_at': '2026-11-28T17:00:00+00:00',
        }), encoding='utf-8')

        self.assertEqual(scheduler_worker.register_worker_pid(pid=222, timeout_sec=0.2), 222)
        payload = json.loads(self.launch_file.read_text(encoding='utf-8'))
        self.assertNotIn('launcher_pid', payload)

    def test_register_worker_pid_gives_up_without_launch_file(self):
        self.assertIsNone(scheduler_worker.register_worker_pid(pid=222, timeout_sec=0.1))
        self.assertFalse(self.launch_file.exists())


class ExternalSchedulerLivenessTests(TestCase):
    """Свежая метка без живого процесса не должна блокировать повторный запуск."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.launch_file = Path(self.tmp.name) / 'scheduler_worker.json'
        self.log_file = Path(self.tmp.name) / 'worker.log'
        self.launch_lock_file = Path(self.tmp.name) / 'scheduler_worker.lock'
        for name, value in (
            ('LAUNCH_FILE', self.launch_file),
            ('LOG_FILE', self.log_file),
            ('LAUNCH_LOCK_FILE', self.launch_lock_file),
        ):
            patcher = patch.object(scheduler_worker, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _heartbeat(self, details):
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': timezone.now(), 'details': details},
        )

    def test_dead_pid_is_not_alive(self):
        self._heartbeat({'source': 'worker', 'pid': 4242})
        with patch.object(scheduler_worker, 'pid_alive', return_value=False):
            self.assertFalse(scheduler_worker.external_scheduler_alive())

    def test_live_pid_is_alive(self):
        self._heartbeat({'source': 'worker', 'pid': 4242})
        with patch.object(scheduler_worker, 'pid_alive', return_value=True):
            self.assertTrue(scheduler_worker.external_scheduler_alive())

    def test_heartbeat_without_pid_is_trusted(self):
        self._heartbeat({'source': 'docker'})
        self.assertTrue(scheduler_worker.external_scheduler_alive())

    def test_spawn_allowed_when_recorded_process_is_dead(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        reservation = SimpleNamespace(
            instance_id='instance-1',
            fencing_token=1,
            expires_at=datetime.now(timezone.utc),
            lease_domain_id='sqlite:test',
        )
        self._heartbeat({'source': 'worker', 'pid': 4242})
        with patch.object(scheduler_worker, 'read_launch', return_value=None), \
             patch('apps.core.runtime_manager.RuntimeServiceManager.'
                   'external_scheduler_active', return_value=True), \
             patch.object(scheduler_worker, 'pid_alive', return_value=False), \
             patch.object(scheduler_worker, '_prepare_managed_spawn',
                          return_value=(reservation, None)), \
             patch.object(scheduler_worker.subprocess, 'Popen') as popen, \
             patch.object(scheduler_worker, '_mark_stopped'):
            popen.return_value.pid = 5151
            launched = scheduler_worker.spawn_worker()

        self.assertEqual(launched['pid'], 5151)
        self.assertEqual(launched['status'], 'starting')
        self.assertEqual(launched['instance_id'], 'instance-1')

    def test_spawn_blocked_when_recorded_process_is_alive(self):
        self._heartbeat({'source': 'worker', 'pid': 4242})
        with patch.object(scheduler_worker, 'read_launch', return_value=None), \
             patch('apps.core.runtime_manager.RuntimeServiceManager.'
                   'external_scheduler_active', return_value=True), \
             patch.object(scheduler_worker, 'pid_alive', return_value=True), \
             patch.object(scheduler_worker.subprocess, 'Popen') as popen:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.spawn_worker()

        popen.assert_not_called()
