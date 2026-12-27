from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path

from django.db import connections
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.migrations.executor import MigrationExecutor

try:
    import pytest
    pytestmark = pytest.mark.django_db(transaction=True)
except Exception:  # pragma: no cover - unittest runner has no pytest blocker
    pytestmark = None


def _settings_dict(db_path: Path) -> dict:
    return {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': str(db_path),
        'ATOMIC_REQUESTS': False,
        'AUTOCOMMIT': True,
        'CONN_MAX_AGE': 0,
        'CONN_HEALTH_CHECKS': False,
        'OPTIONS': {},
        'TIME_ZONE': 'UTC',
        'USER': '',
        'PASSWORD': '',
        'HOST': '',
        'PORT': '',
        'TEST': {
            'CHARSET': None,
            'COLLATION': None,
            'MIGRATE': True,
            'MIRROR': None,
            'NAME': None,
        },
    }


class SchedulerLeaseMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'migration_test.sqlite3'
        self.alias = f's4_1_migration_test_{uuid.uuid4().hex}'
        self.connection = DatabaseWrapper(_settings_dict(self.db), alias=self.alias)
        setattr(connections._connections, self.alias, self.connection)
        self.addCleanup(self._close_connection)

    def _close_connection(self):
        try:
            self.connection.close()
        except Exception:
            pass
        try:
            delattr(connections._connections, self.alias)
        except Exception:
            pass

    def _migrate(self, target):
        executor = MigrationExecutor(self.connection)
        executor.migrate([('core', target)])

    def _tables(self):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
            return {row[0] for row in cursor.fetchall()}

    def _columns(self, table):
        with self.connection.cursor() as cursor:
            cursor.execute(f'PRAGMA table_info({table})')
            return {row[1] for row in cursor.fetchall()}

    def test_forward_reapply_backward_and_forward_again(self):
        self._migrate('0001_initial')
        self.assertNotIn('core_schedulerlease', self._tables())

        self._migrate('0002_schedulerlease')
        self.assertIn('core_schedulerlease', self._tables())
        columns = self._columns('core_schedulerlease')
        expected = {
            'key', 'backend', 'status', 'owner_instance_id', 'fencing_token',
            'lease_domain_id', 'source', 'owner_type', 'enrollment_version',
            'pid', 'process_identity', 'process_started_at', 'host_id', 'boot_id',
            'instance_started_at', 'acquired_at', 'reserved_until', 'launcher_pid',
            'heartbeat_at', 'released_at', 'release_reason', 'updated_at',
        }
        self.assertTrue(expected.issubset(columns), expected - columns)

        # Re-applying at the same target must be a no-op and keep the table intact.
        self._migrate('0002_schedulerlease')
        self.assertIn('core_schedulerlease', self._tables())

        self._migrate('0001_initial')
        self.assertNotIn('core_schedulerlease', self._tables())

        self._migrate('0002_schedulerlease')
        self.assertIn('core_schedulerlease', self._tables())

    def test_migration_table_is_additive_and_does_not_alter_heartbeat(self):
        self._migrate('0001_initial')
        before = self._columns('core_systemheartbeat')
        self._migrate('0002_schedulerlease')
        after = self._columns('core_systemheartbeat')
        self.assertEqual(before, after)
        self.assertEqual(after, {'id', 'name', 'last_seen', 'details'})


if __name__ == '__main__':
    unittest.main()
