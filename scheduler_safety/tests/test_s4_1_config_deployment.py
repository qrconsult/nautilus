from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scheduler_safety.config import (
    DEFAULT_HEARTBEAT_FRESH_MINUTES,
    DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS,
    DEFAULT_KEEPER_INTERVAL_SEC,
    DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK,
    DEFAULT_KEEPER_QUERY_TIMEOUT_SEC,
    DEFAULT_KEEPER_RETRY_DELAY_SEC,
    DEFAULT_RESERVATION_TTL_SECONDS,
    DEFAULT_SAFETY_TTL_SECONDS,
    DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS,
    LeaseMode,
    SchedulerSafetyConfig,
    load_scheduler_safety_config,
)
from scheduler_safety.deployment import (
    DeploymentReason,
    SQLiteDeploymentGuard,
    build_sqlite_domain_id,
)
from scheduler_safety.keeper import KeeperConfig
from scheduler_safety.resolver import EffectiveStateResolver
from scheduler_safety.schema import create_sqlite_schema

ROOT = Path(__file__).resolve().parents[2]
CHILD = Path(__file__).with_name('s4_1_guard_child.py')


class ConfigModelTests(unittest.TestCase):
    def test_missing_mode_is_unknown_and_enrollment_defaults_false(self):
        cfg = load_scheduler_safety_config({})
        self.assertEqual(cfg.lease_mode, LeaseMode.UNKNOWN)
        self.assertFalse(cfg.enrollment_complete)
        self.assertIn('lease_mode_missing', cfg.validation_errors_now())
        self.assertFalse(cfg.is_valid)

    def test_invalid_mode_is_unknown(self):
        cfg = load_scheduler_safety_config({'NAUTILUS_SCHEDULER_LEASE_MODE': 'postgres'})
        self.assertEqual(cfg.lease_mode, LeaseMode.UNKNOWN)
        self.assertIn('lease_mode_invalid', cfg.validation_errors_now())

    def test_postgres_mode_is_parsed_but_not_sqlite_profile(self):
        cfg = load_scheduler_safety_config({'NAUTILUS_SCHEDULER_LEASE_MODE': 'postgres_shared'})
        self.assertEqual(cfg.lease_mode, LeaseMode.POSTGRES_SHARED)
        self.assertTrue(cfg.is_valid)
        self.assertFalse(cfg.is_sqlite_single_host)

    def test_enrollment_true_only_by_explicit_value(self):
        self.assertTrue(load_scheduler_safety_config({
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': '1',
        }).enrollment_complete)
        self.assertTrue(load_scheduler_safety_config({
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': 'true',
        }).enrollment_complete)
        self.assertFalse(load_scheduler_safety_config({
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
        }).enrollment_complete)

    def test_invalid_enrollment_value_is_false_and_invalid(self):
        cfg = load_scheduler_safety_config({
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': 'maybe',
        })
        self.assertFalse(cfg.enrollment_complete)
        self.assertIn('enrollment_invalid', cfg.validation_errors_now())
        self.assertFalse(cfg.is_valid)

    def test_single_source_of_safety_parameters(self):
        cfg = SchedulerSafetyConfig(lease_mode=LeaseMode.SQLITE_SINGLE_HOST)
        self.assertEqual(cfg.keeper_interval_sec, DEFAULT_KEEPER_INTERVAL_SEC)
        self.assertEqual(cfg.keeper_query_timeout_sec, DEFAULT_KEEPER_QUERY_TIMEOUT_SEC)
        self.assertEqual(cfg.keeper_retry_delay_sec, DEFAULT_KEEPER_RETRY_DELAY_SEC)
        self.assertEqual(cfg.keeper_max_attempts_per_tick, DEFAULT_KEEPER_MAX_ATTEMPTS_PER_TICK)
        self.assertEqual(cfg.heartbeat_fresh_minutes, DEFAULT_HEARTBEAT_FRESH_MINUTES)
        self.assertEqual(cfg.heartbeat_future_skew_seconds, DEFAULT_HEARTBEAT_FUTURE_SKEW_SECONDS)
        self.assertEqual(cfg.safety_ttl_seconds, DEFAULT_SAFETY_TTL_SECONDS)
        self.assertEqual(cfg.safety_ttl_seconds, cfg.heartbeat_fresh_seconds)
        self.assertEqual(cfg.reservation_ttl_seconds, DEFAULT_RESERVATION_TTL_SECONDS)
        self.assertEqual(cfg.watchdog_max_blocking_threads, DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS)
        self.assertTrue(cfg.is_valid)

        keeper_cfg = KeeperConfig()
        self.assertEqual(keeper_cfg.interval_sec, cfg.keeper_interval_sec)
        self.assertEqual(keeper_cfg.query_timeout_sec, cfg.keeper_query_timeout_sec)
        self.assertEqual(keeper_cfg.retry_delay_sec, cfg.keeper_retry_delay_sec)
        self.assertEqual(keeper_cfg.max_attempts_per_tick, cfg.keeper_max_attempts_per_tick)
        resolver = EffectiveStateResolver()
        self.assertEqual(resolver.heartbeat_fresh_minutes, cfg.heartbeat_fresh_minutes)
        self.assertEqual(resolver.heartbeat_future_skew_seconds, cfg.heartbeat_future_skew_seconds)


class DeploymentGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'canonical.sqlite3'
        self.lock = self.root / 'scheduler_lease.lock'
        create_sqlite_schema(self.db)
        self.config = SchedulerSafetyConfig(lease_mode=LeaseMode.SQLITE_SINGLE_HOST)
        self.host = 'win:test-host'
        self.domain = build_sqlite_domain_id(self.host, self.db, self.lock)

    def _check(self, **overrides):
        config = overrides.pop('config', self.config)
        values = dict(
            db_engine='sqlite',
            db_path=self.db,
            lock_path=self.lock,
            host_id=self.host,
            current_host_id_value=self.host,
            source='worker',
            expected_domain_id=self.domain,
        )
        values.update(overrides)
        return SQLiteDeploymentGuard.check(config, **values)

    def test_valid_sqlite_profile_allows_deployment_but_not_start_until_enrolled(self):
        result = self._check()
        self.assertTrue(result.allowed)
        self.assertEqual(result.reason, DeploymentReason.OK)
        self.assertEqual(result.domain_id, self.domain)
        self.assertFalse(result.enrollment_complete)
        self.assertFalse(result.start_allowed)

    def test_enrollment_true_sets_start_allowed(self):
        cfg = SchedulerSafetyConfig(
            lease_mode=LeaseMode.SQLITE_SINGLE_HOST,
            enrollment_complete=True,
        )
        result = self._check(config=cfg)
        self.assertTrue(result.allowed)
        self.assertTrue(result.start_allowed)
        self.assertTrue(result.enrollment_complete)

    def test_missing_and_invalid_config_rejected(self):
        self.assertEqual(
            SQLiteDeploymentGuard.check(None, db_engine='sqlite', db_path=self.db, lock_path=self.lock, host_id=self.host, current_host_id_value=self.host).reason,
            DeploymentReason.CONFIG_MISSING,
        )
        missing = self._check(config=load_scheduler_safety_config({}))
        self.assertFalse(missing.allowed)
        self.assertEqual(missing.reason, DeploymentReason.LEASE_MODE_UNKNOWN)
        invalid = load_scheduler_safety_config({
            'NAUTILUS_SCHEDULER_LEASE_MODE': 'sqlite_single_host',
            'NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE': 'maybe',
        })
        invalid_result = self._check(config=invalid)
        self.assertFalse(invalid_result.allowed)
        self.assertEqual(invalid_result.reason, DeploymentReason.CONFIG_INVALID)

    def test_postgres_engine_and_mode_rejected(self):
        for engine in ('postgres', 'postgresql', 'django.db.backends.postgresql', None, 'unknown'):
            result = self._check(db_engine=engine)
            self.assertFalse(result.allowed)
            self.assertEqual(result.reason, DeploymentReason.DB_ENGINE_NOT_SQLITE)
        pg_cfg = SchedulerSafetyConfig(lease_mode=LeaseMode.POSTGRES_SHARED)
        result = self._check(config=pg_cfg)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, DeploymentReason.LEASE_MODE_NOT_SQLITE)

    def test_docker_source_and_container_rejected(self):
        result = self._check(source='docker')
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, DeploymentReason.DOCKER_SCHEDULER_FORBIDDEN)
        result = self._check(in_container=True)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, DeploymentReason.DOCKER_CONTAINER_FORBIDDEN)
        result = self._check(source='strange')
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, DeploymentReason.SOURCE_UNSUPPORTED)

    def test_host_identity_missing_mismatch_and_unavailable(self):
        result = self._check(host_id=None)
        self.assertEqual(result.reason, DeploymentReason.HOST_ID_MISSING)
        result = self._check(host_id='win:other')
        self.assertEqual(result.reason, DeploymentReason.HOST_ID_MISMATCH)
        with patch('scheduler_safety.deployment.current_host_id', return_value=None):
            result = self._check(current_host_id_value=None)
        self.assertEqual(result.reason, DeploymentReason.HOST_ID_UNAVAILABLE)

    def test_db_path_checks(self):
        self.assertEqual(self._check(db_path=None).reason, DeploymentReason.DB_PATH_MISSING)
        self.assertEqual(self._check(db_path=Path('relative.sqlite3')).reason, DeploymentReason.DB_PATH_NOT_ABSOLUTE)
        self.assertEqual(self._check(db_path=self.root / 'missing.sqlite3').reason, DeploymentReason.DB_PATH_NOT_FILE)
        self.assertEqual(self._check(db_path=Path(r'\\server\share\db.sqlite3')).reason, DeploymentReason.DB_PATH_NETWORK)

    def test_lock_path_checks(self):
        self.assertEqual(self._check(lock_path=None).reason, DeploymentReason.LOCK_PATH_MISSING)
        self.assertEqual(self._check(lock_path=Path('relative.lock')).reason, DeploymentReason.LOCK_PATH_NOT_ABSOLUTE)
        self.assertEqual(self._check(lock_path=self.root / 'missing_parent' / 'lease.lock').reason, DeploymentReason.LOCK_PARENT_MISSING)
        directory = self.root / 'lockdir'
        directory.mkdir()
        self.assertEqual(self._check(lock_path=directory).reason, DeploymentReason.LOCK_PATH_NOT_FILE)

    def test_domain_and_canonical_path_mismatch_rejected(self):
        other_db = self.root / 'other.sqlite3'
        create_sqlite_schema(other_db)
        other_lock = self.root / 'other.lock'
        self.assertEqual(self._check(expected_domain_id='sqlite:other:0:0').reason, DeploymentReason.DOMAIN_MISMATCH)
        self.assertEqual(self._check(canonical_db_path=other_db).reason, DeploymentReason.CANONICAL_DB_MISMATCH)
        self.assertEqual(self._check(canonical_lock_path=other_lock).reason, DeploymentReason.CANONICAL_LOCK_MISMATCH)
        self.assertEqual(
            build_sqlite_domain_id(self.host, other_db, self.lock) == self.domain,
            False,
        )
        self.assertEqual(
            build_sqlite_domain_id('win:other-host', self.db, self.lock) == self.domain,
            False,
        )
        self.assertEqual(
            build_sqlite_domain_id(self.host, self.db, other_lock) == self.domain,
            False,
        )

    def test_multiple_processes_on_same_host_only_one_gets_lease(self):
        wait_until = time.time() + 0.8
        procs = []
        for _ in range(2):
            env = os.environ.copy()
            env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
            procs.append(subprocess.Popen(
                [
                    sys.executable, str(CHILD), 'try',
                    '--db', str(self.db), '--lock', str(self.lock),
                    '--host', self.host, '--wait-until', str(wait_until), '--hold-sec', '0.5',
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ))
        self.addCleanup(lambda: [p.kill() for p in procs if p.poll() is None])
        results = []
        for proc in procs:
            try:
                out, err = proc.communicate(timeout=15)
            finally:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
            line = out.strip().splitlines()[-1] if out.strip() else ''
            if not line:
                self.fail(f'child produced no output; stderr={err!r}')
            results.append(json.loads(line))
        successes = [r for r in results if r.get('ok')]
        self.assertEqual(len(successes), 1, results)
        loser = next(r for r in results if not r.get('ok'))
        self.assertIn('LeaseAlreadyHeld', loser.get('error', ''))
        self.assertEqual(successes[0]['domain_id'], self.domain)


if __name__ == '__main__':
    unittest.main()
