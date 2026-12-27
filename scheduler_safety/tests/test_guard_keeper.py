from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scheduler_safety.guard import (
    LaunchIdentity,
    ManagedStopGuard,
    SchedulerGuard,
    StartRejected,
)
from scheduler_safety.keeper import KeeperConfig, KeeperState, LeaseKeeper
from scheduler_safety.lease import (
    FencingMismatch,
    LeaseAlreadyHeld,
    LeaseProbeFailed,
    LeaseReserved,
    LeaseWatchdogCapacityExceeded,
    SQLiteLeaseBackend,
)
from scheduler_safety.resolver import (
    EffectiveState,
    HeartbeatSnapshot,
    LaunchFileEvidence,
    StateInputs,
    detect_legacy_evidence,
)
from scheduler_safety.types import (
    HeartbeatState,
    LeaseHandle,
    LeaseProbe,
    LeaseRequest,
    LeaseStatus,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerIdentity,
    SchedulerState,
    Source,
)


def _request(*, owner=OwnerType.MANAGED_WORKER, source=Source.WORKER, instance_id=None):
    return LeaseRequest(
        instance_id=instance_id or str(uuid.uuid4()),
        source=source,
        owner_type=owner,
        pid=os.getpid(),
        process_identity='win:filetime:123',
        host_id='win:test',
        enrollment_version='scheduler-safety-v1',
    )


def _clean_inputs(probe: LeaseProbe, *, enrollment=True, legacy=(), heartbeat=None):
    return StateInputs(
        heartbeat=heartbeat,
        lease_probe=probe,
        process_probe=None,
        enrollment_complete=enrollment,
        legacy_evidence=tuple(legacy),
    )


def _alive_probe(pid=None, identity='win:filetime:123'):
    return ProcessProbe(
        ProcessState.ALIVE,
        ReasonCode.ALIVE_VERIFIED,
        observed_pid=pid or os.getpid(),
        observed_identity=identity,
    )


def _effective(state=SchedulerState.RUNNING, reason=ReasonCode.ALIVE_VERIFIED):
    return EffectiveState(
        state=state,
        reason_code=reason,
        heartbeat_state=HeartbeatState.FRESH,
        process_state=ProcessState.ALIVE,
        heartbeat_age_seconds=60.0,
        owner_type=OwnerType.MANAGED_WORKER,
        local=False,
        external=True,
        can_start=False,
        can_stop_local=False,
        can_stop_managed=state in (SchedulerState.RUNNING, SchedulerState.STALE),
    )


class SchedulerGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.backend = SQLiteLeaseBackend(root / 'lease.sqlite3', root / 'lease.lock', create_schema=True)
        self.guard = SchedulerGuard(self.backend, enrollment_complete=True)
        self.handles = []

    def tearDown(self):
        for handle in reversed(self.handles):
            try:
                self.guard.release(handle)
            except Exception:
                pass

    def test_guard_reclaims_expired_reservation(self):
        request = _request()
        reservation = self.backend.reserve(request, launcher_pid=os.getpid(), ttl_sec=-1)
        probe = self.backend.probe()
        legacy = detect_legacy_evidence(heartbeat=None, lease_probe=probe)
        inputs = StateInputs(
            heartbeat=None,
            lease_probe=probe,
            enrollment_complete=True,
            legacy_evidence=legacy,
        )
        handle = self.guard.acquire_start(_request(), inputs)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, reservation.fencing_token + 1)
        self.assertTrue(self.guard.verify_cycle(handle))

    def test_guard_reclaims_orphaned_active_with_matching_stale_heartbeat(self):
        old = self.backend.acquire(_request())
        self.handles.append(old)
        with old.operation_lock:
            old.native.release()
            old.native = None
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        heartbeat = HeartbeatSnapshot(
            last_seen=datetime.now(timezone.utc) - timedelta(minutes=30),
            instance_id=old.identity.instance_id,
            fencing_token=old.identity.fencing_token,
            enrollment_version='scheduler-safety-v1',
        )
        legacy = detect_legacy_evidence(
            heartbeat=heartbeat,
            lease_probe=probe,
            launch_file=LaunchFileEvidence(
                exists=True,
                instance_id=old.identity.instance_id,
                launch_state='ACTIVE',
            ),
        )
        self.assertNotIn('heartbeat_without_lease', legacy)
        self.assertNotIn('launch_file_without_lease', legacy)
        inputs = StateInputs(
            heartbeat=heartbeat,
            lease_probe=probe,
            process_probe=ProcessProbe(ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS),
            enrollment_complete=True,
            legacy_evidence=legacy,
        )
        handle = self.guard.acquire_start(_request(), inputs)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 2)
        self.assertTrue(self.guard.verify_cycle(handle))

    def test_guard_reserve_reclaims_orphaned_active_after_crash(self):
        old = self.backend.acquire(_request())
        self.handles.append(old)
        with old.operation_lock:
            old.native.release()
            old.native = None
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
        inputs = StateInputs(
            heartbeat=None,
            lease_probe=probe,
            process_probe=ProcessProbe(ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS),
            enrollment_complete=True,
            legacy_evidence=detect_legacy_evidence(heartbeat=None, lease_probe=probe),
        )
        reservation = self.guard.reserve_start(_request(), inputs, launcher_pid=os.getpid(), ttl_sec=60)
        self.assertEqual(reservation.fencing_token, 2)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.RESERVED)

    def test_guard_reserve_rejects_when_orphan_reconciliation_raises(self):
        old = self.backend.acquire(_request())
        self.handles.append(old)
        with old.operation_lock:
            old.native.release()
            old.native = None
        probe = self.backend.probe()
        inputs = StateInputs(
            heartbeat=None,
            lease_probe=probe,
            process_probe=ProcessProbe(ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS),
            enrollment_complete=True,
            legacy_evidence=detect_legacy_evidence(heartbeat=None, lease_probe=probe),
        )
        with patch.object(self.backend, 'release_orphaned_active', side_effect=RuntimeError('db down')):
            with self.assertRaises(StartRejected) as ctx:
                self.guard.reserve_start(_request(), inputs, launcher_pid=os.getpid(), ttl_sec=60)
        self.assertEqual(ctx.exception.reason_code, ReasonCode.LEASE_PROBE_FAILED)

    def test_acquire_start_only_from_clean_stopped_state(self):
        handle = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 1)
        self.assertTrue(self.backend.probe().lock_held)
        self.assertTrue(self.guard.verify_cycle(handle))

    def test_enrollment_incomplete_blocks_start_without_taking_lease(self):
        with self.assertRaises(StartRejected) as ctx:
            self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe(), enrollment=False))
        self.assertEqual(ctx.exception.reason_code, ReasonCode.ENROLLMENT_INCOMPLETE)
        self.assertFalse(self.backend.probe().lock_held)

    def test_guard_constructor_enrollment_false_blocks_even_if_inputs_true(self):
        guard = SchedulerGuard(self.backend, enrollment_complete=False)
        with self.assertRaises(StartRejected) as ctx:
            guard.acquire_start(_request(), _clean_inputs(self.backend.probe(), enrollment=True))
        self.assertEqual(ctx.exception.reason_code, ReasonCode.ENROLLMENT_INCOMPLETE)
        self.assertFalse(self.backend.probe().lock_held)

    def test_legacy_evidence_blocks_start(self):
        with self.assertRaises(StartRejected) as ctx:
            self.guard.acquire_start(
                _request(),
                _clean_inputs(self.backend.probe(), legacy=('heartbeat_without_lease',)),
            )
        self.assertEqual(ctx.exception.reason_code, ReasonCode.LEGACY_NO_LEASE)
        self.assertFalse(self.backend.probe().lock_held)

    def test_second_guard_acquire_loses_atomic_race(self):
        snapshot = _clean_inputs(self.backend.probe())
        handle = self.guard.acquire_start(_request(), snapshot)
        self.handles.append(handle)
        other = SchedulerGuard(self.backend, enrollment_complete=True)
        with self.assertRaises(LeaseAlreadyHeld):
            other.acquire_start(_request(), snapshot)

    def test_verify_cycle_fails_closed_after_lease_lock_lost(self):
        handle = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.handles.append(handle)
        handle.native.release()

        self.assertFalse(self.guard.verify_cycle(handle))
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        with self.assertRaises(FencingMismatch):
            self.guard.require_valid(handle)

    def test_verify_cycle_fails_after_another_owner_took_lease(self):
        old = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.guard.release(old)
        new = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.handles.append(new)
        self.assertFalse(self.guard.verify_cycle(old))
        self.assertTrue(old.released)
        self.assertFalse(old.lease_lost)
        self.assertTrue(self.guard.verify_cycle(new))

    def test_verify_cycle_rejects_suspected_handle(self):
        handle = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.handles.append(handle)
        handle.mark_suspected()
        self.assertFalse(self.guard.verify_cycle(handle))
        with self.assertRaises(LeaseProbeFailed):
            self.guard.require_valid(handle)

    def test_verify_cycle_transient_failure_is_suspected_not_fencing_lost(self):
        handle = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))
        self.handles.append(handle)
        with patch.object(self.backend, 'confirm', side_effect=RuntimeError('db down')):
            self.assertFalse(self.guard.verify_cycle(handle))
        self.assertTrue(handle.lease_suspected)
        self.assertFalse(handle.lease_lost)
        with self.assertRaises(LeaseProbeFailed):
            self.guard.require_valid(handle)
        handle.lease_suspected = False
        self.assertTrue(self.guard.verify_cycle(handle))

    def test_reserve_runs_start_guard_and_redeem_needs_matching_instance(self):
        request = _request()
        snapshot = _clean_inputs(self.backend.probe())
        reservation = self.guard.reserve_start(request, snapshot, launcher_pid=os.getpid(), ttl_sec=60)
        with self.assertRaises(LeaseReserved):
            self.guard.acquire_start(_request(), snapshot)
        child_request = LeaseRequest(
            instance_id=reservation.instance_id,
            source=Source.WORKER,
            owner_type=OwnerType.MANAGED_WORKER,
            pid=54321,
            process_identity='win:filetime:123',
            host_id='win:test',
        )
        handle = self.guard.redeem_start(reservation, child_request)
        self.handles.append(handle)
        self.assertTrue(self.guard.verify_cycle(handle))
        self.assertEqual(handle.identity.fencing_token, reservation.fencing_token)


class LeaseKeeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.backend = SQLiteLeaseBackend(root / 'lease.sqlite3', root / 'lease.lock', create_schema=True)
        self.guard = SchedulerGuard(self.backend, enrollment_complete=True)
        self.handle = self.guard.acquire_start(_request(), _clean_inputs(self.backend.probe()))

    def tearDown(self):
        try:
            self.guard.release(self.handle)
        except Exception:
            pass

    def test_real_keeper_reports_held_then_lost_after_lock_loss(self):
        keeper = LeaseKeeper(
            self.backend,
            self.handle,
            KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.HELD)
        self.assertFalse(self.handle.lease_lost)

        self.handle.native.release()
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        self.assertTrue(self.handle.lease_lost)
        self.assertEqual(self.handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        self.assertFalse(self.backend.confirm(self.handle))

    def test_first_failure_sets_suspected_before_retry(self):
        class AlwaysFailBackend:
            def confirm(self, handle):
                return False

            def touch(self, handle):
                return False

        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=AlwaysFailBackend(),
        )
        observed = []
        keeper_box = {}

        def sleep_fn(delay):
            observed.append((keeper_box['keeper'].state, handle.lease_suspected))

        keeper = LeaseKeeper(
            handle.backend,
            handle,
            KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.01, max_attempts_per_tick=2),
            sleep_fn=sleep_fn,
        )
        keeper_box['keeper'] = keeper
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        self.assertEqual(observed, [(KeeperState.SUSPECTED, True)])
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.LEASE_LOST)

    def test_retry_success_returns_to_held_and_clears_suspected(self):
        class FlakyBackend:
            def __init__(self):
                self.confirm_calls = 0
                self.touch_calls = 0

            def confirm(self, handle):
                self.confirm_calls += 1
                return self.confirm_calls >= 2

            def touch(self, handle):
                self.touch_calls += 1
                return True

        backend = FlakyBackend()
        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=backend,
        )
        keeper = LeaseKeeper(
            backend,
            handle,
            KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.HELD)
        self.assertFalse(handle.lease_suspected)
        self.assertFalse(handle.lease_lost)
        self.assertEqual(backend.confirm_calls, 2)
        self.assertEqual(backend.touch_calls, 1)

    def test_lost_keeper_never_reacquires_or_calls_backend_again(self):
        class CountingFailBackend:
            def __init__(self):
                self.calls = 0

            def confirm(self, handle):
                self.calls += 1
                return False

            def touch(self, handle):
                self.calls += 1
                return False

        backend = CountingFailBackend()
        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=backend,
        )
        keeper = LeaseKeeper(
            backend,
            handle,
            KeeperConfig(retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        calls_after_loss = backend.calls
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        self.assertEqual(backend.calls, calls_after_loss)

    def test_keeper_reports_stopped_after_normal_release_not_lost(self):
        self.guard.release(self.handle)
        keeper = LeaseKeeper(self.backend, self.handle)
        self.assertEqual(keeper.run_once(), KeeperState.STOPPED)
        self.assertFalse(self.handle.lease_lost)
        self.assertTrue(keeper.is_stopped)
        self.assertFalse(keeper.is_held)

    def test_keeper_capacity_exhaustion_is_suspected_not_lost(self):
        class CapacityBackend:
            def confirm(self, handle):
                raise LeaseWatchdogCapacityExceeded('full')

            def touch(self, handle):
                return True

        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=CapacityBackend(),
        )
        keeper = LeaseKeeper(
            handle.backend,
            handle,
            KeeperConfig(retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.SUSPECTED)
        self.assertTrue(handle.lease_suspected)
        self.assertFalse(handle.lease_lost)

    def test_keeper_stopped_if_release_happens_between_confirm_and_touch(self):
        class ReleaseDuringTouchBackend:
            def confirm(self, handle):
                return True

            def touch(self, handle):
                handle.mark_released()
                return False

        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=ReleaseDuringTouchBackend(),
        )
        keeper = LeaseKeeper(
            handle.backend,
            handle,
            KeeperConfig(retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.STOPPED)
        self.assertFalse(handle.lease_lost)
        self.assertFalse(keeper.is_held)

    def test_sqlite_handle_operations_serialized_with_release(self):
        handle = self.handle
        entered = threading.Event()
        proceed = threading.Event()
        original = self.backend._fetch_record

        def slow_fetch(conn):
            entered.set()
            proceed.wait(2.0)
            return original(conn)

        result = {}
        with patch.object(self.backend, '_fetch_record', side_effect=slow_fetch):
            confirm_thread = threading.Thread(
                target=lambda: result.setdefault('value', self.backend.confirm(handle)),
                daemon=True,
            )
            confirm_thread.start()
            self.assertTrue(entered.wait(2.0))
            release_done = threading.Event()

            def do_release():
                self.backend.release(handle)
                release_done.set()

            release_thread = threading.Thread(target=do_release, daemon=True)
            release_thread.start()
            time.sleep(0.1)
            self.assertFalse(release_done.is_set())
            self.assertIsNotNone(handle.native)
            proceed.set()
            confirm_thread.join(timeout=3.0)
            release_thread.join(timeout=3.0)
            self.assertFalse(confirm_thread.is_alive())
            self.assertFalse(release_thread.is_alive())
            self.assertTrue(result.get('value'))
            self.assertTrue(handle.released)
            self.assertIsNone(handle.native)

    def test_keeper_thread_detects_lock_loss(self):
        keeper = LeaseKeeper(
            self.backend,
            self.handle,
            KeeperConfig(interval_sec=0.01, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        keeper.start()
        self.addCleanup(keeper.stop)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and keeper.state != KeeperState.HELD:
            time.sleep(0.01)
        self.assertEqual(keeper.state, KeeperState.HELD)
        with self.handle.operation_lock:
            self.handle.native.release()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and keeper.state != KeeperState.LOST:
            time.sleep(0.01)
        self.assertEqual(keeper.state, KeeperState.LOST)
        self.assertTrue(self.handle.lease_lost)


class ManagedStopGuardTests(unittest.TestCase):
    def setUp(self):
        self.handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='instance-1',
                fencing_token=7,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='sqlite_filelock',
                pid=1234,
                process_identity='win:filetime:123',
                host_id='win:test',
            ),
            backend=None,
        )
        self.launch = LaunchIdentity(
            instance_id='instance-1',
            pid=1234,
            process_identity='win:filetime:123',
            host_id='win:test',
            source=Source.WORKER,
            owner_type=OwnerType.MANAGED_WORKER,
        )

    def test_managed_running_stop_allowed_when_identity_and_process_match(self):
        decision = ManagedStopGuard.check(
            self.handle,
            self.launch,
            _alive_probe(),
            _effective(SchedulerState.RUNNING),
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason_code, ReasonCode.ALIVE_VERIFIED)

    def test_pid_reuse_identity_mismatch_rejects_stop(self):
        launch = LaunchIdentity(
            instance_id='instance-1',
            pid=1234,
            process_identity='win:filetime:999',
            host_id='win:test',
            source=Source.WORKER,
            owner_type=OwnerType.MANAGED_WORKER,
        )
        decision = ManagedStopGuard.check(
            self.handle,
            launch,
            _alive_probe(identity='win:filetime:999'),
            _effective(SchedulerState.RUNNING),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, ReasonCode.IDENTITY_MISMATCH)

    def test_dead_or_unknown_process_rejects_stop(self):
        for process_state, reason in (
            (ProcessState.DEAD, ReasonCode.IDENTITY_MISMATCH),
            (ProcessState.UNKNOWN, ReasonCode.PID_UNKNOWN),
        ):
            probe = ProcessProbe(process_state, reason)
            decision = ManagedStopGuard.check(
                self.handle,
                self.launch,
                probe,
                _effective(SchedulerState.RUNNING),
            )
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reason_code, reason)

    def test_stale_requires_explicit_manual_confirmation(self):
        stale = _effective(SchedulerState.STALE, ReasonCode.HEARTBEAT_STALE)
        without_confirm = ManagedStopGuard.check(self.handle, self.launch, _alive_probe(), stale, manual_confirmed=False)
        with_confirm = ManagedStopGuard.check(self.handle, self.launch, _alive_probe(), stale, manual_confirmed=True)
        self.assertFalse(without_confirm.allowed)
        self.assertTrue(with_confirm.allowed)

    def test_unknown_or_conflict_state_rejects_stop(self):
        for state in (SchedulerState.UNKNOWN, SchedulerState.CONFLICT, SchedulerState.STOPPED):
            decision = ManagedStopGuard.check(
                self.handle,
                self.launch,
                _alive_probe(),
                _effective(state, ReasonCode.PID_UNKNOWN),
            )
            self.assertFalse(decision.allowed)

    def test_released_handle_rejects_stop(self):
        self.handle.mark_released()
        decision = ManagedStopGuard.check(
            self.handle,
            self.launch,
            _alive_probe(),
            _effective(SchedulerState.RUNNING),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, ReasonCode.RELEASED)

    def test_mark_lost_after_release_is_ignored(self):
        handle = LeaseHandle(
            identity=SchedulerIdentity(
                instance_id='x',
                fencing_token=1,
                source=Source.WORKER,
                owner_type=OwnerType.MANAGED_WORKER,
                lease_backend='fake',
            ),
            backend=None,
        )
        handle.mark_released()
        self.assertFalse(handle.mark_lost(ReasonCode.LEASE_LOST))
        self.assertFalse(handle.lease_lost)
        self.assertTrue(handle.released)


if __name__ == '__main__':
    unittest.main()
