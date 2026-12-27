from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from scheduler_safety.resolver import (
    EffectiveStateResolver,
    HeartbeatSnapshot,
    LaunchFileEvidence,
    StateInputs,
    detect_legacy_evidence,
)
from scheduler_safety.types import (
    HeartbeatState,
    LeaseProbe,
    LeaseStatus,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerLeaseRecord,
    SchedulerState,
    Source,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def _row(
    *,
    status=LeaseStatus.ACTIVE,
    owner=OwnerType.MANAGED_WORKER,
    source=Source.WORKER,
    instance_id='instance-1',
    token=7,
    reserved_until=None,
):
    return SchedulerLeaseRecord(
        key='market_data_scheduler',
        backend='sqlite_filelock',
        status=status,
        owner_instance_id=instance_id if status != LeaseStatus.RELEASED else None,
        fencing_token=token,
        source=source,
        owner_type=owner if status != LeaseStatus.RELEASED else None,
        enrollment_version='scheduler-safety-v1',
        pid=1234 if owner != OwnerType.DOCKER else None,
        process_identity='win:filetime:100' if owner != OwnerType.DOCKER else None,
        process_started_at=NOW,
        host_id='win:test' if owner != OwnerType.DOCKER else 'docker:container',
        boot_id=None,
        instance_started_at=NOW,
        acquired_at=NOW,
        reserved_until=reserved_until,
        launcher_pid=1,
        heartbeat_at=NOW,
        released_at=None,
        release_reason=None,
        updated_at=NOW,
    )


def _probe(*, lock_held=False, row=None, authority=True, reason=None):
    return LeaseProbe(
        backend='sqlite_filelock',
        authority_available=authority,
        lock_held=lock_held,
        row=row,
        reason_code=reason,
    )


def _heartbeat(age_minutes=1.0, *, present=True, with_identity=True):
    if not present:
        return None
    return HeartbeatSnapshot(
        last_seen=NOW - timedelta(minutes=age_minutes),
        source='worker' if with_identity else 'worker',
        instance_id='instance-1' if with_identity else None,
        fencing_token=7 if with_identity else None,
        process_identity='win:filetime:100' if with_identity else None,
        host_id='win:test' if with_identity else None,
        enrollment_version='scheduler-safety-v1' if with_identity else None,
    )


def _process(state):
    if state is None:
        return None
    reason = {
        ProcessState.ALIVE: ReasonCode.ALIVE_VERIFIED,
        ProcessState.DEAD: ReasonCode.NO_SUCH_PROCESS,
        ProcessState.UNKNOWN: ReasonCode.PID_UNKNOWN,
        ProcessState.NOT_APPLICABLE: ReasonCode.NOT_OBSERVABLE,
    }[state]
    return ProcessProbe(state=state, reason_code=reason)


class EffectiveStateResolverTests(unittest.TestCase):
    def setUp(self):
        self.resolver = EffectiveStateResolver()

    def resolve(self, *, heartbeat='default', lease_probe, process_state=None, **kwargs):
        if heartbeat == 'default':
            heartbeat = _heartbeat(1.0)
        inputs = StateInputs(
            heartbeat=heartbeat,
            lease_probe=lease_probe,
            process_probe=_process(process_state),
            enrollment_complete=kwargs.pop('enrollment_complete', True),
            deployment_mismatch=kwargs.pop('deployment_mismatch', False),
            legacy_evidence=tuple(kwargs.pop('legacy_evidence', ())),
            conflict=kwargs.pop('conflict', False),
            conflict_reason=kwargs.pop('conflict_reason', None),
            now=kwargs.pop('now', NOW),
        )
        return self.resolver.resolve(inputs)

    def test_clean_missing_heartbeat_and_free_lease_is_stopped(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=None),
            enrollment_complete=True,
        )
        self.assertEqual(result.state, SchedulerState.STOPPED)
        self.assertEqual(result.reason_code, ReasonCode.CLEAN)
        self.assertEqual(result.heartbeat_state, HeartbeatState.MISSING)
        self.assertTrue(result.can_start)
        self.assertFalse(result.can_stop_local)
        self.assertFalse(result.can_stop_managed)

    def test_enrollment_incomplete_never_gives_stopped_or_can_start(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=None),
            enrollment_complete=False,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.ENROLLMENT_INCOMPLETE)
        self.assertFalse(result.can_start)

    def test_deployment_mismatch_is_unknown(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=None),
            deployment_mismatch=True,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.DEPLOYMENT_MISMATCH)
        self.assertFalse(result.can_start)

    def test_probe_unavailable_is_unknown(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(authority=False, reason=ReasonCode.LEASE_PROBE_FAILED),
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LEASE_PROBE_FAILED)
        self.assertFalse(result.can_start)

    def test_conflict_blocks_actions(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.ALIVE,
            conflict=True,
            conflict_reason=ReasonCode.CONFLICT_LOCAL_EXTERNAL,
        )
        self.assertEqual(result.state, SchedulerState.CONFLICT)
        self.assertEqual(result.reason_code, ReasonCode.CONFLICT_LOCAL_EXTERNAL)
        self.assertFalse(result.can_start)
        self.assertFalse(result.can_stop_local)
        self.assertFalse(result.can_stop_managed)

    def test_legacy_stale_and_process_alive_is_stale_legacy_no_lease(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0, with_identity=False),
            lease_probe=_probe(row=None),
            process_state=ProcessState.ALIVE,
            legacy_evidence=('heartbeat_without_lease',),
        )
        self.assertEqual(result.state, SchedulerState.STALE)
        self.assertEqual(result.reason_code, ReasonCode.LEGACY_NO_LEASE)
        self.assertFalse(result.can_start)

    def test_legacy_without_alive_stale_evidence_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0, with_identity=False),
            lease_probe=_probe(row=None),
            process_state=ProcessState.DEAD,
            legacy_evidence=('heartbeat_without_lease',),
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LEGACY_NO_LEASE)
        self.assertFalse(result.can_start)

    def test_local_running_fresh_alive(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=True, row=_row(owner=OwnerType.LOCAL, source=Source.IN_APP)),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.RUNNING)
        self.assertEqual(result.reason_code, ReasonCode.ALIVE_VERIFIED)
        self.assertEqual(result.heartbeat_state, HeartbeatState.FRESH)
        self.assertEqual(result.process_state, ProcessState.ALIVE)
        self.assertTrue(result.local)
        self.assertFalse(result.external)
        self.assertFalse(result.can_start)
        self.assertTrue(result.can_stop_local)
        self.assertFalse(result.can_stop_managed)

    def test_managed_worker_running_fresh_alive(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.RUNNING)
        self.assertTrue(result.external)
        self.assertFalse(result.local)
        self.assertFalse(result.can_start)
        self.assertFalse(result.can_stop_local)
        self.assertTrue(result.can_stop_managed)

    def test_docker_running_requires_fresh_heartbeat_and_lease(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=True, row=_row(owner=OwnerType.DOCKER, source=Source.DOCKER)),
            process_state=ProcessState.NOT_APPLICABLE,
        )
        self.assertEqual(result.state, SchedulerState.RUNNING)
        self.assertTrue(result.external)
        self.assertFalse(result.can_stop_local)
        self.assertFalse(result.can_stop_managed)

    def test_managed_stale_and_alive_is_stale_manual_stop_capability(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.STALE)
        self.assertEqual(result.heartbeat_state, HeartbeatState.STALE)
        self.assertFalse(result.can_start)
        self.assertTrue(result.can_stop_managed)

    def test_local_stale_and_alive_allows_only_local_stop(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=True, row=_row(owner=OwnerType.LOCAL, source=Source.IN_APP)),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.STALE)
        self.assertTrue(result.can_stop_local)
        self.assertFalse(result.can_stop_managed)

    def test_stale_with_unknown_process_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.UNKNOWN,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.PID_UNKNOWN)
        self.assertFalse(result.can_start)
        self.assertFalse(result.can_stop_managed)

    def test_fresh_with_dead_process_is_unknown_not_running(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.DEAD,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HEARTBEAT_PROCESS_MISMATCH)
        self.assertFalse(result.can_start)

    def test_missing_with_alive_process_is_unknown(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HEARTBEAT_MISSING_PROCESS_ALIVE)
        self.assertFalse(result.can_start)

    def test_stale_with_dead_process_while_lock_held_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=True, row=_row()),
            process_state=ProcessState.DEAD,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HEARTBEAT_PROCESS_CONTRADICTION)
        self.assertFalse(result.can_start)

    def test_lock_held_without_row_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=True, row=None),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LEASE_RECORD_MISSING)

    def test_orphaned_active_with_stale_and_dead_process_is_stopped(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=False, row=_row()),
            process_state=ProcessState.DEAD,
        )
        self.assertEqual(result.state, SchedulerState.STOPPED)
        self.assertEqual(result.reason_code, ReasonCode.CLEAN_AFTER_CRASH)
        self.assertTrue(result.can_start)
        self.assertFalse(result.can_stop_managed)

    def test_orphaned_active_with_alive_process_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=False, row=_row()),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LEASE_LOST_PROCESS_ALIVE)
        self.assertFalse(result.can_start)

    def test_orphaned_active_with_fresh_heartbeat_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(lock_held=False, row=_row()),
            process_state=ProcessState.DEAD,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HEARTBEAT_WITHOUT_LEASE)
        self.assertFalse(result.can_start)

    def test_orphaned_active_with_unknown_process_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(lock_held=False, row=_row()),
            process_state=ProcessState.UNKNOWN,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.PID_UNKNOWN)

    def test_reserved_row_is_unknown_and_blocks_start(self):
        reservation = _row(status=LeaseStatus.RESERVED, reserved_until=NOW + timedelta(seconds=30))
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=reservation),
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LAUNCH_RESERVATION_ACTIVE)
        self.assertFalse(result.can_start)

    def test_expired_reserved_row_is_unknown_not_stopped(self):
        expired = _row(status=LeaseStatus.RESERVED, reserved_until=NOW - timedelta(seconds=1))
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=expired),
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LAUNCH_RESERVATION_EXPIRED)
        self.assertFalse(result.can_start)

    def test_released_row_missing_heartbeat_is_stopped(self):
        result = self.resolve(
            heartbeat=None,
            lease_probe=_probe(row=_row(status=LeaseStatus.RELEASED)),
        )
        self.assertEqual(result.state, SchedulerState.STOPPED)
        self.assertTrue(result.can_start)

    def test_released_row_fresh_heartbeat_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(1.0),
            lease_probe=_probe(row=_row(status=LeaseStatus.RELEASED)),
            process_state=ProcessState.DEAD,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HEARTBEAT_WITHOUT_LEASE)

    def test_released_row_stale_alive_process_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(30.0),
            lease_probe=_probe(row=_row(status=LeaseStatus.RELEASED)),
            process_state=ProcessState.ALIVE,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.LEASE_LOST_PROCESS_ALIVE)

    def test_clock_skew_future_heartbeat_is_unknown(self):
        result = self.resolve(
            heartbeat=_heartbeat(-30.0),
            lease_probe=_probe(row=None),
            enrollment_complete=True,
        )
        self.assertEqual(result.state, SchedulerState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.CLOCK_SKEW)
        self.assertFalse(result.can_start)


class LegacyEvidenceDetectorTests(unittest.TestCase):
    def test_heartbeat_without_lease_identity_is_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=_heartbeat(1.0, with_identity=False),
            lease_probe=_probe(lock_held=True, row=_row()),
            now=NOW,
        )
        self.assertIn('heartbeat_without_lease', evidence)

    def test_matching_heartbeat_and_active_lease_are_not_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=_heartbeat(1.0, with_identity=True),
            lease_probe=_probe(lock_held=True, row=_row()),
            now=NOW,
        )
        self.assertNotIn('heartbeat_without_lease', evidence)
        self.assertNotIn('launch_file_without_lease', evidence)

    def test_stale_heartbeat_with_identity_but_no_lock_is_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=_heartbeat(30.0, with_identity=True),
            lease_probe=_probe(lock_held=False, row=_row(status=LeaseStatus.RELEASED)),
            now=NOW,
        )
        self.assertIn('heartbeat_without_lease', evidence)

    def test_launch_file_without_matching_lease_is_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=None,
            lease_probe=_probe(row=None),
            launch_file=LaunchFileEvidence(exists=True, instance_id='old-instance', launch_state='STARTING'),
            now=NOW,
        )
        self.assertIn('launch_file_without_lease', evidence)

    def test_launch_file_matching_orphaned_active_row_is_not_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=None,
            lease_probe=_probe(lock_held=False, row=_row(status=LeaseStatus.ACTIVE)),
            launch_file=LaunchFileEvidence(exists=True, instance_id='instance-1', launch_state='ACTIVE'),
            now=NOW,
        )
        self.assertNotIn('launch_file_without_lease', evidence)

    def test_launch_file_matching_active_lease_is_not_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=_heartbeat(1.0, with_identity=True),
            lease_probe=_probe(lock_held=True, row=_row()),
            launch_file=LaunchFileEvidence(exists=True, instance_id='instance-1', launch_state='ACTIVE'),
            now=NOW,
        )
        self.assertEqual(evidence, ())

    def test_expired_reservation_is_legacy(self):
        evidence = detect_legacy_evidence(
            heartbeat=None,
            lease_probe=_probe(row=_row(status=LeaseStatus.RESERVED, reserved_until=NOW - timedelta(seconds=1))),
            now=NOW,
        )
        self.assertIn('launch_reservation_expired', evidence)


if __name__ == '__main__':
    unittest.main()
