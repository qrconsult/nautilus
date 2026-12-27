import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from scheduler_safety.config import ALLOW_UNGUARDED_ENV

from scheduler_safety.tests.isolation_guard import (
    REPO_ROOT,
    is_protected_path,
    is_protected_write_target,
)


class SchedulerTestIsolationGuardTests(SimpleTestCase):
    def test_production_launch_paths_are_write_protected(self):
        protected_relatives = (
            Path('memory') / 'scheduler_worker.json',
            Path('memory') / 'scheduler_worker.lock',
            Path('memory') / 'scheduler_lease.lock',
            Path('memory') / 'knowledge' / 'dca_pifagor_onchain.json',
            Path('.env'),
            Path('db.sqlite3'),
        )
        for relative in protected_relatives:
            path = REPO_ROOT / relative
            with self.subTest(path=str(relative)):
                self.assertTrue(is_protected_path(path))
                self.assertTrue(is_protected_write_target(path, 'w', None))
                self.assertTrue(is_protected_write_target(path, 'a', None))
                self.assertTrue(is_protected_write_target(path, None, os.O_WRONLY))
                with self.assertRaises(PermissionError):
                    sys.audit('open', str(path), 'a', 0)
                with self.assertRaises(PermissionError):
                    sys.audit('os.rename', str(REPO_ROOT / 'tmp-source'), str(path))
                # Read-only audit events stay allowed.
                sys.audit('open', str(path), 'r', 0)
        with TemporaryDirectory() as tmp:
            temp_file = Path(tmp) / 'scheduler_worker.json'
            self.assertFalse(is_protected_path(temp_file))
            self.assertFalse(is_protected_write_target(temp_file, 'w', None))

    def test_scheduler_env_baseline_is_isolated(self):
        self.assertNotIn('NAUTILUS_SCHEDULER_SOURCE', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_CHANNEL', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_LEASE_MODE', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE', os.environ)
        self.assertEqual(os.environ.get(ALLOW_UNGUARDED_ENV), '1')

    def test_scheduler_env_does_not_leak_from_previous_test_writer(self):
        os.environ['NAUTILUS_SCHEDULER_SOURCE'] = 'worker'
        os.environ['NAUTILUS_SCHEDULER_CHANNEL'] = 'ui_spawn_worker'
        os.environ['NAUTILUS_SCHEDULER_LEASE_MODE'] = 'sqlite_single_host'
        os.environ['NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE'] = '1'

    def test_scheduler_env_leak_check_after_previous_test(self):
        self.assertNotIn('NAUTILUS_SCHEDULER_SOURCE', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_CHANNEL', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_LEASE_MODE', os.environ)
        self.assertNotIn('NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE', os.environ)
        self.assertEqual(os.environ.get(ALLOW_UNGUARDED_ENV), '1')
