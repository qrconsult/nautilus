from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scheduler_safety.lease import (
    LeaseAlreadyHeld,
    LeaseReservation,
    LeaseReserved,
    SQLiteLeaseBackend,
    create_sqlite_schema,
)
from scheduler_safety.schema import LEASE_KEY
from scheduler_safety.types import (
    LeaseRequest,
    LeaseStatus,
    OwnerType,
    ReasonCode,
    Source,
)


def _now():
    return datetime.now(timezone.utc)


def _request(
    *,
    instance_id=None,
    owner=OwnerType.LOCAL,
    source=Source.IN_APP,
    pid=None,
    identity='win:filetime:100',
):
    return LeaseRequest(
        instance_id=instance_id or str(uuid.uuid4()),
        source=source,
        owner_type=owner,
        pid=pid if pid is not None else os.getpid(),
        process_identity=identity,
        process_started_at=_now(),
        host_id='win:test-host',
        boot_id=None,
        instance_started_at=_now(),
    )


class SQLiteLeaseBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / 'lease.sqlite3'
        self.lock = root / 'scheduler_lease.lock'
        self.backend = SQLiteLeaseBackend(self.db, self.lock, create_schema=True)
        self.handles = []

    def tearDown(self):
        for handle in reversed(self.handles):
            try:
                self.backend.release(handle)
            except Exception:
                pass

    def _acquire(self, request=None):
        handle = self.backend.acquire(request or _request())
        self.handles.append(handle)
        return handle

    def test_lease_domain_id_is_persisted_and_read_back(self):
        request = _request()
        request = type(request)(
            **{**request.__dict__, 'lease_domain_id': 'sqlite:win:test-host:dbhash:lockhash'},
        )
        handle = self.backend.acquire(request)
        self.handles.append(handle)
        self.assertEqual(handle.identity.lease_domain_id, 'sqlite:win:test-host:dbhash:lockhash')
        probe = self.backend.probe()
        self.assertEqual(probe.row.lease_domain_id, 'sqlite:win:test-host:dbhash:lockhash')

    def test_acquire_probe_touch_confirm_and_release(self):
        request = _request()
        handle = self._acquire(request)

        self.assertEqual(handle.identity.fencing_token, 1)
        probe = self.backend.probe()
        self.assertTrue(probe.authority_available)
        self.assertTrue(probe.lock_held)
        self.assertIsNotNone(probe.row)
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        self.assertEqual(probe.row.owner_instance_id, request.instance_id)
        self.assertEqual(probe.row.fencing_token, 1)
        self.assertTrue(self.backend.confirm(handle))
        self.assertTrue(self.backend.touch(handle))

        self.backend.release(handle)
        probe = self.backend.probe()
        self.assertTrue(probe.authority_available)
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.RELEASED)
        self.assertFalse(self.backend.confirm(handle))

    def test_second_acquire_is_rejected(self):
        self._acquire()
        second = SQLiteLeaseBackend(self.db, self.lock, create_schema=False)
        with self.assertRaises(LeaseAlreadyHeld):
            second.acquire(_request())

    def test_new_owner_increments_fencing_and_old_handle_cannot_write(self):
        old = self._acquire()
        self.backend.release(old)
        new = self._acquire(_request())
        self.assertEqual(new.identity.fencing_token, old.identity.fencing_token + 1)
        self.assertFalse(self.backend.confirm(old))
        self.assertFalse(self.backend.touch(old))
        probe = self.backend.probe()
        self.assertEqual(probe.row.owner_instance_id, new.identity.instance_id)
        self.assertEqual(probe.row.fencing_token, new.identity.fencing_token)

    def test_release_of_old_handle_does_not_release_new_owner(self):
        old = self._acquire()
        self.backend.release(old)
        new = self._acquire(_request())
        self.backend.release(old)
        probe = self.backend.probe()
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        self.assertEqual(probe.row.owner_instance_id, new.identity.instance_id)
        self.assertTrue(self.backend.confirm(new))

    def test_active_row_without_os_lock_is_orphaned_and_can_be_reclaimed(self):
        old_instance = str(uuid.uuid4())
        now = _now().isoformat()
        create_sqlite_schema(self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO core_schedulerlease (
                    key, backend, status, owner_instance_id, fencing_token,
                    source, owner_type, enrollment_version, pid, process_identity,
                    host_id, instance_started_at, acquired_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    LEASE_KEY, 'sqlite_filelock', 'ACTIVE', old_instance, 5,
                    'in_app', 'local', 'scheduler-safety-v1', os.getpid(), 'win:filetime:100',
                    'win:test-host', now, now, now,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        probe = self.backend.probe()
        self.assertTrue(probe.authority_available)
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        self.assertEqual(probe.row.fencing_token, 5)

        handle = self._acquire(_request())
        self.assertEqual(handle.identity.fencing_token, 6)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

    def test_reserve_blocks_direct_acquire_until_redeemed(self):
        reservation = self.backend.reserve(_request(owner=OwnerType.MANAGED_WORKER, source=Source.WORKER), launcher_pid=os.getpid())
        self.assertIsInstance(reservation, LeaseReservation)
        self.assertEqual(reservation.fencing_token, 1)

        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.RESERVED)
        with self.assertRaises(LeaseReserved):
            self.backend.acquire(_request())

        child_request = _request(
            instance_id=reservation.instance_id,
            owner=OwnerType.MANAGED_WORKER,
            source=Source.WORKER,
            pid=12345,
        )
        handle = self.backend.redeem(reservation, child_request)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 1)
        self.assertEqual(handle.identity.pid, 12345)
        self.assertTrue(self.backend.confirm(handle))
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)
        self.assertTrue(self.backend.probe().lock_held)

    def test_redeem_rejects_wrong_instance_id_without_taking_lock(self):
        reservation = self.backend.reserve(_request(owner=OwnerType.MANAGED_WORKER, source=Source.WORKER), launcher_pid=1)
        wrong = _request(
            instance_id=str(uuid.uuid4()),
            owner=OwnerType.MANAGED_WORKER,
            source=Source.WORKER,
            pid=12345,
        )
        with self.assertRaises(LeaseReserved):
            self.backend.redeem(reservation, wrong)
        self.assertFalse(self.backend.probe().lock_held)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.RESERVED)

    def test_redeem_rejects_expired_reservation(self):
        reservation = self.backend.reserve(
            _request(owner=OwnerType.MANAGED_WORKER, source=Source.WORKER),
            launcher_pid=1,
            ttl_sec=-1,
        )
        child_request = _request(
            instance_id=reservation.instance_id,
            owner=OwnerType.MANAGED_WORKER,
            source=Source.WORKER,
            pid=12345,
        )
        with self.assertRaises(LeaseReserved):
            self.backend.redeem(reservation, child_request)
        self.assertFalse(self.backend.probe().lock_held)

    def test_touch_and_confirm_fail_after_os_lock_lost(self):
        handle = self._acquire()
        self.assertTrue(self.backend.confirm(handle))
        handle.native.release()
        self.assertFalse(self.backend.confirm(handle))
        self.assertFalse(self.backend.touch(handle))

    def test_probe_missing_table_is_not_authoritative(self):
        missing = SQLiteLeaseBackend(Path(self.tmp.name) / 'missing.sqlite3', self.lock, create_schema=False)
        probe = missing.probe()
        self.assertFalse(probe.authority_available)
        self.assertEqual(probe.reason_code, ReasonCode.LEASE_PROBE_FAILED)

    def test_confirm_fencing_mismatch_marks_lost_and_drops_lock(self):
        handle = self._acquire()
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE core_schedulerlease SET fencing_token = fencing_token + 1 WHERE key = ?",
                (LEASE_KEY,),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(self.backend.confirm(handle))
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        self.assertIsNone(handle.native)

    def test_confirm_db_error_marks_suspected_and_drops_lock(self):
        handle = self._acquire()
        with patch.object(self.backend, '_fetch_record', side_effect=sqlite3.OperationalError('db down')):
            self.assertFalse(self.backend.confirm(handle))
        self.assertTrue(handle.lease_suspected)
        self.assertFalse(handle.lease_lost)
        self.assertIsNone(handle.native)
        self.assertFalse(self.backend.probe().lock_held)
        self.backend.release(handle)
        self.assertTrue(handle.released)

    def test_touch_rowcount_zero_marks_lost_and_drops_lock(self):
        handle = self._acquire()
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                "UPDATE core_schedulerlease SET fencing_token = fencing_token + 1 WHERE key = ?",
                (LEASE_KEY,),
            )
            conn.commit()
        finally:
            conn.close()
        with patch.object(self.backend, 'confirm', return_value=True):
            self.assertFalse(self.backend.touch(handle))
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        self.assertIsNone(handle.native)
        self.assertFalse(self.backend.probe().lock_held)

    def test_touch_db_error_marks_suspected_and_drops_lock(self):
        handle = self._acquire()
        with patch.object(self.backend, '_connect', side_effect=sqlite3.OperationalError('db down')):
            self.assertFalse(self.backend.touch(handle))
        self.assertTrue(handle.lease_suspected)
        self.assertFalse(handle.lease_lost)
        self.assertIsNone(handle.native)
        self.assertFalse(self.backend.probe().lock_held)

    def test_confirm_client_timeout_is_bounded_and_drops_lock(self):
        handle = self._acquire()
        timeout_backend = SQLiteLeaseBackend(
            self.db,
            self.lock,
            create_schema=False,
            query_timeout_sec=0.05,
            max_blocking_threads=1,
        )
        release_worker = threading.Event()
        self.addCleanup(release_worker.set)

        def slow_fetch(conn):
            release_worker.wait(3.0)
            return None

        started = time.monotonic()
        with patch.object(timeout_backend, '_fetch_record', side_effect=slow_fetch):
            self.assertFalse(timeout_backend.confirm(handle))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(handle.lease_suspected)
        self.assertIsNone(handle.native)
        self.assertFalse(self.backend.probe().lock_held)
        release_worker.set()

    def test_release_orphaned_active_reconciles_matching_row_only(self):
        old_instance = str(uuid.uuid4())
        now = _now().isoformat()
        create_sqlite_schema(self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO core_schedulerlease (
                    key, backend, status, owner_instance_id, fencing_token,
                    source, owner_type, enrollment_version, pid, process_identity,
                    host_id, instance_started_at, acquired_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    LEASE_KEY, 'sqlite_filelock', 'ACTIVE', old_instance, 5,
                    'in_app', 'local', 'scheduler-safety-v1', os.getpid(), 'win:filetime:100',
                    'win:test-host', now, now, now,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(LeaseAlreadyHeld):
            self.backend.release_orphaned_active(
                expected_instance_id=old_instance,
                expected_fencing_token=4,
            )
        self.assertTrue(
            self.backend.release_orphaned_active(
                expected_instance_id=old_instance,
                expected_fencing_token=5,
            )
        )
        probe = self.backend.probe()
        self.assertEqual(probe.row.status, LeaseStatus.RELEASED)
        self.assertEqual(probe.row.fencing_token, 5)

    def test_acquire_reclaims_expired_reservation(self):
        reservation = self.backend.reserve(
            _request(owner=OwnerType.MANAGED_WORKER, source=Source.WORKER),
            launcher_pid=1,
            ttl_sec=-1,
        )
        self.assertEqual(reservation.fencing_token, 1)
        handle = self._acquire(_request())
        self.assertEqual(handle.identity.fencing_token, 2)
        self.assertTrue(self.backend.confirm(handle))

    def test_reserve_rejects_orphaned_active_row(self):
        now = _now().isoformat()
        create_sqlite_schema(self.db)
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(
                """
                INSERT INTO core_schedulerlease (
                    key, backend, status, owner_instance_id, fencing_token,
                    source, owner_type, enrollment_version, pid, process_identity,
                    host_id, instance_started_at, acquired_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    LEASE_KEY, 'sqlite_filelock', 'ACTIVE', str(uuid.uuid4()), 5,
                    'in_app', 'local', 'scheduler-safety-v1', os.getpid(), 'win:filetime:100',
                    'win:test-host', now, now, now,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(LeaseAlreadyHeld):
            self.backend.reserve(
                _request(owner=OwnerType.MANAGED_WORKER, source=Source.WORKER),
                launcher_pid=1,
            )
        probe = self.backend.probe()
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        self.assertEqual(probe.row.fencing_token, 5)
        self.assertFalse(probe.lock_held)

    def test_lease_row_is_singleton(self):
        self._acquire()
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO core_schedulerlease (key, backend, status, fencing_token, updated_at) VALUES (?, 'sqlite_filelock', 'RELEASED', 0, ?)",
                    ('other_key', _now().isoformat()),
                )
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
