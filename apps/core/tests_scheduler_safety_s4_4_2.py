import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.conf import settings as django_settings
from django.test import SimpleTestCase, TestCase

from apps.core import scheduler_worker
from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager
from apps.core.tests_scheduler_safety_integration import SchedulerSafetyIntegrationMixin
from apps.exchanges.models import ExchangeAccount
from apps.market_data import onchain_dca
from apps.market_data.management.commands import run_scheduler as run_scheduler_cmd
from apps.strategies import lab_jobs
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import LabJob
from scheduler_safety.integration.channels import SchedulerChannel
from scheduler_safety.integration.context import (
    LeaseAbortedError,
    active_lease_scope,
    get_active_lease,
    lease_config_required,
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
from scheduler_safety.observability import InMemorySafetyEventSink, SafetyEventType
from scheduler_safety.tests.isolation_guard import ALLOW_UNGUARDED_ENV, is_protected_path
from scheduler_safety.types import (
    LeaseStatus,
    ProcessProbe,
    ProcessState,
    ReasonCode,
)


def _lose_lease_native(session) -> None:
    """Deterministically sever the OS lock (lease lost) without touching DB rows."""
    with session.handle.operation_lock:
        try:
            session.keeper.stop()
        except Exception:
            pass
        if session.handle.native is not None:
            session.handle.native.release()
            session.handle.native = None


def _run_in_thread(fn, *, timeout=5.0):
    result = {'value': None, 'error': None}

    def _target():
        try:
            result['value'] = fn()
        except BaseException as exc:  # noqa: BLE001
            result['error'] = exc

    thread = threading.Thread(target=_target, name='test-observer-job', daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError('observer job thread did not finish in time')
    return result['value'], result['error']


class OnchainFencingHardeningTests(SchedulerSafetyIntegrationMixin, TestCase):
    ORIGINAL_TS = '2020-01-01T00:00:00+00:00'

    def setUp(self):
        super().setUp()
        self.enable_safety()
        self.cache = self.root / 'dca_pifagor_onchain.json'
        self.cache.write_text(json.dumps({
            'updated_at': self.ORIGINAL_TS,
            'asset': 'BTC',
            'metrics': {'old_metric': {'value': 1}},
        }), encoding='utf-8')
        self.sentinel = {'sentinel': True}
        self._old_mem_cache = onchain_dca._mem_cache
        self._old_mem_loaded_at = onchain_dca._mem_loaded_at
        onchain_dca._mem_cache = self.sentinel
        onchain_dca._mem_loaded_at = 123.0
        self.addCleanup(self._restore_mem_cache)

    def _restore_mem_cache(self):
        onchain_dca._mem_cache = self._old_mem_cache
        onchain_dca._mem_loaded_at = self._old_mem_loaded_at

    def _open_refresh(self, sink=None):
        session = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)
        refresh = LeaseBoundOnchainRefresh(
            session.guard, session.handle, event_sink=sink,
        )
        return session, refresh

    def _assert_cache_untouched(self):
        self.assertEqual(
            json.loads(self.cache.read_text(encoding='utf-8'))['updated_at'],
            self.ORIGINAL_TS,
        )
        self.assertFalse(self.cache.with_suffix('.json.tmp').exists())
        self.assertIs(onchain_dca._mem_cache, self.sentinel)
        self.assertEqual(onchain_dca._mem_loaded_at, 123.0)

    def test_1_lease_lost_before_write_blocks_replace(self):
        sink = InMemorySafetyEventSink()
        session, refresh = self._open_refresh(sink)
        original_build = onchain_dca._build_onchain_snapshot

        def build_then_lose(prev, lease_refresh=None):
            snapshot = original_build(prev, lease_refresh)
            _lose_lease_native(session)
            return snapshot

        with patch.object(onchain_dca, '_cache_path', return_value=self.cache), \
             patch.object(onchain_dca, '_build_onchain_snapshot',
                          side_effect=build_then_lose), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc',
                          return_value={'exchange_netflow': {'value': 1.0}}), \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc', return_value={}), \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons', return_value=None), \
             patch.object(onchain_dca.os, 'replace',
                          wraps=os.replace) as replace_spy:
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)

        self.assertFalse(replace_spy.called)
        self._assert_cache_untouched()
        self.assertTrue(refresh.aborted)
        self.assertTrue(any(
            e.event_type == SafetyEventType.ONCHAIN_ABORTED for e in sink.events
        ))

    def test_2_lease_lost_during_tmp_write_blocks_replace_and_cleans_tmp(self):
        sink = InMemorySafetyEventSink()
        session, refresh = self._open_refresh(sink)
        tmp_path = self.cache.with_suffix('.json.tmp')
        original_write_text = Path.write_text

        def write_then_lose(path_self, data, *args, **kwargs):
            result = original_write_text(path_self, data, *args, **kwargs)
            if path_self.resolve(strict=False) == tmp_path.resolve(strict=False):
                _lose_lease_native(session)
            return result

        with patch.object(onchain_dca, '_cache_path', return_value=self.cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc',
                          return_value={'exchange_netflow': {'value': 1.0}}), \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc', return_value={}), \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons', return_value=None), \
             patch.object(Path, 'write_text', write_then_lose), \
             patch.object(onchain_dca.os, 'replace',
                          wraps=os.replace) as replace_spy:
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)

        self.assertFalse(replace_spy.called)
        self._assert_cache_untouched()
        self.assertTrue(refresh.aborted)
        self.assertTrue(any(
            e.event_type == SafetyEventType.ONCHAIN_ABORTED for e in sink.events
        ))

    def test_3_lease_lost_immediately_before_replace_blocks_replace(self):
        sink = InMemorySafetyEventSink()
        session, refresh = self._open_refresh(sink)
        tmp_path = self.cache.with_suffix('.json.tmp')
        original_before_write = refresh.before_write
        calls = {'n': 0}

        def before_write():
            calls['n'] += 1
            if calls['n'] == 1:
                return original_before_write()
            _lose_lease_native(session)
            return original_before_write()

        refresh.before_write = before_write
        with patch.object(onchain_dca, '_cache_path', return_value=self.cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc',
                          return_value={'exchange_netflow': {'value': 1.0}}), \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc', return_value={}), \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons', return_value=None), \
             patch.object(onchain_dca.os, 'replace',
                          wraps=os.replace) as replace_spy:
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)

        self.assertGreaterEqual(calls['n'], 2)
        self.assertFalse(replace_spy.called)
        self.assertFalse(tmp_path.exists())
        self._assert_cache_untouched()
        self.assertTrue(refresh.aborted)

    def test_4_after_lease_lost_no_replace_and_no_retry(self):
        session, refresh = self._open_refresh()
        _lose_lease_native(session)
        with patch.object(onchain_dca, '_cache_path', return_value=self.cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc') as cm, \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc') as bg, \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons') as mp, \
             patch.object(onchain_dca.os, 'replace',
                          wraps=os.replace) as replace_spy:
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)
            cm.assert_not_called()
            bg.assert_not_called()
            mp.assert_not_called()
            self.assertFalse(replace_spy.called)
            cm.reset_mock()
            onchain_dca.refresh_onchain_snapshot(force=True, lease_refresh=refresh)
            cm.assert_not_called()
            self.assertFalse(replace_spy.called)
        self._assert_cache_untouched()
        self.assertTrue(refresh.aborted)

    def test_5_mem_cache_not_updated_after_lease_lost(self):
        sink = InMemorySafetyEventSink()
        session, refresh = self._open_refresh(sink)
        tmp_path = self.cache.with_suffix('.json.tmp')
        original_write_text = Path.write_text

        def write_then_lose(path_self, data, *args, **kwargs):
            result = original_write_text(path_self, data, *args, **kwargs)
            if path_self.resolve(strict=False) == tmp_path.resolve(strict=False):
                _lose_lease_native(session)
            return result

        with patch.object(onchain_dca, '_cache_path', return_value=self.cache), \
             patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc',
                          return_value={'exchange_netflow': {'value': 1.0}}), \
             patch.object(onchain_dca, 'fetch_bgeometrics_btc', return_value={}), \
             patch.object(onchain_dca, 'fetch_mempool_hash_ribbons', return_value=None), \
             patch.object(Path, 'write_text', write_then_lose), \
             patch.object(onchain_dca.os, 'replace',
                          wraps=os.replace) as replace_spy:
            result = onchain_dca.refresh_onchain_snapshot(
                force=True, lease_refresh=refresh,
            )

        self.assertFalse(replace_spy.called)
        self.assertIs(onchain_dca._mem_cache, self.sentinel)
        self.assertEqual(onchain_dca._mem_loaded_at, 123.0)
        self.assertNotIn('new_metric', (result or {}).get('metrics', {}))


class VerdictCheckpointHardeningTests(SchedulerSafetyIntegrationMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username='s4-verdict', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='S4 Verdict', exchange_id='bybit',
        )

    def _job(self):
        return LabJob.objects.create(
            kind='scheduler_once', account=self.account, status='RUNNING',
            params_json='{}', created_by_id=self.user.id,
        )

    def test_labjob_lease_loss_between_cycle_and_verdicts_skips_verdict(self):
        self.enable_safety()
        holder = {}
        real_open = lab_jobs._open_scheduler_once_lease_session

        def open_spy():
            session = real_open()
            holder['session'] = session
            return session

        def fake_run():
            _lose_lease_native(holder['session'])
            return 0

        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=False,
        ), patch(
            'apps.strategies.lab_jobs._open_scheduler_once_lease_session',
            side_effect=open_spy,
        ), patch(
            'apps.market_data.tasks.run_market_data_scheduler',
            side_effect=fake_run,
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts',
        ) as verdicts:
            with self.assertRaises(LeaseAbortedError):
                LabJobManager._execute_scheduler_once(self._job())

        verdicts.assert_not_called()
        self.assertIn('session', holder)
        self.assertFalse(self.backend.probe().lock_held)

    def test_runtime_manager_lease_loss_between_cycle_and_verdicts_skips_verdict(self):
        self.enable_safety()
        session = self.open_session(SchedulerChannel.CLI_RUN_SCHEDULER)

        def fake_run(**_kwargs):
            _lose_lease_native(session)
            return 0

        with active_lease_scope(session, 'runtime_manager', process_global=True):
            with patch(
                'apps.market_data.tasks.run_market_data_scheduler',
                side_effect=fake_run,
            ), patch(
                'apps.market_data.management.commands.run_scheduler.run_verdicts',
            ) as verdicts:
                with self.assertRaises(LeaseAbortedError):
                    RuntimeServiceManager._run_scheduler_once()
        verdicts.assert_not_called()


class ObserverJobLifecycleTests(SchedulerSafetyIntegrationMixin, TestCase):
    def _wait_until(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def _stop_local_loop(self):
        try:
            RuntimeServiceManager.stop_loop('scheduler')
        except Exception:
            pass
        thread = RuntimeServiceManager._threads.get('scheduler')
        if thread is not None:
            thread.join(timeout=5.0)

    def _start_local_loop(self):
        self.addCleanup(self._stop_local_loop)
        started = RuntimeServiceManager.start_loop('scheduler', interval_min=1)
        self.assertTrue(started['running'])
        self.assertTrue(self._wait_until(
            lambda: RuntimeServiceManager.status()['scheduler'].get('last_run'),
        ))
        # Let the cycle scope exit; the observer job must still be valid for the
        # whole lifetime of the local scheduler loop.
        time.sleep(0.1)
        self.assertTrue(RuntimeServiceManager.status()['scheduler']['running'])

    def test_observer_job_runs_with_active_local_loop_lease(self):
        self.enable_safety()
        calls = []
        with patch.object(
            RuntimeServiceManager, '_run_scheduler_once', return_value='ok',
        ):
            try:
                self._start_local_loop()
                _value, error = _run_in_thread(
                    lambda: run_scheduler_cmd.scheduled_job(
                        lambda: calls.append('observer'),
                    )
                )
            finally:
                self._stop_local_loop()
        self.assertIsNone(error, msg=repr(error))
        self.assertEqual(calls, ['observer'])

    def test_observer_job_fails_closed_after_lease_loss(self):
        self.enable_safety()
        calls = []
        with patch.object(
            RuntimeServiceManager, '_run_scheduler_once', return_value='ok',
        ):
            try:
                self._start_local_loop()
                session = RuntimeServiceManager._lease_sessions.get('scheduler')
                self.assertIsNotNone(session)
                _lose_lease_native(session)
                _value, error = _run_in_thread(
                    lambda: run_scheduler_cmd.scheduled_job(
                        lambda: calls.append('observer'),
                    )
                )
            finally:
                self._stop_local_loop()
        self.assertIsInstance(error, LeaseAbortedError)
        self.assertEqual(calls, [])

    def test_observer_job_rejected_without_any_lease(self):
        self.enable_safety()
        calls = []
        _value, error = _run_in_thread(
            lambda: run_scheduler_cmd.scheduled_job(
                lambda: calls.append('observer'),
            )
        )
        self.assertIsInstance(error, LeaseAbortedError)
        self.assertEqual(error.reason_code, ReasonCode.LEASE_REQUIRED)
        self.assertEqual(calls, [])

    def test_observer_job_rejected_after_local_loop_stopped(self):
        self.enable_safety()
        calls = []
        with patch.object(
            RuntimeServiceManager, '_run_scheduler_once', return_value='ok',
        ):
            self._start_local_loop()
            self._stop_local_loop()
        self.assertTrue(self._wait_until(lambda: get_active_lease() is None))
        _value, error = _run_in_thread(
            lambda: run_scheduler_cmd.scheduled_job(
                lambda: calls.append('observer'),
            )
        )
        self.assertIsInstance(error, LeaseAbortedError)
        self.assertEqual(error.reason_code, ReasonCode.LEASE_REQUIRED)
        self.assertEqual(calls, [])


class StopWorkerToctouHardeningTests(SchedulerSafetyIntegrationMixin, TestCase):
    def _setup_redeemed_worker(self):
        from django.utils import timezone

        self.enable_safety()
        prepared, _backend, _deployment = prepare_managed_worker_launch()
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

    def test_pid_identity_mismatch_before_terminate_fails_closed(self):
        self._setup_redeemed_worker()
        probe = ProcessProbe(
            ProcessState.DEAD, ReasonCode.IDENTITY_MISMATCH,
            observed_pid=os.getpid(), observed_identity='win:filetime:reused',
        )
        with patch.object(scheduler_worker, 'pid_alive', return_value=True), \
             patch.object(scheduler_worker, '_terminate_pid') as terminate, \
             patch.object(
                 scheduler_worker, '_probe_stop_target', return_value=probe,
             ):
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate.assert_not_called()
        self.assertTrue(self.launch_path.exists())
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

    def test_changed_launch_metadata_before_terminate_fails_closed(self):
        self._setup_redeemed_worker()
        real_authorize = scheduler_worker._authorize_managed_stop
        calls = {'n': 0}

        def authorize_and_tamper(launch, manual_confirmed=False):
            result = real_authorize(launch, manual_confirmed=manual_confirmed)
            calls['n'] += 1
            if calls['n'] == 1:
                payload = json.loads(self.launch_path.read_text(encoding='utf-8'))
                payload['process_identity'] = 'win:filetime:tampered'
                self.launch_path.write_text(json.dumps(payload), encoding='utf-8')
            return result

        with patch.object(
            scheduler_worker, '_authorize_managed_stop',
            side_effect=authorize_and_tamper,
        ), patch.object(
            scheduler_worker, 'pid_alive', return_value=True,
        ), patch.object(
            scheduler_worker, '_terminate_pid',
        ) as terminate:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate.assert_not_called()
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

    def test_changed_lease_ownership_before_terminate_fails_closed(self):
        self._setup_redeemed_worker()
        from scheduler_safety.guard import StopDecision
        real_authorize = scheduler_worker._authorize_managed_stop
        calls = {'n': 0}

        def authorize_then_lose_ownership(launch, manual_confirmed=False):
            calls['n'] += 1
            if calls['n'] == 1:
                return real_authorize(launch, manual_confirmed=manual_confirmed)
            return (
                StopDecision(False, ReasonCode.OWNERSHIP_MISMATCH),
                None, None, None,
            )

        with patch.object(
            scheduler_worker, '_authorize_managed_stop',
            side_effect=authorize_then_lose_ownership,
        ), patch.object(
            scheduler_worker, 'pid_alive', return_value=True,
        ), patch.object(
            scheduler_worker, '_terminate_pid',
        ) as terminate:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate.assert_not_called()
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)

    def test_changed_heartbeat_metadata_before_terminate_fails_closed(self):
        session = self._setup_redeemed_worker()
        real_authorize = scheduler_worker._authorize_managed_stop
        calls = {'n': 0}

        def authorize_and_tamper_heartbeat(launch, manual_confirmed=False):
            result = real_authorize(launch, manual_confirmed=manual_confirmed)
            calls['n'] += 1
            if calls['n'] == 1:
                hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
                details = dict(hb.details or {})
                details['instance_id'] = 'foreign-instance'
                SystemHeartbeat.objects.update_or_create(
                    name='market_data_scheduler',
                    defaults={'last_seen': hb.last_seen, 'details': details},
                )
            return result

        with patch.object(
            scheduler_worker, '_authorize_managed_stop',
            side_effect=authorize_and_tamper_heartbeat,
        ), patch.object(
            scheduler_worker, 'pid_alive', return_value=True,
        ), patch.object(
            scheduler_worker, '_terminate_pid',
        ) as terminate:
            with self.assertRaises(scheduler_worker.SchedulerWorkerError):
                scheduler_worker.stop_worker()
        terminate.assert_not_called()
        self.assertEqual(self.backend.probe().row.status, LeaseStatus.ACTIVE)
        self.assertTrue(session.handle.identity.instance_id)


class LeaseConfigFailClosedPolicyTests(SchedulerSafetyIntegrationMixin, TestCase):
    def test_lease_config_required_is_fail_closed_by_default(self):
        self.assertTrue(lease_config_required({}))
        self.assertTrue(lease_config_required({
            'NAUTILUS_SCHEDULER_LEASE_MODE': '',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': '0',
        }))
        self.assertTrue(lease_config_required({ALLOW_UNGUARDED_ENV: '0'}))
        self.assertTrue(lease_config_required({ALLOW_UNGUARDED_ENV: 'yes-please'}))
        self.assertFalse(lease_config_required({ALLOW_UNGUARDED_ENV: '1'}))
        self.assertTrue(lease_config_required({
            ALLOW_UNGUARDED_ENV: '1',
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
        }))
        self.assertTrue(lease_config_required({
            ALLOW_UNGUARDED_ENV: '1',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': '1',
        }))

    def test_require_checkpoint_fail_closed_without_explicit_opt_out(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ALLOW_UNGUARDED_ENV, None)
            os.environ.pop('NAUTILUS_SCHEDULER_LEASE_MODE', None)
            os.environ.pop('NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE', None)
            with self.assertRaises(LeaseAbortedError) as ctx:
                require_lease_checkpoint('policy_test')
        self.assertEqual(ctx.exception.reason_code, ReasonCode.LEASE_REQUIRED)

    def test_explicit_legacy_opt_out_allows_unconfigured_isolated_runs_only(self):
        with patch.dict(os.environ, {ALLOW_UNGUARDED_ENV: '1'}, clear=False):
            os.environ.pop('NAUTILUS_SCHEDULER_LEASE_MODE', None)
            os.environ.pop('NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE', None)
            self.assertIsNone(require_lease_checkpoint('policy_test'))

    def test_onchain_direct_refresh_fail_closed_without_opt_out(self):
        cache = self.root / 'direct_onchain.json'
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ALLOW_UNGUARDED_ENV, None)
            os.environ.pop('NAUTILUS_SCHEDULER_LEASE_MODE', None)
            os.environ.pop('NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE', None)
            with patch.object(onchain_dca, '_cache_path', return_value=cache), \
                 patch.object(onchain_dca, 'fetch_coinmetrics_v4_btc') as cm:
                with self.assertRaises(LeaseBoundOperationAborted):
                    onchain_dca.refresh_onchain_snapshot(force=True)
                cm.assert_not_called()
        self.assertFalse(cache.exists())


class TestPathIsolationRegressionTests(SchedulerSafetyIntegrationMixin, TestCase):
    def test_launch_and_lease_paths_are_isolated_to_temp_dir(self):
        base = Path(django_settings.BASE_DIR)
        self.assertEqual(scheduler_worker.LAUNCH_FILE, self.launch_path)
        self.assertEqual(scheduler_worker.LAUNCH_LOCK_FILE, self.launch_lock_path)
        self.assertEqual(scheduler_worker.LOG_FILE, self.log_path)
        self.assertNotEqual(
            scheduler_worker.LAUNCH_FILE.resolve(),
            (base / 'memory' / 'scheduler_worker.json').resolve(strict=False),
        )
        self.assertNotEqual(
            scheduler_worker.LAUNCH_LOCK_FILE.resolve(),
            (base / 'memory' / 'scheduler_worker.lock').resolve(strict=False),
        )
        self.assertNotEqual(
            self.lease_db.resolve(),
            (base / 'db.sqlite3').resolve(strict=False),
        )
        self.assertFalse(is_protected_path(self.launch_path))
        self.assertFalse(is_protected_path(self.launch_lock_path))
        self.assertFalse(is_protected_path(self.lock_path))
        self.assertFalse(is_protected_path(self.lease_db))
