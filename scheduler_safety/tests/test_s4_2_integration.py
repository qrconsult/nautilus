from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scheduler_safety.config import LeaseMode, SchedulerSafetyConfig
from scheduler_safety.deployment import SQLiteDeploymentGuard, build_sqlite_domain_id
from scheduler_safety.guard import LaunchIdentity, StartRejected
from scheduler_safety.integration.channels import (
    CHANNEL_POLICIES,
    ChannelLeaseRuntime,
    SchedulerChannel,
    build_channel_request,
    build_channel_state_inputs,
    evaluate_managed_worker_stop,
    prepare_managed_worker_spawn,
    redeem_managed_worker,
)
from scheduler_safety.integration.onchain import (
    LeaseBoundOnchainRefresh,
    LeaseBoundOperationAborted,
)
from scheduler_safety.keeper import KeeperConfig
from scheduler_safety.lease import LeaseReserved, SQLiteLeaseBackend
from scheduler_safety.observability import (
    InMemorySafetyEventSink,
    SafetyEventType,
    SafetyStateSnapshot,
)
from scheduler_safety.process import ProcessIdentity
from scheduler_safety.resolver import (
    EffectiveState,
    HeartbeatSnapshot,
    StateInputs,
)
from scheduler_safety.schema import create_sqlite_schema
from scheduler_safety.types import (
    HeartbeatState,
    LeaseProbe,
    LeaseStatus,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerState,
    Source,
)

HOST = 'win:test-host'
DB_IDENTITY = 'win:filetime:100'


def _identity(pid=1234, process_identity=DB_IDENTITY):
    return ProcessIdentity(
        pid=pid,
        host_id=HOST,
        boot_id=None,
        process_identity=process_identity,
        process_started_at=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc),
    )


def _effective_running():
    return EffectiveState(
        state=SchedulerState.RUNNING,
        reason_code=ReasonCode.ALIVE_VERIFIED,
        heartbeat_state=HeartbeatState.FRESH,
        process_state=ProcessState.ALIVE,
        heartbeat_age_seconds=60.0,
        owner_type=OwnerType.MANAGED_WORKER,
        local=False,
        external=True,
        can_start=False,
        can_stop_local=False,
        can_stop_managed=True,
    )


class IntegrationChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'canonical.sqlite3'
        self.lock = self.root / 'scheduler_lease.lock'
        create_sqlite_schema(self.db)
        self.backend = SQLiteLeaseBackend(self.db, self.lock, create_schema=False)
        self.config = SchedulerSafetyConfig(
            lease_mode=LeaseMode.SQLITE_SINGLE_HOST,
            enrollment_complete=True,
        )
        self.domain = build_sqlite_domain_id(HOST, self.db, self.lock)
        self.deployment = SQLiteDeploymentGuard.check(
            self.config,
            db_engine='sqlite',
            db_path=self.db,
            lock_path=self.lock,
            host_id=HOST,
            current_host_id_value=HOST,
            source='worker',
            expected_domain_id=self.domain,
        )
        self.assertTrue(self.deployment.allowed)
        self.sink = InMemorySafetyEventSink()
        self.identity = _identity()
        self._handles = []

    def tearDown(self):
        for handle in reversed(self._handles):
            try:
                self.backend.release(handle)
            except Exception:
                pass

    def _runtime(self, channel, *, start_keeper=False, state_inputs=None, config=None, deployment=None):
        cfg = config or self.config
        dep = deployment or self.deployment
        request = build_channel_request(
            channel,
            identity=self.identity,
            lease_domain_id=self.domain if dep.allowed else None,
        )
        inputs = state_inputs or build_channel_state_inputs(cfg, self.backend)
        return ChannelLeaseRuntime(
            channel,
            config=cfg,
            backend=self.backend,
            deployment=dep,
            request=request,
            state_inputs=inputs,
            start_keeper=start_keeper,
            event_sink=self.sink,
        )

    def _clean_inputs(self, **overrides):
        values = dict(
            heartbeat=None,
            lease_probe=self.backend.probe(),
            process_probe=None,
            enrollment_complete=True,
            legacy_evidence=(),
        )
        values.update(overrides)
        return StateInputs(**values)

    def test_all_allowed_channel_policies_acquire_release_and_emit_events(self):
        channels = [
            SchedulerChannel.CLI_RUN_SCHEDULER,
            SchedulerChannel.CLI_ONCE,
            SchedulerChannel.START_DEV,
            SchedulerChannel.RUNTIME_MANAGER,
            SchedulerChannel.LABJOB_SCHEDULER_ONCE,
        ]
        for channel in channels:
            with self.subTest(channel=channel):
                runtime = self._runtime(channel)
                with runtime as handle:
                    self._handles.append(handle)
                    self.assertTrue(runtime.verify_cycle())
                    self.assertEqual(handle.identity.lease_domain_id, self.domain)
                    policy = CHANNEL_POLICIES[channel]
                    self.assertEqual(handle.identity.source, policy.source)
                    self.assertEqual(handle.identity.owner_type, policy.owner_type)
                self.assertFalse(self.backend.probe().lock_held)
                self.assertTrue(handle.released)
        event_types = [event.event_type for event in self.sink.events]
        self.assertEqual(event_types.count(SafetyEventType.LEASE_ACQUIRED), len(channels))
        self.assertEqual(event_types.count(SafetyEventType.LEASE_RELEASED), len(channels))

    def test_one_shot_releases_lease_on_exception(self):
        runtime = self._runtime(SchedulerChannel.CLI_ONCE)
        handle = None
        with self.assertRaises(RuntimeError):
            with runtime as handle:
                self._handles.append(handle)
                raise RuntimeError('cycle failed')
        self.assertIsNotNone(handle)
        self.assertTrue(handle.released)
        self.assertFalse(self.backend.probe().lock_held)

    def test_enrollment_false_rejects_start_without_lease(self):
        cfg = SchedulerSafetyConfig(lease_mode=LeaseMode.SQLITE_SINGLE_HOST, enrollment_complete=False)
        deployment = SQLiteDeploymentGuard.check(
            cfg,
            db_engine='sqlite',
            db_path=self.db,
            lock_path=self.lock,
            host_id=HOST,
            current_host_id_value=HOST,
            source='worker',
            expected_domain_id=self.domain,
        )
        runtime = self._runtime(
            SchedulerChannel.CLI_RUN_SCHEDULER,
            config=cfg,
            deployment=deployment,
            state_inputs=self._clean_inputs(enrollment_complete=False),
        )
        with self.assertRaises(StartRejected) as ctx:
            runtime.acquire()
        self.assertEqual(ctx.exception.reason_code, ReasonCode.ENROLLMENT_INCOMPLETE)
        self.assertFalse(self.backend.probe().lock_held)
        self.assertTrue(any(e.event_type == SafetyEventType.START_REJECTED for e in self.sink.events))

    def test_docker_and_ensure_scheduler_running_are_explicitly_disabled(self):
        for channel in (SchedulerChannel.DOCKER, SchedulerChannel.ENSURE_SCHEDULER_RUNNING):
            with self.subTest(channel=channel):
                self.assertFalse(CHANNEL_POLICIES[channel].allowed_sqlite)
                runtime = ChannelLeaseRuntime(
                    channel,
                    config=self.config,
                    backend=self.backend,
                    deployment=self.deployment,
                    request=None,
                    state_inputs=None,
                    event_sink=self.sink,
                )
                with self.assertRaises(StartRejected) as ctx:
                    runtime.acquire()
                self.assertEqual(ctx.exception.reason_code, ReasonCode.CHANNEL_DISABLED)
                self.assertFalse(self.backend.probe().lock_held)
                with self.assertRaises(StartRejected):
                    build_channel_request(channel, identity=self.identity, lease_domain_id=self.domain)

    def test_conflict_unknown_and_stale_rejected_for_channel(self):
        # UNKNOWN: authority probe unavailable.
        probe_unknown = LeaseProbe(
            backend='sqlite_filelock',
            authority_available=False,
            lock_held=False,
            row=None,
            reason_code=ReasonCode.LEASE_PROBE_FAILED,
        )
        runtime = self._runtime(
            SchedulerChannel.CLI_RUN_SCHEDULER,
            state_inputs=self._clean_inputs(lease_probe=probe_unknown),
        )
        with self.assertRaises(StartRejected) as ctx:
            runtime.acquire()
        self.assertEqual(ctx.exception.reason_code, ReasonCode.LEASE_PROBE_FAILED)

        # CONFLICT: local + external ambiguity.
        runtime = self._runtime(
            SchedulerChannel.CLI_RUN_SCHEDULER,
            state_inputs=self._clean_inputs(
                lease_probe=self.backend.probe(),
                conflict=True,
                conflict_reason=ReasonCode.CONFLICT_LOCAL_EXTERNAL,
            ),
        )
        with self.assertRaises(StartRejected) as ctx:
            runtime.acquire()
        self.assertEqual(ctx.exception.reason_code, ReasonCode.CONFLICT_LOCAL_EXTERNAL)

        # STALE: real active handle + stale heartbeat + alive process.
        holder = self.backend.acquire(build_channel_request(
            SchedulerChannel.CLI_RUN_SCHEDULER,
            identity=self.identity,
            lease_domain_id=self.domain,
        ))
        self._handles.append(holder)
        stale_hb = HeartbeatSnapshot(
            last_seen=datetime.now(timezone.utc) - timedelta(minutes=30),
            instance_id=holder.identity.instance_id,
            fencing_token=holder.identity.fencing_token,
            enrollment_version='scheduler-safety-v1',
        )
        stale_inputs = build_channel_state_inputs(
            self.config,
            self.backend,
            heartbeat=stale_hb,
            process_probe=ProcessProbe(ProcessState.ALIVE, ReasonCode.ALIVE_VERIFIED),
        )
        runtime = self._runtime(
            SchedulerChannel.CLI_RUN_SCHEDULER,
            state_inputs=stale_inputs,
        )
        with self.assertRaises(StartRejected) as ctx:
            runtime.acquire()
        self.assertEqual(ctx.exception.reason_code, ReasonCode.HEARTBEAT_STALE)

    def test_managed_worker_reservation_redeem_and_ownership_stop(self):
        state_inputs = self._clean_inputs()
        prepared = prepare_managed_worker_spawn(
            config=self.config,
            backend=self.backend,
            deployment=self.deployment,
            identity=self.identity,
            lease_domain_id=self.domain,
            state_inputs=state_inputs,
            launcher_pid=111,
            event_sink=self.sink,
        )
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.RESERVED)
        with self.assertRaises(LeaseReserved):
            self.backend.acquire(build_channel_request(
                SchedulerChannel.CLI_RUN_SCHEDULER,
                identity=self.identity,
                lease_domain_id=self.domain,
            ))

        child_identity = _identity(pid=4321, process_identity='win:filetime:101')
        handle = redeem_managed_worker(
            prepared,
            config=self.config,
            backend=self.backend,
            identity=child_identity,
            lease_domain_id=self.domain,
            event_sink=self.sink,
        )
        self._handles.append(handle)
        self.assertEqual(handle.identity.pid, 4321)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

        launch = LaunchIdentity(
            instance_id=handle.identity.instance_id,
            pid=handle.identity.pid,
            process_identity=handle.identity.process_identity,
            host_id=handle.identity.host_id,
            source=Source.WORKER,
            owner_type=OwnerType.MANAGED_WORKER,
        )
        allowed = evaluate_managed_worker_stop(
            handle,
            launch,
            ProcessProbe(ProcessState.ALIVE, ReasonCode.ALIVE_VERIFIED, observed_identity='win:filetime:101'),
            _effective_running(),
            event_sink=self.sink,
        )
        self.assertTrue(allowed.allowed)

        wrong = LaunchIdentity(
            instance_id=handle.identity.instance_id,
            pid=9999,
            process_identity='win:filetime:999',
            host_id=handle.identity.host_id,
            source=Source.WORKER,
            owner_type=OwnerType.MANAGED_WORKER,
        )
        denied = evaluate_managed_worker_stop(
            handle,
            wrong,
            ProcessProbe(ProcessState.ALIVE, ReasonCode.ALIVE_VERIFIED),
            _effective_running(),
            event_sink=self.sink,
        )
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason_code, ReasonCode.IDENTITY_MISMATCH)
        self.assertTrue(any(e.event_type == SafetyEventType.OWNERSHIP_MISMATCH for e in self.sink.events))

    def test_long_running_session_starts_and_stops_keeper(self):
        runtime = self._runtime(
            SchedulerChannel.RUNTIME_MANAGER,
            start_keeper=True,
        )
        # Use a fast keeper config only for this test; default config remains unchanged.
        runtime.keeper_config = KeeperConfig(interval_sec=0.02, retry_delay_sec=0.0, max_attempts_per_tick=2)
        handle = runtime.acquire()
        self._handles.append(handle)
        keeper = runtime.keeper
        self.assertIsNotNone(keeper)
        self.assertIsNotNone(keeper._thread)
        self.assertTrue(keeper._thread.is_alive())
        runtime.release()
        self.assertTrue(handle.released)
        self.assertFalse(self.backend.probe().lock_held)
        self.assertFalse(keeper._thread.is_alive())

    def test_onchain_refresh_checks_lease_before_network_write_and_never_retries(self):
        runtime = self._runtime(SchedulerChannel.CLI_RUN_SCHEDULER)
        handle = runtime.acquire()
        self._handles.append(handle)
        cache = self.root / 'onchain_cache.json'
        original = {'updated_at': 'old'}
        cache.write_text('{"updated_at":"old"}', encoding='utf-8')

        refresh = LeaseBoundOnchainRefresh(runtime.guard, handle, event_sink=self.sink)
        fetch_calls = []
        write_calls = []
        replace_calls = []

        def network_call():
            fetch_calls.append(1)
            return {'updated_at': 'new'}

        def write_call(payload):
            write_calls.append(payload)
            tmp = cache.with_suffix('.json.tmp')
            tmp.write_text('{"updated_at":"new"}', encoding='utf-8')
            with patch('os.replace', side_effect=lambda *a, **k: replace_calls.append(a)):
                import os
                os.replace(tmp, cache)

        self.assertTrue(refresh.run_once(network_call, write_call))
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(len(write_calls), 1)
        self.assertEqual(len(replace_calls), 1)

        # Lease loss before network: no fetch, no write.
        with handle.operation_lock:
            handle.native.release()
            handle.native = None
        refresh2 = LeaseBoundOnchainRefresh(runtime.guard, handle, event_sink=self.sink)
        fetch_before = len(fetch_calls)
        write_before = len(write_calls)
        self.assertFalse(refresh2.run_once(network_call, write_call))
        self.assertEqual(len(fetch_calls), fetch_before)
        self.assertEqual(len(write_calls), write_before)
        self.assertTrue(refresh2.aborted)
        self.assertFalse(refresh2.run_once(network_call, write_call))
        self.assertEqual(len(fetch_calls), fetch_before)
        self.assertTrue(any(e.event_type == SafetyEventType.ONCHAIN_ABORTED for e in self.sink.events))

    def test_onchain_lease_loss_between_fetch_and_write_blocks_replace(self):
        runtime = self._runtime(SchedulerChannel.CLI_RUN_SCHEDULER)
        handle = runtime.acquire()
        self._handles.append(handle)
        cache = self.root / 'onchain_cache.json'
        cache.write_text('original', encoding='utf-8')
        refresh = LeaseBoundOnchainRefresh(runtime.guard, handle, event_sink=self.sink)
        replace_calls = []
        writes = []

        def network_call():
            with handle.operation_lock:
                handle.native.release()
                handle.native = None
            return 'new'

        def write_call(payload):
            writes.append(payload)
            tmp = cache.with_suffix('.tmp')
            tmp.write_text(payload, encoding='utf-8')
            with patch('os.replace', side_effect=lambda *a, **k: replace_calls.append(a)):
                import os
                os.replace(tmp, cache)

        self.assertFalse(refresh.run_once(network_call, write_call))
        self.assertEqual(replace_calls, [])
        self.assertEqual(writes, [])
        self.assertEqual(cache.read_text(encoding='utf-8'), 'original')
        self.assertTrue(refresh.aborted)

    def test_onchain_api_fetch_raises_when_lease_lost(self):
        runtime = self._runtime(SchedulerChannel.CLI_RUN_SCHEDULER)
        handle = runtime.acquire()
        self._handles.append(handle)
        refresh = LeaseBoundOnchainRefresh(runtime.guard, handle)
        with handle.operation_lock:
            handle.native.release()
            handle.native = None
        with self.assertRaises(LeaseBoundOperationAborted):
            refresh.fetch(lambda: 'network')

    def test_safety_state_snapshot_exposes_reason_and_capabilities(self):
        effective = _effective_running()
        snap = SafetyStateSnapshot.from_effective_state(
            effective,
            channel='cli_run_scheduler',
            lease_domain_id=self.domain,
        )
        self.assertEqual(snap.state, SchedulerState.RUNNING)
        self.assertEqual(snap.reason_code, ReasonCode.ALIVE_VERIFIED.value)
        self.assertTrue(snap.external)
        self.assertFalse(snap.local)
        self.assertTrue(snap.can_stop_managed)
        self.assertEqual(snap.lease_domain_id, self.domain)


if __name__ == '__main__':
    unittest.main()
