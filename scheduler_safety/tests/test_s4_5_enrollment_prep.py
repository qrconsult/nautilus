from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scheduler_safety.config import LeaseMode, SchedulerSafetyConfig
from scheduler_safety.deployment import SQLiteDeploymentGuard, build_sqlite_domain_id
from scheduler_safety.guard import StartRejected
from scheduler_safety.integration.api import serialize_scheduler_state
from scheduler_safety.integration.channels import (
    ChannelLeaseRuntime,
    SchedulerChannel,
    build_channel_request,
    prepare_managed_worker_spawn,
)
from scheduler_safety.process import ProcessIdentity
from scheduler_safety.resolver import (
    EffectiveStateResolver,
    HeartbeatSnapshot,
    StateInputs,
)
from scheduler_safety.schema import create_sqlite_schema
from scheduler_safety.lease import SQLiteLeaseBackend
from scheduler_safety.types import OwnerType, ProcessProbe, ProcessState, ReasonCode, SchedulerState, Source

HOST = 'win:test-staged-host'
IDENTITY = 'win:filetime:555'


def _config(enrollment: bool) -> SchedulerSafetyConfig:
    return SchedulerSafetyConfig(
        lease_mode=LeaseMode.SQLITE_SINGLE_HOST,
        enrollment_complete=enrollment,
    )


def _deployment(config, db_path, lock_path, source='worker'):
    domain = build_sqlite_domain_id(HOST, db_path, lock_path)
    res = SQLiteDeploymentGuard.check(
        config,
        db_engine='sqlite',
        db_path=db_path,
        lock_path=lock_path,
        host_id=HOST,
        current_host_id_value=HOST,
        source=source,
        expected_domain_id=domain,
    )
    assert res.allowed
    return res, domain


def _identity():
    return ProcessIdentity(
        pid=1234, host_id=HOST, boot_id=None, process_identity=IDENTITY,
        process_started_at=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc),
    )


def test_staged_enrollment_false_rejects_all_start_channels():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / 'lease.sqlite3'
        lock_path = root / 'scheduler_lease.lock'
        create_sqlite_schema(db_path)
        backend = SQLiteLeaseBackend(db_path, lock_path, create_schema=False)
        cfg = _config(enrollment=False)
        dep, domain = _deployment(cfg, db_path, lock_path)
        identity = _identity()
        clean_inputs = StateInputs(
            heartbeat=None,
            lease_probe=backend.probe(),
            process_probe=None,
            enrollment_complete=False,
            legacy_evidence=(),
        )
        start_channels = (
            SchedulerChannel.CLI_RUN_SCHEDULER,
            SchedulerChannel.CLI_ONCE,
            SchedulerChannel.START_DEV,
            SchedulerChannel.RUNTIME_MANAGER,
            SchedulerChannel.LABJOB_SCHEDULER_ONCE,
        )
        for channel in start_channels:
            request = build_channel_request(
                channel, identity=identity, lease_domain_id=domain,
            )
            runtime = ChannelLeaseRuntime(
                channel, config=cfg, backend=backend, deployment=dep,
                request=request, state_inputs=clean_inputs, start_keeper=False,
            )
            with pytest.raises(StartRejected) as exc:
                runtime.acquire()
            assert exc.value.reason_code == ReasonCode.ENROLLMENT_INCOMPLETE
            assert not backend.probe().lock_held

        with pytest.raises(StartRejected) as exc:
            prepare_managed_worker_spawn(
                config=cfg,
                backend=backend,
                deployment=dep,
                identity=identity,
                lease_domain_id=domain,
                state_inputs=clean_inputs,
                launcher_pid=1234,
            )
        assert exc.value.reason_code == ReasonCode.ENROLLMENT_INCOMPLETE
        assert not backend.probe().lock_held


def test_staged_legacy_heartbeat_is_not_lease_owner_or_running():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / 'lease.sqlite3'
        lock_path = root / 'scheduler_lease.lock'
        create_sqlite_schema(db_path)
        backend = SQLiteLeaseBackend(db_path, lock_path, create_schema=False)
        cfg = _config(enrollment=False)
        dep, _ = _deployment(cfg, db_path, lock_path)
        legacy_heartbeat = HeartbeatSnapshot(
            last_seen=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
            source='worker',
            instance_id=None,
            fencing_token=None,
            process_identity=None,
            host_id=None,
            enrollment_version=None,
            state='running',
        )
        inputs = StateInputs(
            heartbeat=legacy_heartbeat,
            lease_probe=backend.probe(),
            process_probe=ProcessProbe(ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS),
            enrollment_complete=False,
            legacy_evidence=('heartbeat_without_lease',),
        )
        effective = EffectiveStateResolver().resolve(inputs)
        assert effective.state == SchedulerState.UNKNOWN
        assert effective.state != SchedulerState.RUNNING
        assert effective.reason_code == ReasonCode.LEGACY_NO_LEASE
        assert effective.can_start is False
        payload = serialize_scheduler_state(effective, dep, cfg)
        assert payload['running'] is False
        assert payload['state'] == 'UNKNOWN'
        assert payload['owner'] == OwnerType.NONE.value


def test_missing_lease_is_stopped_not_successful_running():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / 'lease.sqlite3'
        lock_path = root / 'scheduler_lease.lock'
        create_sqlite_schema(db_path)
        backend = SQLiteLeaseBackend(db_path, lock_path, create_schema=False)
        cfg = _config(enrollment=True)
        dep, _ = _deployment(cfg, db_path, lock_path)
        inputs = StateInputs(
            heartbeat=None,
            lease_probe=backend.probe(),
            process_probe=None,
            enrollment_complete=True,
            legacy_evidence=(),
        )
        effective = EffectiveStateResolver().resolve(inputs)
        assert effective.state == SchedulerState.STOPPED
        assert effective.reason_code == ReasonCode.CLEAN
        assert effective.can_start is True
        payload = serialize_scheduler_state(effective, dep, cfg)
        assert payload['running'] is False
        assert payload['state'] == 'STOPPED'
        assert payload['can_start'] is True
