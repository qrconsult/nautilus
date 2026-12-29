"""SQLite single-host deployment/domain guard (S4.1 foundation).

The guard is intentionally pure/isolated: it does not start, stop or mutate
scheduler processes, databases or configuration. Callers in S4.2 will pass
the current deployment facts and refuse start when ``allowed`` is false.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import os
from pathlib import Path

from .config import LeaseMode, SchedulerSafetyConfig
from .process import get_default_inspector


class DeploymentReason(str, Enum):
    OK = 'ok'
    CONFIG_MISSING = 'config_missing'
    CONFIG_INVALID = 'config_invalid'
    LEASE_MODE_UNKNOWN = 'lease_mode_unknown'
    LEASE_MODE_NOT_SQLITE = 'lease_mode_not_sqlite_single_host'
    LEASE_MODE_NOT_POSTGRES = 'lease_mode_not_postgres_shared'
    DB_ENGINE_NOT_SQLITE = 'db_engine_not_sqlite'
    DB_ENGINE_NOT_POSTGRES = 'db_engine_not_postgres'
    PG_TARGET_MISSING = 'pg_target_missing'
    DOCKER_SCHEDULER_FORBIDDEN = 'docker_scheduler_forbidden'
    DOCKER_CONTAINER_FORBIDDEN = 'docker_container_forbidden'
    SOURCE_UNSUPPORTED = 'source_unsupported'
    HOST_ID_MISSING = 'host_id_missing'
    HOST_ID_UNAVAILABLE = 'host_id_unavailable'
    HOST_ID_MISMATCH = 'host_id_mismatch'
    DB_PATH_MISSING = 'db_path_missing'
    DB_PATH_NOT_ABSOLUTE = 'db_path_not_absolute'
    DB_PATH_NETWORK = 'db_path_network_forbidden'
    DB_PATH_NOT_FILE = 'db_path_not_file'
    LOCK_PATH_MISSING = 'lock_path_missing'
    LOCK_PATH_NOT_ABSOLUTE = 'lock_path_not_absolute'
    LOCK_PATH_NETWORK = 'lock_path_network_forbidden'
    LOCK_PARENT_MISSING = 'lock_parent_missing'
    LOCK_PATH_NOT_FILE = 'lock_path_not_file'
    CANONICAL_DB_MISMATCH = 'canonical_db_path_mismatch'
    CANONICAL_LOCK_MISMATCH = 'canonical_lock_path_mismatch'
    DOMAIN_MISMATCH = 'lease_domain_id_mismatch'


@dataclass(frozen=True)
class DeploymentCheckResult:
    allowed: bool
    reason: DeploymentReason
    domain_id: str | None = None
    lease_mode: LeaseMode = LeaseMode.UNKNOWN
    enrollment_complete: bool = False
    db_path: str | None = None
    lock_path: str | None = None
    host_id: str | None = None
    detail: str = ''

    @property
    def start_allowed(self) -> bool:
        return self.allowed and self.enrollment_complete


def current_host_id() -> str | None:
    try:
        inspector = get_default_inspector()
        getter = getattr(inspector, 'get_host_id', None)
        if callable(getter):
            return getter()
    except Exception:
        return None
    return None


def _normalise_host(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def _is_network_path(path: Path) -> bool:
    text = str(path)
    # UNC paths and POSIX //host/share paths cannot be trusted for SQLite lock.
    return text.startswith('\\\\') or text.startswith('//')


def _absolute_path(value: Path | str | None) -> Path | None:
    if value is None or str(value).strip() == '':
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        return None
    return path


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve(strict=False))).casefold()


def build_sqlite_domain_id(host_id: str, db_path: Path | str, lock_path: Path | str) -> str:
    host = _normalise_host(host_id)
    if not host:
        raise ValueError('host_id is required for sqlite lease domain')
    db = _absolute_path(db_path)
    lock = _absolute_path(lock_path)
    if db is None or lock is None:
        raise ValueError('db_path and lock_path must be absolute')
    db_hash = hashlib.sha256(_path_key(db).encode('utf-8')).hexdigest()[:32]
    lock_hash = hashlib.sha256(_path_key(lock).encode('utf-8')).hexdigest()[:32]
    return f'sqlite:{host}:{db_hash}:{lock_hash}'


class SQLiteDeploymentGuard:
    """Fail-closed deployment guard for the SQLite single-host profile."""

    @staticmethod
    def check(
        config: SchedulerSafetyConfig | None,
        *,
        db_engine: str | None,
        db_path: Path | str | None,
        lock_path: Path | str | None,
        host_id: str | None,
        current_host_id_value: str | None = None,
        source: str | None = None,
        in_container: bool = False,
        expected_domain_id: str | None = None,
        canonical_db_path: Path | str | None = None,
        canonical_lock_path: Path | str | None = None,
    ) -> DeploymentCheckResult:
        if config is None:
            return DeploymentCheckResult(False, DeploymentReason.CONFIG_MISSING)
        if config.lease_mode == LeaseMode.UNKNOWN:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LEASE_MODE_UNKNOWN,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
            )
        if config.lease_mode != LeaseMode.SQLITE_SINGLE_HOST:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LEASE_MODE_NOT_SQLITE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'unsupported lease mode: {config.lease_mode.value}',
            )
        errors = config.validation_errors_now()
        if errors:
            return DeploymentCheckResult(
                False,
                DeploymentReason.CONFIG_INVALID,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=','.join(errors),
            )

        engine = str(db_engine or '').strip().lower()
        if engine not in ('sqlite', 'sqlite3', 'django.db.backends.sqlite3'):
            return DeploymentCheckResult(
                False,
                DeploymentReason.DB_ENGINE_NOT_SQLITE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'db_engine={db_engine!r}',
            )

        effective_source = source
        if effective_source is None:
            effective_source = os.environ.get('NAUTILUS_SCHEDULER_SOURCE', '')
        effective_source = str(effective_source or '').strip().lower()
        if effective_source == 'docker' or in_container:
            reason = (
                DeploymentReason.DOCKER_SCHEDULER_FORBIDDEN
                if effective_source == 'docker'
                else DeploymentReason.DOCKER_CONTAINER_FORBIDDEN
            )
            return DeploymentCheckResult(
                False,
                reason,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'source={effective_source!r}, in_container={in_container}',
            )
        if effective_source not in ('', 'in_app', 'worker', 'local'):
            return DeploymentCheckResult(
                False,
                DeploymentReason.SOURCE_UNSUPPORTED,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'source={effective_source!r}',
            )

        host = _normalise_host(host_id)
        if not host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_MISSING,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
            )
        current_host = _normalise_host(current_host_id_value)
        if current_host is None:
            current_host = _normalise_host(current_host_id())
        if not current_host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_UNAVAILABLE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
            )
        if host != current_host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_MISMATCH,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                detail=f'current={current_host}',
            )

        db_abs = _absolute_path(db_path)
        if db_abs is None:
            return DeploymentCheckResult(
                False,
                DeploymentReason.DB_PATH_MISSING if not db_path else DeploymentReason.DB_PATH_NOT_ABSOLUTE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
            )
        if _is_network_path(db_abs):
            return DeploymentCheckResult(
                False,
                DeploymentReason.DB_PATH_NETWORK,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
            )
        try:
            if not db_abs.exists() or not db_abs.is_file():
                return DeploymentCheckResult(
                    False,
                    DeploymentReason.DB_PATH_NOT_FILE,
                    lease_mode=config.lease_mode,
                    enrollment_complete=config.enrollment_complete,
                    host_id=host,
                    db_path=str(db_abs),
                )
        except OSError as exc:
            return DeploymentCheckResult(
                False,
                DeploymentReason.DB_PATH_NOT_FILE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
                detail=str(exc),
            )

        lock_abs = _absolute_path(lock_path)
        if lock_abs is None:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LOCK_PATH_MISSING if not lock_path else DeploymentReason.LOCK_PATH_NOT_ABSOLUTE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
            )
        if _is_network_path(lock_abs):
            return DeploymentCheckResult(
                False,
                DeploymentReason.LOCK_PATH_NETWORK,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
                lock_path=str(lock_abs),
            )
        try:
            if not lock_abs.parent.exists() or not lock_abs.parent.is_dir():
                return DeploymentCheckResult(
                    False,
                    DeploymentReason.LOCK_PARENT_MISSING,
                    lease_mode=config.lease_mode,
                    enrollment_complete=config.enrollment_complete,
                    host_id=host,
                    db_path=str(db_abs),
                    lock_path=str(lock_abs),
                )
            if lock_abs.exists() and not lock_abs.is_file():
                return DeploymentCheckResult(
                    False,
                    DeploymentReason.LOCK_PATH_NOT_FILE,
                    lease_mode=config.lease_mode,
                    enrollment_complete=config.enrollment_complete,
                    host_id=host,
                    db_path=str(db_abs),
                    lock_path=str(lock_abs),
                )
        except OSError as exc:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LOCK_PATH_NOT_FILE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
                lock_path=str(lock_abs),
                detail=str(exc),
            )

        if canonical_db_path is not None:
            canonical_db = _absolute_path(canonical_db_path)
            if canonical_db is None or _path_key(canonical_db) != _path_key(db_abs):
                return DeploymentCheckResult(
                    False,
                    DeploymentReason.CANONICAL_DB_MISMATCH,
                    lease_mode=config.lease_mode,
                    enrollment_complete=config.enrollment_complete,
                    host_id=host,
                    db_path=str(db_abs),
                    lock_path=str(lock_abs),
                )
        if canonical_lock_path is not None:
            canonical_lock = _absolute_path(canonical_lock_path)
            if canonical_lock is None or _path_key(canonical_lock) != _path_key(lock_abs):
                return DeploymentCheckResult(
                    False,
                    DeploymentReason.CANONICAL_LOCK_MISMATCH,
                    lease_mode=config.lease_mode,
                    enrollment_complete=config.enrollment_complete,
                    host_id=host,
                    db_path=str(db_abs),
                    lock_path=str(lock_abs),
                )

        domain_id = build_sqlite_domain_id(host, db_abs, lock_abs)
        if expected_domain_id is not None and str(expected_domain_id).strip() != domain_id:
            return DeploymentCheckResult(
                False,
                DeploymentReason.DOMAIN_MISMATCH,
                domain_id=domain_id,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                db_path=str(db_abs),
                lock_path=str(lock_abs),
                detail=f'expected={expected_domain_id!r}',
            )

        return DeploymentCheckResult(
            True,
            DeploymentReason.OK,
            domain_id=domain_id,
            lease_mode=config.lease_mode,
            enrollment_complete=config.enrollment_complete,
            db_path=str(db_abs),
            lock_path=str(lock_abs),
            host_id=host,
        )


def build_postgres_domain_id(host_id: str, pg_target_key: str) -> str:
    host = _normalise_host(host_id)
    target = str(pg_target_key or '').strip()
    if not host:
        raise ValueError('host_id is required for postgres lease domain')
    if not target:
        raise ValueError('pg_target_key is required for postgres lease domain')
    target_hash = hashlib.sha256(target.encode('utf-8')).hexdigest()[:32]
    return f'postgres:{host}:{target_hash}'


class PostgresDeploymentGuard:
    """Fail-closed deployment guard for PostgreSQL shared/advisory lease."""

    @staticmethod
    def check(
        config: SchedulerSafetyConfig | None,
        *,
        db_engine: str | None,
        pg_target_key: str | None,
        host_id: str | None,
        current_host_id_value: str | None = None,
        source: str | None = None,
        in_container: bool = False,
        expected_domain_id: str | None = None,
    ) -> DeploymentCheckResult:
        if config is None:
            return DeploymentCheckResult(False, DeploymentReason.CONFIG_MISSING)
        if config.lease_mode == LeaseMode.UNKNOWN:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LEASE_MODE_UNKNOWN,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
            )
        if config.lease_mode != LeaseMode.POSTGRES_SHARED:
            return DeploymentCheckResult(
                False,
                DeploymentReason.LEASE_MODE_NOT_POSTGRES,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'unsupported lease mode: {config.lease_mode.value}',
            )
        errors = config.validation_errors_now()
        if errors:
            return DeploymentCheckResult(
                False,
                DeploymentReason.CONFIG_INVALID,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=','.join(errors),
            )

        engine = str(db_engine or '').strip().lower()
        if engine not in (
            'postgres', 'postgresql',
            'django.db.backends.postgresql', 'django.db.backends.postgresql_psycopg2',
        ):
            return DeploymentCheckResult(
                False,
                DeploymentReason.DB_ENGINE_NOT_POSTGRES,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'db_engine={db_engine!r}',
            )

        effective_source = source
        if effective_source is None:
            effective_source = os.environ.get('NAUTILUS_SCHEDULER_SOURCE', '')
        effective_source = str(effective_source or '').strip().lower()
        if effective_source == 'docker' or in_container:
            reason = (
                DeploymentReason.DOCKER_SCHEDULER_FORBIDDEN
                if effective_source == 'docker'
                else DeploymentReason.DOCKER_CONTAINER_FORBIDDEN
            )
            return DeploymentCheckResult(
                False,
                reason,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                detail=f'source={effective_source!r}, in_container={in_container}',
            )

        host = _normalise_host(host_id)
        if not host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_MISSING,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
            )
        current_host = _normalise_host(current_host_id_value)
        if not current_host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_UNAVAILABLE,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
            )
        if host != current_host:
            return DeploymentCheckResult(
                False,
                DeploymentReason.HOST_ID_MISMATCH,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                detail=f'configured={host!r}, current={current_host!r}',
            )

        target_clean = str(pg_target_key or '').strip()
        if not target_clean:
            return DeploymentCheckResult(
                False,
                DeploymentReason.PG_TARGET_MISSING,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
            )

        domain_id = build_postgres_domain_id(host, target_clean)
        if expected_domain_id and expected_domain_id != domain_id:
            return DeploymentCheckResult(
                False,
                DeploymentReason.DOMAIN_MISMATCH,
                domain_id=domain_id,
                lease_mode=config.lease_mode,
                enrollment_complete=config.enrollment_complete,
                host_id=host,
                detail=f'expected={expected_domain_id!r}',
            )

        return DeploymentCheckResult(
            True,
            DeploymentReason.OK,
            domain_id=domain_id,
            lease_mode=config.lease_mode,
            enrollment_complete=config.enrollment_complete,
            host_id=host,
        )


__all__ = [
    'DeploymentCheckResult',
    'DeploymentReason',
    'PostgresDeploymentGuard',
    'SQLiteDeploymentGuard',
    'build_postgres_domain_id',
    'build_sqlite_domain_id',
    'current_host_id',
]
