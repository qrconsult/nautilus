from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

try:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
except Exception:  # pragma: no cover - optional dependency guard
    psycopg = None

from scheduler_safety.keeper import KeeperConfig, KeeperState, LeaseKeeper
from scheduler_safety.lease import (
    LeaseAlreadyHeld,
    LeaseError,
    LeaseReserved,
    PostgresAdvisoryLeaseBackend,
)
from scheduler_safety.process import get_default_inspector, probe_process
from scheduler_safety.resolver import (
    EffectiveStateResolver,
    StateInputs,
    detect_legacy_evidence,
)
from scheduler_safety.types import (
    LeaseRequest,
    OwnerType,
    ProcessProbe,
    ProcessState,
    ReasonCode,
    SchedulerState,
    Source,
)

ROOT = Path(__file__).resolve().parents[2]
PG_HELPER = Path(__file__).with_name('pg_lease_child.py')
DSN_ENV = 'SCHEDULER_SAFETY_TEST_POSTGRES_DSN'


def _disposable_dsn() -> str | None:
    dsn = os.environ.get(DSN_ENV, '').strip()
    if not dsn:
        return None
    info = conninfo_to_dict(dsn)
    host = str(info.get('host') or '')
    dbname = str(info.get('dbname') or '')
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError(f'{DSN_ENV} must point to a local disposable PostgreSQL test host')
    if 'test' not in dbname.lower():
        raise RuntimeError(f'{DSN_ENV} must use a disposable test database name (contains "test")')
    return dsn


def _request(*, instance_id=None, identity=None):
    if identity is None:
        identity = get_default_inspector().identity_for_pid(0)
    return LeaseRequest(
        instance_id=instance_id or str(uuid.uuid4()),
        source=Source.WORKER,
        owner_type=OwnerType.MANAGED_WORKER,
        pid=identity.pid,
        process_identity=identity.process_identity,
        process_started_at=identity.process_started_at,
        host_id=identity.host_id,
        boot_id=identity.boot_id,
        instance_started_at=identity.process_started_at,
    )


class _TcpProxy:
    """Tiny TCP proxy used to simulate an abrupt network interruption/blackhole."""

    def __init__(self, target_host: str, target_port: int):
        self.target_host = target_host
        self.target_port = int(target_port)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(('127.0.0.1', 0))
        self._listener.listen(16)
        self._listener.settimeout(0.1)
        self.port = self._listener.getsockname()[1]
        self._paused = False
        self._closed = False
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._closed:
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection((self.target_host, self.target_port), timeout=2.0)
            except OSError:
                client.close()
                continue
            client.settimeout(0.1)
            upstream.settimeout(0.1)
            with self._lock:
                self._sockets.extend([client, upstream])
            threading.Thread(target=self._relay, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._relay, args=(upstream, client), daemon=True).start()

    def _relay(self, src: socket.socket, dst: socket.socket):
        while not self._closed:
            if self._paused:
                time.sleep(0.02)
                continue
            try:
                data = src.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            if self._paused:
                continue
            try:
                dst.sendall(data)
            except OSError:
                break

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def close(self):
        self._closed = True
        try:
            self._listener.close()
        except OSError:
            pass
        with self._lock:
            sockets = list(self._sockets)
            self._sockets.clear()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


_TEST_DSN_CONFIGURED = _disposable_dsn() is not None


@unittest.skipUnless(_TEST_DSN_CONFIGURED, f'{DSN_ENV} is not set')
class PostgresAdvisoryLeaseIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = _disposable_dsn()
        if psycopg is None:
            raise unittest.SkipTest('psycopg is unavailable')

    def setUp(self):
        self.handles = []
        self.procs = []
        self.proxies = []
        self.backend = PostgresAdvisoryLeaseBackend(self.dsn, create_schema=True)
        self._clean_database()

    def tearDown(self):
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        for proxy in self.proxies:
            try:
                proxy.close()
            except Exception:
                pass
        for handle in reversed(self.handles):
            try:
                self.backend.release(handle)
            except Exception:
                pass
        try:
            self._terminate_other_sessions()
            self._clean_database()
        except Exception:
            pass

    def _clean_database(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute('DELETE FROM core_schedulerlease')

    def _terminate_other_sessions(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(
                """
                SELECT pg_terminate_backend(pid)
                  FROM pg_stat_activity
                 WHERE datname = current_database()
                   AND pid <> pg_backend_pid()
                """
            )

    def _spawn(self, mode, *, wait_until=None, hold_sec=0.0):
        args = [sys.executable, str(PG_HELPER), mode]
        if wait_until is not None:
            args.extend(['--wait-until', str(wait_until)])
        if hold_sec:
            args.extend(['--hold-sec', str(hold_sec)])
        env = os.environ.copy()
        env[DSN_ENV] = self.dsn
        env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
        proc = subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        return proc

    def _read_json_line(self, proc):
        line = proc.stdout.readline().strip()
        if not line:
            stderr = proc.stderr.read()
            raise AssertionError(f'child produced no output; stderr={stderr!r}')
        return json.loads(line)

    def test_postgres_version_is_real_postgresql(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            row = conn.execute('SELECT version()').fetchone()
        self.assertIn('PostgreSQL 16', row[0])

    def test_acquire_probe_touch_release_and_token_increment(self):
        request = _request()
        handle = self.backend.acquire(request)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 1)
        probe = self.backend.probe()
        self.assertTrue(probe.authority_available)
        self.assertTrue(probe.lock_held)
        self.assertEqual(probe.row.owner_instance_id, request.instance_id)
        self.assertEqual(probe.row.fencing_token, 1)
        self.assertTrue(self.backend.confirm(handle))
        self.assertTrue(self.backend.touch(handle))

        self.backend.release(handle)
        after = self.backend.probe()
        self.assertFalse(after.lock_held)
        self.assertEqual(after.row.status.value, 'RELEASED')
        self.assertFalse(self.backend.confirm(handle))

        next_handle = self.backend.acquire(_request())
        self.handles.append(next_handle)
        self.assertEqual(next_handle.identity.fencing_token, 2)

    def test_reserve_redeem_managed_worker_and_block_direct_acquire(self):
        request = _request()
        reservation = self.backend.reserve(
            request,
            launcher_pid=os.getpid(),
            ttl_sec=60,
        )
        self.assertEqual(reservation.fencing_token, 1)
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status.value, 'RESERVED')
        with self.assertRaises(LeaseReserved):
            self.backend.acquire(_request())

        child_request = _request(instance_id=reservation.instance_id)
        handle = self.backend.redeem(reservation, child_request)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 1)
        self.assertTrue(self.backend.confirm(handle))
        self.assertTrue(self.backend.touch(handle))
        after = self.backend.probe()
        self.assertTrue(after.lock_held)
        self.assertEqual(after.row.status.value, 'ACTIVE')

    def test_reserve_blackhole_times_out_fail_closed(self):
        info = conninfo_to_dict(self.dsn)
        proxy = _TcpProxy(str(info.get('host') or '127.0.0.1'), int(info.get('port') or 5432))
        self.proxies.append(proxy)
        proxy_dsn = make_conninfo(
            host='127.0.0.1',
            port=proxy.port,
            user=info.get('user'),
            password=info.get('password'),
            dbname=info.get('dbname'),
            connect_timeout=2,
        )
        proxy_backend = PostgresAdvisoryLeaseBackend(
            proxy_dsn,
            connect_timeout=2,
            statement_timeout_ms=300,
            query_timeout_sec=0.3,
            max_blocking_threads=1,
        )
        conn = proxy_backend._connect()
        conn.execute('SELECT 1')
        proxy.pause()
        try:
            with patch.object(proxy_backend, '_connect', return_value=conn):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    proxy_backend.reserve(_request(), launcher_pid=os.getpid(), ttl_sec=60)
                self.assertLess(time.monotonic() - started, 3.0)
            self.assertTrue(conn.closed)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertIsNone(probe.row)

        proxy.resume()
        reservation = proxy_backend.reserve(_request(), launcher_pid=os.getpid(), ttl_sec=60)
        self.assertEqual(reservation.fencing_token, 1)
        probe = self.backend.probe()
        self.assertEqual(probe.row.status.value, 'RESERVED')
        self.assertEqual(probe.row.fencing_token, 1)

    def test_redeem_blackhole_times_out_fail_closed(self):
        request = _request()
        reservation = self.backend.reserve(request, launcher_pid=os.getpid(), ttl_sec=60)
        info = conninfo_to_dict(self.dsn)
        proxy = _TcpProxy(str(info.get('host') or '127.0.0.1'), int(info.get('port') or 5432))
        self.proxies.append(proxy)
        proxy_dsn = make_conninfo(
            host='127.0.0.1',
            port=proxy.port,
            user=info.get('user'),
            password=info.get('password'),
            dbname=info.get('dbname'),
            connect_timeout=2,
        )
        proxy_backend = PostgresAdvisoryLeaseBackend(
            proxy_dsn,
            connect_timeout=2,
            statement_timeout_ms=300,
            query_timeout_sec=0.3,
            max_blocking_threads=1,
        )
        conn = proxy_backend._connect()
        conn.execute('SELECT 1')
        proxy.pause()
        try:
            child_request = _request(instance_id=reservation.instance_id)
            with patch.object(proxy_backend, '_connect', return_value=conn):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    proxy_backend.redeem(reservation, child_request)
                self.assertLess(time.monotonic() - started, 3.0)
            self.assertTrue(conn.closed)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status.value, 'RESERVED')

        proxy.resume()
        child_request = _request(instance_id=reservation.instance_id)
        handle = proxy_backend.redeem(reservation, child_request)
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, reservation.fencing_token)
        self.assertTrue(proxy_backend.confirm(handle))
        self.assertTrue(proxy_backend.touch(handle))
        self.assertTrue(self.backend.probe().lock_held)

    def test_handle_operations_serialized_with_release(self):
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        entered = threading.Event()
        proceed = threading.Event()
        original = self.backend._runtime_lock_held_by

        def slow_lock_check(conn, *, own_session):
            if own_session:
                entered.set()
                proceed.wait(2.0)
            return original(conn, own_session=own_session)

        confirm_result = {}
        with patch.object(self.backend, '_runtime_lock_held_by', side_effect=slow_lock_check):
            confirm_thread = threading.Thread(
                target=lambda: confirm_result.setdefault('value', self.backend.confirm(handle))
            )
            confirm_thread.start()
            self.assertTrue(entered.wait(2.0))
            release_done = threading.Event()

            def do_release():
                self.backend.release(handle)
                release_done.set()

            release_thread = threading.Thread(target=do_release)
            release_thread.start()
            time.sleep(0.1)
            self.assertFalse(release_done.is_set())
            self.assertIsNotNone(handle.native)
            proceed.set()
            confirm_thread.join(timeout=3.0)
            release_thread.join(timeout=3.0)
            self.assertFalse(confirm_thread.is_alive())
            self.assertFalse(release_thread.is_alive())
            self.assertTrue(confirm_result.get('value'))
        self.assertIsNone(handle.native)

    def test_acquire_reclaims_expired_reservation(self):
        reservation = self.backend.reserve(
            _request(),
            launcher_pid=os.getpid(),
            ttl_sec=-1,
        )
        self.assertEqual(reservation.fencing_token, 1)
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        self.assertEqual(handle.identity.fencing_token, 2)
        self.assertTrue(self.backend.confirm(handle))

    def test_reserve_reclaims_expired_reservation(self):
        first = self.backend.reserve(_request(), launcher_pid=os.getpid(), ttl_sec=-1)
        self.assertEqual(first.fencing_token, 1)
        second = self.backend.reserve(_request(), launcher_pid=os.getpid(), ttl_sec=60)
        self.assertEqual(second.fencing_token, 2)
        probe = self.backend.probe()
        self.assertEqual(probe.row.status.value, 'RESERVED')
        self.assertEqual(probe.row.fencing_token, 2)

    def test_confirm_fencing_mismatch_marks_lost_and_closes_connection(self):
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute(
                "UPDATE core_schedulerlease SET fencing_token = fencing_token + 1 WHERE key = %s",
                ('market_data_scheduler',),
            )
        self.assertFalse(self.backend.confirm(handle))
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        self.assertTrue(getattr(handle.native, 'closed', False))

    def test_touch_rowcount_zero_marks_lost_and_closes_connection(self):
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute(
                "UPDATE core_schedulerlease SET fencing_token = fencing_token + 1 WHERE key = %s",
                ('market_data_scheduler',),
            )
        with patch.object(self.backend, 'confirm', return_value=True):
            self.assertFalse(self.backend.touch(handle))
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.FENCING_MISMATCH)
        self.assertTrue(getattr(handle.native, 'closed', False))

    def test_release_orphaned_active_reconciles_matching_row_only(self):
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        row = self.backend.probe().row
        handle.native.close()
        handle.native = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.backend.probe().lock_held:
            time.sleep(0.05)
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status.value, 'ACTIVE')
        with self.assertRaises(LeaseAlreadyHeld):
            self.backend.release_orphaned_active(
                expected_instance_id=row.owner_instance_id,
                expected_fencing_token=row.fencing_token + 1,
            )
        self.assertTrue(
            self.backend.release_orphaned_active(
                expected_instance_id=row.owner_instance_id,
                expected_fencing_token=row.fencing_token,
            )
        )
        after = self.backend.probe()
        self.assertEqual(after.row.status.value, 'RELEASED')
        self.assertEqual(after.row.release_reason, 'orphaned_active_reclaimed')
        self.assertEqual(after.row.fencing_token, row.fencing_token)

    def test_old_fencing_token_cannot_write_after_new_owner(self):
        old = self.backend.acquire(_request())
        self.handles.append(old)
        self.backend.release(old)
        new = self.backend.acquire(_request())
        self.handles.append(new)
        self.assertEqual(new.identity.fencing_token, old.identity.fencing_token + 1)

        self.assertFalse(self.backend.confirm(old))
        self.assertFalse(self.backend.touch(old))
        probe = self.backend.probe()
        self.assertEqual(probe.row.owner_instance_id, new.identity.instance_id)
        self.assertEqual(probe.row.fencing_token, new.identity.fencing_token)

    def test_pg_terminate_backend_causes_lost_and_fail_stop(self):
        handle = self.backend.acquire(_request())
        self.handles.append(handle)
        with handle.native.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            backend_pid = cursor.fetchone()[0]

        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute('SELECT pg_terminate_backend(%s)', (backend_pid,))

        self.assertFalse(self.backend.confirm(handle))
        keeper = LeaseKeeper(
            self.backend,
            handle,
            KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
        )
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        self.assertTrue(handle.lease_lost)
        self.assertEqual(handle.lost_reason, ReasonCode.LEASE_LOST)

        # No auto-reacquire after LOST.
        calls_after = self.backend.probe()
        self.assertFalse(calls_after.lock_held)
        self.assertEqual(keeper.run_once(), KeeperState.LOST)
        self.assertFalse(self.backend.confirm(handle))

        # Row remains orphaned ACTIVE, but the old process is still alive:
        # resolver must not declare STOPPED, only UNKNOWN.
        process_probe = probe_process(
            handle.identity.pid,
            handle.identity.process_identity,
            handle.identity.host_id,
        )
        self.assertEqual(process_probe.state, ProcessState.ALIVE)
        state = EffectiveStateResolver().resolve(
            StateInputs(
                heartbeat=None,
                lease_probe=calls_after,
                process_probe=process_probe,
                enrollment_complete=True,
                legacy_evidence=detect_legacy_evidence(heartbeat=None, lease_probe=calls_after),
            )
        )
        self.assertEqual(state.state, SchedulerState.UNKNOWN)
        self.assertFalse(state.can_start)

    def test_network_blackhole_fails_stop_without_auto_reacquire(self):
        info = conninfo_to_dict(self.dsn)
        proxy = _TcpProxy(str(info.get('host') or '127.0.0.1'), int(info.get('port') or 5432))
        self.proxies.append(proxy)
        proxy_dsn = make_conninfo(
            host='127.0.0.1',
            port=proxy.port,
            user=info.get('user'),
            password=info.get('password'),
            dbname=info.get('dbname'),
            connect_timeout=2,
        )
        proxy_backend = PostgresAdvisoryLeaseBackend(
            proxy_dsn,
            connect_timeout=2,
            statement_timeout_ms=300,
        )
        handle = proxy_backend.acquire(_request())
        try:
            self.assertTrue(proxy_backend.confirm(handle))
            proxy.pause()
            keeper = LeaseKeeper(
                proxy_backend,
                handle,
                KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
            )
            self.assertEqual(keeper.run_once(), KeeperState.LOST)
            self.assertTrue(handle.lease_lost)
            self.assertEqual(handle.lost_reason, ReasonCode.LEASE_LOST)
            self.assertEqual(keeper.run_once(), KeeperState.LOST)
        finally:
            try:
                proxy_backend.release(handle)
            except Exception:
                pass

    def test_abrupt_tcp_cut_connection_lost_fails_stop(self):
        info = conninfo_to_dict(self.dsn)
        proxy = _TcpProxy(str(info.get('host') or '127.0.0.1'), int(info.get('port') or 5432))
        self.proxies.append(proxy)
        proxy_dsn = make_conninfo(
            host='127.0.0.1',
            port=proxy.port,
            user=info.get('user'),
            password=info.get('password'),
            dbname=info.get('dbname'),
            connect_timeout=2,
        )
        proxy_backend = PostgresAdvisoryLeaseBackend(proxy_dsn, connect_timeout=2)
        handle = proxy_backend.acquire(_request())
        try:
            self.assertTrue(proxy_backend.confirm(handle))
            proxy.close()
            keeper = LeaseKeeper(
                proxy_backend,
                handle,
                KeeperConfig(interval_sec=0.02, query_timeout_sec=1.0, retry_delay_sec=0.0, max_attempts_per_tick=2),
            )
            self.assertEqual(keeper.run_once(), KeeperState.LOST)
            self.assertTrue(handle.lease_lost)
            self.assertEqual(handle.lost_reason, ReasonCode.LEASE_LOST)
        finally:
            try:
                proxy_backend.release(handle)
            except Exception:
                pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.backend.probe().lock_held:
            time.sleep(0.05)
        self.assertFalse(self.backend.probe().lock_held)

    def test_pg_terminate_backend_lock_release_allows_orphan_reclaim(self):
        request = _request()
        handle = self.backend.acquire(request)
        self.handles.append(handle)
        with handle.native.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            backend_pid = cursor.fetchone()[0]
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute('SELECT pg_terminate_backend(%s)', (backend_pid,))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.backend.probe().lock_held:
            time.sleep(0.05)
        probe = self.backend.probe()
        self.assertFalse(probe.lock_held)
        self.assertEqual(probe.row.status.value, 'ACTIVE')
        self.assertEqual(probe.row.fencing_token, 1)

        # The owner process is still alive (test process), so resolver is UNKNOWN.
        process_probe = ProcessProbe(ProcessState.ALIVE, ReasonCode.ALIVE_VERIFIED)
        state = EffectiveStateResolver().resolve(
            StateInputs(
                heartbeat=None,
                lease_probe=probe,
                process_probe=process_probe,
                enrollment_complete=True,
                legacy_evidence=detect_legacy_evidence(heartbeat=None, lease_probe=probe),
            )
        )
        self.assertEqual(state.state, SchedulerState.UNKNOWN)
        self.assertEqual(state.reason_code, ReasonCode.LEASE_LOST_PROCESS_ALIVE)

        next_handle = self.backend.acquire(_request())
        self.handles.append(next_handle)
        self.assertEqual(next_handle.identity.fencing_token, 2)

    def test_two_simultaneous_processes_only_one_acquires(self):
        start_at = time.time() + 0.8
        first = self._spawn('try', wait_until=start_at, hold_sec=0.6)
        second = self._spawn('try', wait_until=start_at, hold_sec=0.6)
        out1, _ = first.communicate(timeout=15)
        out2, _ = second.communicate(timeout=15)
        results = [json.loads(out1.strip().splitlines()[-1]), json.loads(out2.strip().splitlines()[-1])]
        successes = [row for row in results if row.get('ok')]
        self.assertEqual(len(successes), 1, results)
        loser = next(row for row in results if not row.get('ok'))
        self.assertIn('LeaseAlreadyHeld', loser.get('error', ''))

    def test_kill_holder_releases_advisory_lock_and_fencing_increments(self):
        holder = self._spawn('hold')
        holder_info = self._read_json_line(holder)
        self.assertTrue(holder_info['ok'], holder_info)

        probe = self.backend.probe()
        self.assertTrue(probe.lock_held)
        self.assertEqual(probe.row.fencing_token, 1)

        contender = self._spawn('try')
        out, _ = contender.communicate(timeout=10)
        contender_info = json.loads(out.strip().splitlines()[-1])
        self.assertFalse(contender_info['ok'])
        self.assertIn('LeaseAlreadyHeld', contender_info['error'])

        holder.kill()
        holder.wait(timeout=10)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.backend.probe().lock_held:
            time.sleep(0.05)
        crashed = self.backend.probe()
        self.assertTrue(crashed.authority_available)
        self.assertFalse(crashed.lock_held)
        self.assertEqual(crashed.row.status.value, 'ACTIVE')
        self.assertEqual(crashed.row.fencing_token, 1)

        inspector = get_default_inspector()
        process_probe = probe_process(
            holder_info['pid'],
            holder_info['process_identity'],
            holder_info.get('host_id'),
            inspector=inspector,
        )
        state = EffectiveStateResolver().resolve(
            StateInputs(
                heartbeat=None,
                lease_probe=crashed,
                process_probe=process_probe,
                enrollment_complete=True,
                legacy_evidence=detect_legacy_evidence(heartbeat=None, lease_probe=crashed),
            )
        )
        self.assertEqual(state.state, SchedulerState.STOPPED, state)
        self.assertEqual(state.reason_code, ReasonCode.CLEAN_AFTER_CRASH)
        self.assertTrue(state.can_start)

        next_proc = self._spawn('try')
        out, _ = next_proc.communicate(timeout=10)
        next_info = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(next_info['ok'], next_info)
        self.assertEqual(next_info['fencing_token'], 2)
        after = self.backend.probe()
        self.assertFalse(after.lock_held)
        self.assertEqual(after.row.status.value, 'RELEASED')
        self.assertEqual(after.row.fencing_token, 2)


if __name__ == '__main__':
    unittest.main()
