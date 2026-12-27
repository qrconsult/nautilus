from __future__ import annotations

import io
import json
import os
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.core import scheduler_worker
from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data import onchain_dca
from apps.market_data.management.commands import run_scheduler as run_scheduler_cmd
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import LabJob
from scheduler_safety.config import ENROLLMENT_ENV, LEASE_MODE_ENV
from scheduler_safety.guard import StartRejected
from scheduler_safety.integration import runtime as safety_runtime
from scheduler_safety.integration.channels import SchedulerChannel
from scheduler_safety.integration.context import (
    LeaseAbortedError,
    active_lease_scope,
    require_lease_checkpoint,
)
from scheduler_safety.integration.onchain import (
    LeaseBoundOnchainRefresh,
    LeaseBoundOperationAborted,
)
from scheduler_safety.integration.runtime import (
    prepare_managed_worker_launch,
    redeem_managed_worker_session,
)
from scheduler_safety.lease import SQLiteLeaseBackend
from scheduler_safety.schema import create_sqlite_schema
from scheduler_safety.types import LeaseStatus, OwnerType, ReasonCode, Source


class SchedulerSafetyIntegrationMixin:
    """Isolated temp SQLite lease DB, temp lock/launch files, no prod paths."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.lease_db = self.root / 'lease.sqlite3'
        create_sqlite_schema(self.lease_db)
        self.lock_path = self.root / 'scheduler_lease.lock'
        self.launch_path = self.root / 'scheduler_worker.json'
        self.log_path = self.root / 'scheduler_worker.log'
        self.launch_lock_path = self.root / 'scheduler_worker.lock'
        self.backend = SQLiteLeaseBackend(
            self.lease_db, self.lock_path, create_schema=False,
        )
        self._sessions = []
        patches = (
            patch.dict(os.environ, {}, clear=False),
            patch.object(safety_runtime, 'get_db_path', lambda: self.lease_db),
            patch.object(safety_runtime, 'get_lock_path', lambda: self.lock_path),
            patch.object(safety_runtime, 'get_launch_path', lambda: self.launch_path),
            patch.object(scheduler_worker, 'LAUNCH_FILE', self.launch_path),
            patch.object(scheduler_worker, 'LAUNCH_LOCK_FILE', self.launch_lock_path),
            patch.object(scheduler_worker, 'LOG_FILE', self.log_path),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        for session in reversed(self._sessions):
            try:
                session.release()
            except Exception:
                pass
        super().tearDown()

    def enable_safety(self, *, enrollment: bool = True, source: str | None = None):
        env = {
            LEASE_MODE_ENV: 'sqlite_single_host',
            ENROLLMENT_ENV: '1' if enrollment else '0',
        }
        if source is not None:
            env['NAUTILUS_SCHEDULER_SOURCE'] = source
        patcher = patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def disable_safety(self):
        for key in (LEASE_MODE_ENV, ENROLLMENT_ENV):
            os.environ.pop(key, None)

    def open_session(self, channel=SchedulerChannel.CLI_RUN_SCHEDULER):
        session = safety_runtime.open_channel_session(channel)
        session.acquire()
        self._sessions.append(session)
        return session

    def set_heartbeat(self, identity, *, last_seen=None, source='worker', pid=None, extra=None):
        details = {
            'state': 'ok',
            'source': source,
            'pid': identity.pid if pid is None else pid,
            'instance_id': identity.instance_id,
            'fencing_token': identity.fencing_token,
            'enrollment_version': identity.enrollment_version,
            'lease_domain_id': identity.lease_domain_id,
            'process_identity': identity.process_identity,
            'host_id': identity.host_id,
        }
        if extra:
            details.update(extra)
        SystemHeartbeat.objects.update_or_create(
            name='market_data_scheduler',
            defaults={'last_seen': last_seen or timezone.now(), 'details': details},
        )


class CliAndLabJobGuardIntegrationTests(SchedulerSafetyIntegrationMixin, TestCase):
    def test_cli_once_fails_closed_without_safety_config(self):
        self.disable_safety()
        out = io.StringIO()
        with patch(
            'apps.market_data.management.commands.run_scheduler.run_market_data_scheduler',
            return_value=0,
        ) as cycle:
            with self.assertRaises(CommandError) as ctx:
                call_command('run_scheduler', once=True, verbosity=0, stdout=out)
        self.assertIn('deployment_rejected', str(ctx.exception))
        cycle.assert_not_called()
        self.assertFalse(self.launch_path.exists())

    def test_cli_once_acquires_and_releases_shared_lease(self):
        self.enable_safety()
        with patch(
            'apps.market_data.management.commands.run_scheduler.run_market_data_scheduler',
            return_value=3,
        ) as cycle, patch(
            'apps.market_data.management.commands.run_scheduler.backfill_funding'
        ), patch(
            'apps.market_data.management.commands.run_scheduler.sync_rss'
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts'
        ), patch(
            'apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs',
            return_value=0,
        ), patch(
            'apps.market_data.onchain_dca.refresh_onchain_snapshot', return_value={},
        ):
            call_command(
                'run_scheduler', once=True, verbosity=0,
                stdout=io.StringIO(),
            )
        cycle.assert_called_once()
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertIsNotNone(probe.row)
        self.assertEqual(probe.row.status, LeaseStatus.RELEASED)
        self.assertEqual(probe.row.source, Source.WORKER)
        self.assertEqual(probe.row.owner_type, OwnerType.EXTERNAL_WORKER)
        self.assertTrue(probe.row.lease_domain_id)

    def test_cli_once_force_secondary_cannot_bypass_active_lease(self):
        self.enable_safety()
        holder = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        self.set_heartbeat(holder.handle.identity)
        with patch(
            'apps.market_data.management.commands.run_scheduler.run_market_data_scheduler',
            return_value=0,
        ) as cycle:
            with self.assertRaises(CommandError):
                call_command(
                    'run_scheduler', once=True, verbosity=0,
                    stdout=io.StringIO(),
                )
        cycle.assert_not_called()
        self.assertTrue(self.backend.probe().lock_held)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

    def test_cli_rejects_docker_source_in_sqlite_profile(self):
        self.enable_safety(source='docker')
        out = io.StringIO()
        with patch(
            'apps.market_data.management.commands.run_scheduler.run_market_data_scheduler',
            return_value=0,
        ) as cycle:
            with self.assertRaises(CommandError) as ctx:
                call_command('run_scheduler', once=True, verbosity=0, stdout=out)
        self.assertIn('deployment_rejected', str(ctx.exception))
        cycle.assert_not_called()
        self.assertFalse(self.backend.probe().lock_held)

    def test_cli_long_running_acquires_and_releases_lease(self):
        self.enable_safety()
        with patch.object(
            run_scheduler_cmd, 'BlockingScheduler',
        ) as scheduler_cls:
            scheduler_cls.return_value.running = False
            call_command('run_scheduler', verbosity=0, stdout=io.StringIO())
        scheduler_cls.return_value.start.assert_called_once()
        job_ids = {
            c.kwargs.get('id') for c in scheduler_cls.return_value.add_job.call_args_list
        }
        self.assertIn('market_data_collector', job_ids)
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.RELEASED)
        self.assertEqual(probe.row.source, Source.WORKER)
        self.assertEqual(probe.row.owner_type, OwnerType.EXTERNAL_WORKER)

    def test_cli_long_running_rejected_when_lease_held(self):
        self.enable_safety()
        holder = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        self.set_heartbeat(holder.handle.identity)
        with patch.object(run_scheduler_cmd, 'BlockingScheduler') as scheduler_cls:
            with self.assertRaises(CommandError):
                call_command('run_scheduler', verbosity=0, stdout=io.StringIO())
        scheduler_cls.return_value.start.assert_not_called()
        self.assertTrue(self.backend.probe().lock_held)

    def _labjob(self, user, account):
        return LabJob.objects.create(
            kind='scheduler_once', account=account, status='RUNNING',
            params_json='{}', created_by_id=user.id,
        )

    def test_labjob_scheduler_once_fails_closed_without_config(self):
        self.disable_safety()
        user = User.objects.create_user(username='s4-lab', password='pw')
        account = ExchangeAccount.objects.create(
            user=user, name='S4 Lab', exchange_id='bybit',
        )
        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=False,
        ), patch(
            'apps.market_data.tasks.run_market_data_scheduler', return_value=0,
        ) as cycle:
            with self.assertRaises(StartRejected):
                LabJobManager._execute_scheduler_once(self._labjob(user, account))
        cycle.assert_not_called()
        self.assertFalse(self.backend.probe().lock_held)

    def test_labjob_scheduler_once_runs_under_guard_and_releases(self):
        self.enable_safety()
        user = User.objects.create_user(username='s4-lab-ok', password='pw')
        account = ExchangeAccount.objects.create(
            user=user, name='S4 Lab OK', exchange_id='bybit',
        )

        def fake_run():
            SystemHeartbeat.objects.update_or_create(
                name='market_data_scheduler',
                defaults={'last_seen': timezone.now(), 'details': {
                    'pairs_updated': 4, 'signals_found': 2, 'carry_opened': 1,
                }},
            )
            return 4

        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=False,
        ), patch(
            'apps.market_data.tasks.run_market_data_scheduler', side_effect=fake_run,
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts',
        ):
            result = LabJobManager._execute_scheduler_once(self._labjob(user, account))
        self.assertTrue(result['ok'])
        self.assertEqual(result['updated'], 4)
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status, LeaseStatus.RELEASED)
        self.assertEqual(probe.row.source, Source.IN_APP)
        self.assertEqual(probe.row.owner_type, OwnerType.LOCAL)

    def test_labjob_scheduler_once_rejected_while_foreign_lease_held(self):
        self.enable_safety()
        holder = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        self.set_heartbeat(holder.handle.identity)
        user = User.objects.create_user(username='s4-lab-busy', password='pw')
        account = ExchangeAccount.objects.create(
            user=user, name='S4 Lab Busy', exchange_id='bybit',
        )
        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=False,
        ), patch(
            'apps.market_data.tasks.run_market_data_scheduler', return_value=0,
        ) as cycle:
            with self.assertRaises(StartRejected):
                LabJobManager._execute_scheduler_once(self._labjob(user, account))
        cycle.assert_not_called()
        self.assertTrue(self.backend.probe().lock_held)


class ManagedWorkerControlIntegrationTests(SchedulerSafetyIntegrationMixin, TestCase):
    def test_spawn_worker_fails_closed_without_config(self):
        self.disable_safety()
        with patch.object(scheduler_worker, 'read_launch', return_value=None), \
             patch('apps.core.runtime_manager.RuntimeServiceManager.'
                   'external_scheduler_active', return_value=False), \
             patch.object(scheduler_worker.subprocess, 'Popen') as popen:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError) as ctx:
                scheduler_worker.spawn_worker()
        self.assertIn('deployment_rejected', str(ctx.exception))
        popen.assert_not_called()
        self.assertFalse(self.launch_path.exists())

    def test_spawn_reserves_and_child_redeems_managed_lease(self):
        self.enable_safety()
        with patch.object(scheduler_worker, 'read_launch', return_value=None), \
             patch('apps.core.runtime_manager.RuntimeServiceManager.'
                   'external_scheduler_active', return_value=False), \
             patch.object(scheduler_worker, 'pid_alive', return_value=False), \
             patch.object(scheduler_worker.subprocess, 'Popen') as popen:
            popen.return_value.pid = 5151
            launched = scheduler_worker.spawn_worker()
        self.assertEqual(launched['pid'], 5151)
        self.assertEqual(launched['status'], 'starting')
        payload = json.loads(self.launch_path.read_text(encoding='utf-8'))
        self.assertEqual(payload['instance_id'], launched['instance_id'])
        self.assertIn('fencing_token', payload)
        self.assertIn('expires_at', payload)
        self.assertTrue(payload.get('lease_domain_id'))
        env = popen.call_args.kwargs['env']
        self.assertEqual(env.get('NAUTILUS_SCHEDULER_CHANNEL'), 'ui_spawn_worker')
        row = self.backend.probe().row
        self.assertEqual(row.status, LeaseStatus.RESERVED)
        self.assertEqual(row.owner_instance_id, launched['instance_id'])
        self.assertFalse(self.backend.probe().lock_held)

        # Another channel cannot start while reservation is active.
        other = safety_runtime.open_channel_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        with self.assertRaises(StartRejected):
            other.acquire()

        # Child redeems the reservation and activates the lease.
        session = redeem_managed_worker_session()
        self._sessions.append(session)
        handle = session.handle
        self.assertEqual(handle.identity.instance_id, launched['instance_id'])
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)
        self.assertTrue(self.backend.probe().lock_held)
        scheduler_worker.register_worker_pid(
            pid=os.getpid(), timeout_sec=0.2, identity=handle.identity,
        )
        updated = json.loads(self.launch_path.read_text(encoding='utf-8'))
        self.assertEqual(updated['instance_id'], handle.identity.instance_id)
        self.assertEqual(updated['process_identity'], handle.identity.process_identity)
        session.release()
        self._sessions.remove(session)
        self.assertFalse(self.backend.probe().lock_held)

    def _setup_redeemed_worker(self):
        self.enable_safety()
        prepared, backend, deployment = prepare_managed_worker_launch()
        reservation = prepared.reservation
        payload = {
            'pid': os.getpid(),
            'started_at': timezone.now().isoformat(),
            'instance_id': reservation.instance_id,
            'fencing_token': reservation.fencing_token,
            'expires_at': reservation.expires_at.isoformat(),
            'lease_domain_id': reservation.lease_domain_id,
            'launcher_pid': os.getpid(),
        }
        self.launch_path.write_text(json.dumps(payload), encoding='utf-8')
        session = redeem_managed_worker_session()
        self._sessions.append(session)
        scheduler_worker.register_worker_pid(
            pid=os.getpid(), timeout_sec=0.2, identity=session.handle.identity,
        )
        self.set_heartbeat(session.handle.identity)
        return session

    def test_stop_worker_verifies_ownership_identity_and_process(self):
        session = self._setup_redeemed_worker()
        terminated = []

        def fake_terminate(pid):
            terminated.append(pid)
            with session.handle.operation_lock:
                session.keeper.stop()
                if session.handle.native is not None:
                    session.handle.native.release()
                    session.handle.native = None

        with patch.object(
            scheduler_worker, 'pid_alive', side_effect=[True, False],
        ), patch.object(
            scheduler_worker, '_terminate_pid', side_effect=fake_terminate,
        ):
            result = scheduler_worker.stop_worker()
        self.assertTrue(result['stopped'])
        self.assertEqual(terminated, [result['pid']])
        self.assertFalse(self.launch_path.exists())
        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details['source'], 'stopped')
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.RELEASED)

    def test_stop_worker_rejects_pid_identity_mismatch_and_legacy_launch(self):
        session = self._setup_redeemed_worker()
        payload = json.loads(self.launch_path.read_text(encoding='utf-8'))
        payload['process_identity'] = 'win:filetime:0'
        self.launch_path.write_text(json.dumps(payload), encoding='utf-8')
        with patch.object(scheduler_worker, 'pid_alive', return_value=True), \
             patch.object(scheduler_worker, '_terminate_pid') as terminate:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate.assert_not_called()
        self.assertTrue(self.launch_path.exists())
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

        # Legacy launch file without reservation metadata is never stoppable.
        self.launch_path.write_text(
            json.dumps({'pid': 26784, 'started_at': timezone.now().isoformat()}),
            encoding='utf-8',
        )
        with patch.object(scheduler_worker, 'pid_alive', return_value=True), \
             patch.object(scheduler_worker, '_terminate_pid') as terminate2:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate2.assert_not_called()
        self.assertTrue(self.launch_path.exists())


class RuntimeManagerAndOnchainIntegrationTests(SchedulerSafetyIntegrationMixin, TestCase):
    def test_ensure_scheduler_running_is_disabled(self):
        with patch('apps.core.runtime_manager._open_runtime_lease_session') as opener:
            self.assertFalse(RuntimeServiceManager.ensure_scheduler_running())
        opener.assert_not_called()
        self.assertFalse(RuntimeServiceManager.status()['scheduler']['running'])

    def test_runtime_start_loop_fails_closed_without_config(self):
        self.disable_safety()
        with patch.object(
            RuntimeServiceManager, '_run_scheduler_once', return_value='ok',
        ) as runner:
            with self.assertRaises(StartRejected):
                RuntimeServiceManager.start_loop('scheduler', interval_min=1)
        runner.assert_not_called()
        self.assertFalse(RuntimeServiceManager.status()['scheduler']['running'])

    def test_runtime_start_loop_holds_lease_and_releases_on_stop(self):
        self.enable_safety()
        ran = []
        real_event = __import__('threading').Event()

        def fake_run():
            ran.append(1)
            real_event.set()
            return 'ok'

        self.addCleanup(RuntimeServiceManager.stop_loop, 'scheduler')
        with patch.object(
            RuntimeServiceManager, '_run_scheduler_once', side_effect=fake_run,
        ), patch.object(
            RuntimeServiceManager, 'external_scheduler_active', return_value=False,
        ):
            started = RuntimeServiceManager.start_loop('scheduler', interval_min=1)
            self.assertTrue(started['running'])
            self.assertTrue(real_event.wait(5.0))
            probe = self.backend.probe()
            self.assertTrue(probe.lock_held)
            self.assertEqual(probe.row.status, LeaseStatus.ACTIVE)
            self.assertEqual(probe.row.source, Source.IN_APP)
            self.assertEqual(probe.row.owner_type, OwnerType.LOCAL)
            stopped = RuntimeServiceManager.stop_loop('scheduler')
            self.assertFalse(stopped['running'])
        thread = RuntimeServiceManager._threads.get('scheduler')
        if thread is not None:
            thread.join(timeout=5.0)
        self.assertTrue(ran)
        self.assertFalse(self.backend.probe().lock_held)
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.RELEASED)

    def test_onchain_requires_lease_and_aborts_without_write_after_loss(self):
        self.enable_safety()
        cache = self.root / 'dca_pifagor_onchain.json'
        with patch.object(onchain_dca, '_cache_path', return_value=cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc') as cm, \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc') as bg, \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons') as mp:
            with self.assertRaises(LeaseBoundOperationAborted):
                onchain_dca.refresh_onchain_snapshot(force=True)
            cm.assert_not_called()
            bg.assert_not_called()
            mp.assert_not_called()
            self.assertFalse(cache.exists())

        cache.write_text(json.dumps({
            'updated_at': '2020-01-01T00:00:00+00:00', 'metrics': {},
        }), encoding='utf-8')
        session = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        refresh = LeaseBoundOnchainRefresh(session.guard, session.handle)

        def cm_side(**kwargs):
            with session.handle.operation_lock:
                session.keeper.stop()
                if session.handle.native is not None:
                    session.handle.native.release()
                    session.handle.native = None
            return {'exchange_netflow': {'value': 1.0}}

        with patch.object(onchain_dca, '_cache_path', return_value=cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc', side_effect=cm_side), \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc') as bg2, \
             patch.object(onchain_dca, '_write_disk_cache') as writer:
            result = onchain_dca.refresh_onchain_snapshot(
                force=True, lease_refresh=refresh,
            )
        self.assertTrue(refresh.aborted)
        writer.assert_not_called()
        bg2.assert_not_called()
        self.assertEqual(
            json.loads(cache.read_text(encoding='utf-8'))['updated_at'],
            '2020-01-01T00:00:00+00:00',
        )
        # No automatic retry after abort.
        with patch.object(onchain_dca, '_cache_path', return_value=cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc') as cm3:
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)
        cm3.assert_not_called()

    def test_load_cached_onchain_snapshot_never_spawns_background_thread(self):
        cache = self.root / 'dca_pifagor_onchain.json'
        with patch.object(onchain_dca, '_cache_path', return_value=cache), \
             patch.object(onchain_dca.threading, 'Thread') as thread_cls:
            result = onchain_dca.load_cached_onchain_snapshot(trigger_async_refresh=True)
        self.assertIsNone(result)
        thread_cls.assert_not_called()

    def test_scheduled_job_checkpoint_rejects_after_lease_loss(self):
        self.enable_safety()
        session = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        calls = []
        with active_lease_scope(
            session, 'cli_run_scheduler', process_global=True,
            event_sink=getattr(session, 'event_sink', None),
        ):
            run_scheduler_cmd.scheduled_job(lambda: calls.append('ok'))
        self.assertEqual(calls, ['ok'])
        with session.handle.operation_lock:
            session.keeper.stop()
            if session.handle.native is not None:
                session.handle.native.release()
                session.handle.native = None
        with active_lease_scope(
            session, 'cli_run_scheduler', process_global=True,
            event_sink=getattr(session, 'event_sink', None),
        ):
            with self.assertRaises(LeaseAbortedError):
                require_lease_checkpoint('after_loss')
            with self.assertRaises(LeaseAbortedError):
                run_scheduler_cmd.scheduled_job(lambda: calls.append('bad'))
        self.assertEqual(calls, ['ok'])


class SchedulerApiConsistencyIntegrationTests(SchedulerSafetyIntegrationMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='s4-api', password='pw', is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='S4 API', exchange_id='bybit',
        )
        TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.client.force_login(self.user)

    def _payloads(self):
        services_resp = self.client.get('/api/system/services/')
        self.assertEqual(services_resp.status_code, 200)
        live_resp = self.client.get(
            f'/api/signals/live/?account_id={self.account.id}&refresh=0',
        )
        self.assertEqual(live_resp.status_code, 200)
        return services_resp.json()['services']['scheduler'], live_resp.json()['scheduler']

    def _assert_same_state(self, services_sched, live_sched):
        keys = (
            'state', 'reason_code', 'running', 'active', 'local', 'external',
            'owner', 'process_state', 'heartbeat_state', 'can_start',
            'can_stop_local', 'can_stop_managed', 'lease_domain_id',
            'deployment_allowed', 'deployment_reason', 'enrollment_complete',
        )
        for key in keys:
            self.assertEqual(
                services_sched.get(key), live_sched.get(key),
                msg=f'state field {key!r} differs between APIs',
            )

    def test_stopped_state_is_consistent_between_apis(self):
        self.enable_safety()
        services_sched, live_sched = self._payloads()
        self._assert_same_state(services_sched, live_sched)
        self.assertEqual(services_sched['state'], 'STOPPED')
        self.assertFalse(services_sched['running'])
        self.assertFalse(services_sched['active'])
        self.assertTrue(services_sched['can_start'])
        self.assertTrue(services_sched['enrollment_complete'])

    def test_running_and_stale_states_are_consistent_between_apis(self):
        self.enable_safety()
        session = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        handle = session.handle
        self.set_heartbeat(handle.identity)

        services_sched, live_sched = self._payloads()
        self._assert_same_state(services_sched, live_sched)
        self.assertEqual(services_sched['state'], 'RUNNING')
        self.assertTrue(services_sched['running'])
        self.assertEqual(services_sched['owner'], 'external_worker')
        self.assertEqual(services_sched['process_state'], 'ALIVE')
        self.assertEqual(services_sched['heartbeat_state'], 'FRESH')
        self.assertFalse(services_sched['can_start'])
        self.assertTrue(services_sched['external'])

        self.set_heartbeat(
            handle.identity,
            last_seen=timezone.now() - timedelta(minutes=30),
        )
        services_sched, live_sched = self._payloads()
        self._assert_same_state(services_sched, live_sched)
        self.assertEqual(services_sched['state'], 'STALE')
        self.assertFalse(services_sched['running'])
        self.assertEqual(services_sched['heartbeat_state'], 'STALE')
        self.assertFalse(services_sched['can_start'])

    def test_unconfigured_apis_stay_observable_with_unknown_state(self):
        self.disable_safety()
        services_sched, live_sched = self._payloads()
        self._assert_same_state(services_sched, live_sched)
        self.assertEqual(services_sched['state'], 'UNKNOWN')
        self.assertFalse(services_sched['running'])
        self.assertFalse(services_sched['can_start'])
