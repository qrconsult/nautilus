"""Lease backends: PostgreSQL session advisory lock and SQLite OS file lock.

The lease authority is always the external lock (PostgreSQL session advisory
lock or an OS file lock). The ``core_schedulerlease`` row carries identity,
fencing and observability; it is never authoritative by itself.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import DEFAULT_RESERVATION_TTL_SECONDS, DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS
from .schema import COLUMNS, LEASE_KEY, SCHEMA_SQL_POSTGRES, create_sqlite_schema
from .types import (
    LeaseHandle,
    LeaseProbe,
    LeaseRequest,
    LeaseReservation,
    LeaseStatus,
    OwnerType,
    ReasonCode,
    SchedulerIdentity,
    SchedulerLeaseRecord,
    Source,
)

ADVISORY_NAMESPACE = 0x4E415554  # 1312900436
RUNTIME_LOCK_KEY = 1
LAUNCH_LOCK_KEY = 2


class LeaseError(RuntimeError):
    """Base error for lease conflicts and probe failures."""


class LeaseAlreadyHeld(LeaseError):
    """Another owner currently holds the lease authority."""


class LeaseReserved(LeaseError):
    """A managed-worker reservation exists or does not match the child."""


class LeaseProbeFailed(LeaseError):
    """The backend could not be probed reliably."""


class FencingMismatch(LeaseError):
    """The caller's fencing token/identity no longer matches the lease row."""


class LeaseWatchdogCapacityExceeded(TimeoutError):
    """All bounded client-side PostgreSQL watchdog slots are busy."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _as_datetime(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _as_source(value) -> Source | None:
    if value in (None, ''):
        return None
    return value if isinstance(value, Source) else Source(str(value))


def _as_owner(value) -> OwnerType | None:
    if value in (None, ''):
        return None
    return value if isinstance(value, OwnerType) else OwnerType(str(value))


def _record_from_mapping(mapping: dict) -> SchedulerLeaseRecord:
    return SchedulerLeaseRecord(
        key=mapping['key'],
        backend=mapping['backend'],
        status=LeaseStatus(mapping['status']),
        owner_instance_id=mapping.get('owner_instance_id'),
        fencing_token=int(mapping.get('fencing_token') or 0),
        lease_domain_id=mapping.get('lease_domain_id'),
        source=_as_source(mapping.get('source')),
        owner_type=_as_owner(mapping.get('owner_type')),
        enrollment_version=mapping.get('enrollment_version'),
        pid=mapping.get('pid'),
        process_identity=mapping.get('process_identity'),
        process_started_at=_as_datetime(mapping.get('process_started_at')),
        host_id=mapping.get('host_id'),
        boot_id=mapping.get('boot_id'),
        instance_started_at=_as_datetime(mapping.get('instance_started_at')),
        acquired_at=_as_datetime(mapping.get('acquired_at')),
        reserved_until=_as_datetime(mapping.get('reserved_until')),
        launcher_pid=mapping.get('launcher_pid'),
        heartbeat_at=_as_datetime(mapping.get('heartbeat_at')),
        released_at=_as_datetime(mapping.get('released_at')),
        release_reason=mapping.get('release_reason'),
        updated_at=_as_datetime(mapping.get('updated_at')),
    )


def _identity_from_request(request: LeaseRequest, token: int, backend: str) -> SchedulerIdentity:
    return SchedulerIdentity(
        instance_id=request.instance_id,
        fencing_token=token,
        source=request.source if isinstance(request.source, Source) else Source(request.source),
        owner_type=request.owner_type if isinstance(request.owner_type, OwnerType) else OwnerType(request.owner_type),
        lease_backend=backend,
        pid=request.pid,
        process_identity=request.process_identity,
        process_started_at=request.process_started_at,
        host_id=request.host_id,
        boot_id=request.boot_id,
        enrollment_version=request.enrollment_version,
        instance_started_at=request.instance_started_at,
        lease_domain_id=request.lease_domain_id,
    )


def _active_values(
    *,
    backend: str,
    token: int,
    request: LeaseRequest,
    now: datetime,
    launcher_pid: int | None = None,
) -> dict:
    return {
        'key': LEASE_KEY,
        'backend': backend,
        'status': LeaseStatus.ACTIVE.value,
        'owner_instance_id': request.instance_id,
        'fencing_token': token,
        'lease_domain_id': request.lease_domain_id,
        'source': request.source.value if isinstance(request.source, Source) else str(request.source),
        'owner_type': request.owner_type.value if isinstance(request.owner_type, OwnerType) else str(request.owner_type),
        'enrollment_version': request.enrollment_version,
        'pid': request.pid,
        'process_identity': request.process_identity,
        'process_started_at': _iso(request.process_started_at),
        'host_id': request.host_id,
        'boot_id': request.boot_id,
        'instance_started_at': _iso(request.instance_started_at or now),
        'acquired_at': _iso(now),
        'reserved_until': None,
        'launcher_pid': launcher_pid,
        'heartbeat_at': _iso(now),
        'released_at': None,
        'release_reason': None,
        'updated_at': _iso(now),
    }


def _reserved_values(
    *,
    backend: str,
    token: int,
    request: LeaseRequest,
    now: datetime,
    expires_at: datetime,
    launcher_pid: int | None,
) -> dict:
    return {
        'key': LEASE_KEY,
        'backend': backend,
        'status': LeaseStatus.RESERVED.value,
        'owner_instance_id': request.instance_id,
        'fencing_token': token,
        'lease_domain_id': request.lease_domain_id,
        'source': request.source.value if isinstance(request.source, Source) else str(request.source),
        'owner_type': request.owner_type.value if isinstance(request.owner_type, OwnerType) else str(request.owner_type),
        'enrollment_version': request.enrollment_version,
        'pid': None,
        'process_identity': None,
        'process_started_at': None,
        'host_id': None,
        'boot_id': None,
        'instance_started_at': _iso(request.instance_started_at or now),
        'acquired_at': _iso(now),
        'reserved_until': _iso(expires_at),
        'launcher_pid': launcher_pid,
        'heartbeat_at': None,
        'released_at': None,
        'release_reason': None,
        'updated_at': _iso(now),
    }


def _record_to_mapping(row: SchedulerLeaseRecord) -> dict:
    return {
        'key': row.key,
        'backend': row.backend,
        'status': row.status.value,
        'owner_instance_id': row.owner_instance_id,
        'fencing_token': row.fencing_token,
        'lease_domain_id': row.lease_domain_id,
        'source': row.source.value if row.source else None,
        'owner_type': row.owner_type.value if row.owner_type else None,
        'enrollment_version': row.enrollment_version,
        'pid': row.pid,
        'process_identity': row.process_identity,
        'process_started_at': _iso(row.process_started_at),
        'host_id': row.host_id,
        'boot_id': row.boot_id,
        'instance_started_at': _iso(row.instance_started_at),
        'acquired_at': _iso(row.acquired_at),
        'reserved_until': _iso(row.reserved_until),
        'launcher_pid': row.launcher_pid,
        'heartbeat_at': _iso(row.heartbeat_at),
        'released_at': _iso(row.released_at),
        'release_reason': row.release_reason,
        'updated_at': _iso(row.updated_at),
    }


class FileLock:
    """Exclusive lifetime file lock using OS primitives.

    The descriptor remains open for the lifetime of the holder. The OS releases
    the lock automatically if the process dies. The in-process registry closes
    the same-process duplicate-open gap on platforms where ``flock``/``msvcrt``
    semantics might otherwise allow two handles to look independent.
    """

    _registry: set[str] = set()
    _registry_guard = threading.Lock()

    def __init__(self, path: Path, fd: int, key: str):
        self.path = path
        self.fd = fd
        self.key = key
        self._released = False
        self._release_lock = threading.Lock()

    @staticmethod
    def _key(path: Path | str) -> str:
        return str(Path(path).resolve())

    @staticmethod
    def _lock_fd(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        if sys.platform == 'win32':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock_fd(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
        except OSError:
            pass
        if sys.platform == 'win32':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)

    @classmethod
    def acquire(cls, path: Path | str) -> 'FileLock':
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        key = cls._key(path)
        with cls._registry_guard:
            if key in cls._registry:
                raise LeaseAlreadyHeld(f'lock already held in process: {key}')
            cls._registry.add(key)

        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, 'O_BINARY'):
            flags |= os.O_BINARY
        fd = None
        try:
            fd = os.open(str(path), flags, 0o600)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b'\0')
            cls._lock_fd(fd)
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with cls._registry_guard:
                cls._registry.discard(key)
            # A failed non-blocking lock means the lease is held elsewhere.
            raise LeaseAlreadyHeld(str(exc)) from exc
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with cls._registry_guard:
                cls._registry.discard(key)
            raise
        return cls(path, fd, key)

    @classmethod
    def probe(cls, path: Path | str) -> bool:
        """Return whether the OS lock is held, without leaving it held."""
        path = Path(path)
        key = cls._key(path)
        with cls._registry_guard:
            if key in cls._registry:
                return True
        if not path.exists() or path.stat().st_size == 0:
            return False
        flags = os.O_RDWR
        if hasattr(os, 'O_BINARY'):
            flags |= os.O_BINARY
        try:
            fd = os.open(str(path), flags, 0o600)
        except PermissionError:
            raise LeaseProbeFailed(f'cannot open lock file: {path}')
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                raise LeaseProbeFailed(f'cannot open lock file: {path}') from exc
            # File disappeared between exists() and open(): no lock.
            if exc.errno == errno.ENOENT:
                return False
            raise LeaseProbeFailed(f'cannot open lock file: {path}') from exc
        try:
            try:
                cls._lock_fd(fd)
            except OSError:
                return True
            else:
                try:
                    cls._unlock_fd(fd)
                except OSError:
                    pass
                return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def is_held(self) -> bool:
        if self._released:
            return False
        try:
            os.fstat(self.fd)
        except OSError:
            return False
        with self._registry_guard:
            return self.key in self._registry

    def release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
            try:
                self._unlock_fd(self.fd)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            with self._registry_guard:
                self._registry.discard(self.key)


class SQLiteLeaseBackend:
    """SQLite lease backend for a single local host/kernel.

    Authority is ``memory/scheduler_lease.lock`` (OS file lock); the SQLite row
    carries identity/fencing/observability. The SQLite database must live on a
    local filesystem of the same host/kernel and must not be shared via
    Docker/NFS/SMB.
    """

    backend_name = 'sqlite_filelock'

    def __init__(
        self,
        db_path: Path | str,
        lock_path: Path | str,
        *,
        create_schema: bool = False,
        busy_timeout_ms: int = 5000,
        query_timeout_sec: float | None = None,
        max_blocking_threads: int = DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS,
    ):
        self.db_path = Path(db_path)
        self.lock_path = Path(lock_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        if query_timeout_sec is None:
            query_timeout_sec = max(1.0, self.busy_timeout_ms / 1000.0 + 1.0)
        self.query_timeout_sec = max(0.05, float(query_timeout_sec))
        self.max_blocking_threads = max(1, int(max_blocking_threads))
        self._op_slots = threading.BoundedSemaphore(self.max_blocking_threads)
        if create_schema:
            create_sqlite_schema(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f'PRAGMA busy_timeout = {self.busy_timeout_ms}')
        return conn

    def _run_with_timeout(self, conn, callback):
        if self.query_timeout_sec <= 0:
            return callback()
        if not self._op_slots.acquire(blocking=False):
            raise LeaseWatchdogCapacityExceeded('SQLite watchdog capacity exhausted')
        done = threading.Event()
        result = {}

        def worker():
            try:
                result['value'] = callback()
            except BaseException as exc:  # noqa: BLE001
                result['error'] = exc
            finally:
                done.set()
                self._op_slots.release()

        thread = threading.Thread(target=worker, name='scheduler-safety-sqlite-op', daemon=True)
        try:
            thread.start()
        except Exception:
            self._op_slots.release()
            raise
        if not done.wait(self.query_timeout_sec):
            try:
                conn.interrupt()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            done.wait(1.0)
            raise TimeoutError('SQLite operation timed out on the client side')
        if 'error' in result:
            raise result['error']
        return result.get('value')

    def _fetch_record(self, conn: sqlite3.Connection) -> SchedulerLeaseRecord | None:
        row = conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM core_schedulerlease WHERE key = ?",
            (LEASE_KEY,),
        ).fetchone()
        if row is None:
            return None
        return _record_from_mapping(dict(row))

    def _upsert(self, conn: sqlite3.Connection, values: dict) -> None:
        columns = ', '.join(COLUMNS)
        placeholders = ', '.join('?' for _ in COLUMNS)
        updates = ', '.join(f'{column} = excluded.{column}' for column in COLUMNS if column != 'key')
        sql = (
            f'INSERT INTO core_schedulerlease ({columns}) VALUES ({placeholders}) '
            f'ON CONFLICT(key) DO UPDATE SET {updates}'
        )
        conn.execute(sql, tuple(values[column] for column in COLUMNS))

    def acquire(self, request: LeaseRequest) -> LeaseHandle:
        lock = FileLock.acquire(self.lock_path)
        conn = None
        try:
            conn = self._connect()
            conn.execute('BEGIN IMMEDIATE')
            row = self._fetch_record(conn)
            now = utcnow()
            if (
                row is not None
                and row.status == LeaseStatus.RESERVED
                and (row.reserved_until is None or row.reserved_until > now)
            ):
                raise LeaseReserved('managed-worker reservation is active')
            token = (row.fencing_token if row is not None else 0) + 1
            values = _active_values(
                backend=self.backend_name,
                token=token,
                request=request,
                now=now,
            )
            self._upsert(conn, values)
            conn.execute('COMMIT')
            identity = _identity_from_request(request, token, self.backend_name)
            return LeaseHandle(identity=identity, backend=self, native=lock)
        except Exception:
            if conn is not None:
                try:
                    conn.execute('ROLLBACK')
                except Exception:
                    pass
            lock.release()
            raise
        finally:
            if conn is not None:
                conn.close()

    def reserve(
        self,
        request: LeaseRequest,
        *,
        launcher_pid: int | None,
        ttl_sec: float = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> LeaseReservation:
        lock = FileLock.acquire(self.lock_path)
        conn = None
        try:
            conn = self._connect()
            conn.execute('BEGIN IMMEDIATE')
            row = self._fetch_record(conn)
            now = utcnow()
            if row is not None and row.status == LeaseStatus.ACTIVE:
                raise LeaseAlreadyHeld('active lease row requires reconciliation before reservation')
            if (
                row is not None
                and row.status == LeaseStatus.RESERVED
                and (row.reserved_until is None or row.reserved_until > now)
            ):
                raise LeaseReserved('managed-worker reservation is active')
            token = (row.fencing_token if row is not None else 0) + 1
            expires_at = now + timedelta(seconds=float(ttl_sec))
            values = _reserved_values(
                backend=self.backend_name,
                token=token,
                request=request,
                now=now,
                expires_at=expires_at,
                launcher_pid=launcher_pid,
            )
            self._upsert(conn, values)
            conn.execute('COMMIT')
            return LeaseReservation(
                instance_id=request.instance_id,
                fencing_token=token,
                expires_at=expires_at,
                launcher_pid=launcher_pid,
                source=request.source if isinstance(request.source, Source) else Source(request.source),
                owner_type=request.owner_type if isinstance(request.owner_type, OwnerType) else OwnerType(request.owner_type),
                lease_backend=self.backend_name,
                lease_domain_id=request.lease_domain_id,
            )
        except Exception:
            if conn is not None:
                try:
                    conn.execute('ROLLBACK')
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()
            lock.release()

    def cancel_reservation(self, instance_id: str, fencing_token: int) -> bool:
        """Cancel a RESERVED row belonging to a failed spawn; never touches ACTIVE."""
        lock = FileLock.acquire(self.lock_path)
        conn = None
        try:
            conn = self._connect()
            conn.execute('BEGIN IMMEDIATE')
            row = self._fetch_record(conn)
            now = utcnow()
            if (
                row is None
                or row.status != LeaseStatus.RESERVED
                or row.owner_instance_id != instance_id
                or row.fencing_token != fencing_token
            ):
                conn.execute('ROLLBACK')
                return False
            conn.execute(
                """
                UPDATE core_schedulerlease
                   SET status = 'RELEASED', released_at = ?, release_reason = ?, updated_at = ?
                 WHERE key = ? AND owner_instance_id = ? AND fencing_token = ? AND status = 'RESERVED'
                """,
                (
                    _iso(now), 'launch_cancelled', _iso(now),
                    LEASE_KEY, instance_id, fencing_token,
                ),
            )
            conn.execute('COMMIT')
            return True
        except Exception:
            if conn is not None:
                try:
                    conn.execute('ROLLBACK')
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()
            lock.release()

    def release_orphaned_active(
        self,
        *,
        expected_instance_id: str | None,
        expected_fencing_token: int,
    ) -> bool:
        """Explicitly reconcile an authority-free orphaned ACTIVE row.

        The caller must have observed the row as orphaned (no authority lock
        held). This method only marks the matching row RELEASED; it never
        grants lease ownership and never increments the fencing token.
        """
        lock = FileLock.acquire(self.lock_path)
        conn = None
        try:
            conn = self._connect()
            conn.execute('BEGIN IMMEDIATE')
            row = self._fetch_record(conn)
            now = utcnow()
            if (
                row is None
                or row.status != LeaseStatus.ACTIVE
                or row.owner_instance_id != expected_instance_id
                or row.fencing_token != expected_fencing_token
            ):
                raise LeaseAlreadyHeld('orphaned active row does not match expected owner/token')
            cursor = conn.execute(
                """
                UPDATE core_schedulerlease
                   SET status = 'RELEASED', released_at = ?, release_reason = ?, updated_at = ?
                 WHERE key = ? AND owner_instance_id = ? AND fencing_token = ? AND status = 'ACTIVE'
                """,
                (
                    _iso(now), 'orphaned_active_reclaimed', _iso(now),
                    LEASE_KEY, expected_instance_id, expected_fencing_token,
                ),
            )
            conn.execute('COMMIT')
            return cursor.rowcount == 1
        except Exception:
            if conn is not None:
                try:
                    conn.execute('ROLLBACK')
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()
            lock.release()

    def redeem(self, reservation: LeaseReservation, request: LeaseRequest) -> LeaseHandle:
        if reservation.instance_id != request.instance_id:
            raise LeaseReserved('reservation instance_id does not match child')
        lock = FileLock.acquire(self.lock_path)
        conn = None
        try:
            conn = self._connect()
            conn.execute('BEGIN IMMEDIATE')
            row = self._fetch_record(conn)
            now = utcnow()
            if (
                row is None
                or row.status != LeaseStatus.RESERVED
                or row.owner_instance_id != reservation.instance_id
                or row.fencing_token != reservation.fencing_token
                or row.reserved_until is None
                or row.reserved_until <= now
            ):
                raise LeaseReserved('reservation is missing, expired or does not match')
            values = _active_values(
                backend=self.backend_name,
                token=row.fencing_token,
                request=request,
                now=now,
                launcher_pid=row.launcher_pid,
            )
            self._upsert(conn, values)
            conn.execute('COMMIT')
            identity = _identity_from_request(request, row.fencing_token, self.backend_name)
            return LeaseHandle(identity=identity, backend=self, native=lock, reservation_expires_at=reservation.expires_at)
        except Exception:
            if conn is not None:
                try:
                    conn.execute('ROLLBACK')
                except Exception:
                    pass
            lock.release()
            raise
        finally:
            if conn is not None:
                conn.close()

    def probe(self) -> LeaseProbe:
        try:
            lock_held = FileLock.probe(self.lock_path)
        except Exception:
            return LeaseProbe(
                backend=self.backend_name,
                authority_available=False,
                lock_held=False,
                row=None,
                reason_code=ReasonCode.LEASE_PROBE_FAILED,
            )
        if not self.db_path.exists():
            return LeaseProbe(
                backend=self.backend_name,
                authority_available=False,
                lock_held=lock_held,
                row=None,
                reason_code=ReasonCode.LEASE_PROBE_FAILED,
            )
        try:
            conn = self._connect()
            try:
                row = self._fetch_record(conn)
            finally:
                conn.close()
        except Exception:
            return LeaseProbe(
                backend=self.backend_name,
                authority_available=False,
                lock_held=lock_held,
                row=None,
                reason_code=ReasonCode.LEASE_PROBE_FAILED,
            )
        return LeaseProbe(
            backend=self.backend_name,
            authority_available=True,
            lock_held=lock_held,
            row=row,
        )

    def _lock_held(self, handle: LeaseHandle) -> bool:
        return isinstance(handle.native, FileLock) and handle.native.is_held()

    @staticmethod
    def _release_native(handle: LeaseHandle) -> None:
        native = handle.native
        if isinstance(native, FileLock):
            native.release()
        handle.native = None

    def confirm(self, handle: LeaseHandle) -> bool:
        with handle.operation_lock:
            if handle.lease_lost or handle.released:
                return False
            if not self._lock_held(handle):
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                self._release_native(handle)
                return False
            try:
                conn = self._connect()
                try:
                    row = self._run_with_timeout(conn, lambda: self._fetch_record(conn))
                finally:
                    conn.close()
            except LeaseWatchdogCapacityExceeded:
                raise
            except Exception:
                handle.mark_suspected()
                self._release_native(handle)
                return False
            valid = bool(
                row is not None
                and row.status == LeaseStatus.ACTIVE
                and row.owner_instance_id == handle.identity.instance_id
                and row.fencing_token == handle.identity.fencing_token
            )
            if not valid:
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                self._release_native(handle)
            return valid

    def touch(self, handle: LeaseHandle) -> bool:
        with handle.operation_lock:
            if handle.lease_lost or handle.released:
                return False
            if not self._lock_held(handle):
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                self._release_native(handle)
                return False
            conn = None
            try:
                conn = self._connect()

                def op():
                    conn.execute('BEGIN IMMEDIATE')
                    now = utcnow()
                    cursor = conn.execute(
                        """
                        UPDATE core_schedulerlease
                           SET heartbeat_at = ?, updated_at = ?
                         WHERE key = ? AND owner_instance_id = ? AND fencing_token = ? AND status = 'ACTIVE'
                        """,
                        (_iso(now), _iso(now), LEASE_KEY, handle.identity.instance_id, handle.identity.fencing_token),
                    )
                    updated = cursor.rowcount == 1
                    conn.execute('COMMIT')
                    return updated

                updated = bool(self._run_with_timeout(conn, op))
            except LeaseWatchdogCapacityExceeded:
                raise
            except Exception:
                handle.mark_suspected()
                if conn is not None:
                    try:
                        conn.execute('ROLLBACK')
                    except Exception:
                        pass
                self._release_native(handle)
                return False
            finally:
                if conn is not None:
                    conn.close()
            if not updated:
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                self._release_native(handle)
            return updated

    def release(self, handle: LeaseHandle) -> None:
        with handle.operation_lock:
            native = handle.native
            if native is None:
                handle.mark_released()
                return
            conn = None
            try:
                if self._lock_held(handle) and not handle.lease_lost:
                    conn = self._connect()

                    def op():
                        conn.execute('BEGIN IMMEDIATE')
                        now = utcnow()
                        conn.execute(
                            """
                            UPDATE core_schedulerlease
                               SET status = 'RELEASED', released_at = ?, release_reason = ?, updated_at = ?
                             WHERE key = ? AND owner_instance_id = ? AND fencing_token = ? AND status = 'ACTIVE'
                            """,
                            (_iso(now), 'stopped', _iso(now), LEASE_KEY, handle.identity.instance_id, handle.identity.fencing_token),
                        )
                        conn.execute('COMMIT')

                    try:
                        self._run_with_timeout(conn, op)
                    except Exception:
                        try:
                            conn.execute('ROLLBACK')
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                if conn is not None:
                    conn.close()
                handle.mark_released()
                if isinstance(native, FileLock):
                    native.release()
                handle.native = None


class PostgresAdvisoryLeaseBackend:
    """PostgreSQL session advisory lock + lease row (dedicated connection)."""

    backend_name = 'postgres_advisory'

    def __init__(
        self,
        dsn: str,
        *,
        namespace: int = ADVISORY_NAMESPACE,
        runtime_key: int = RUNTIME_LOCK_KEY,
        launch_key: int = LAUNCH_LOCK_KEY,
        connect_timeout: int = 5,
        create_schema: bool = False,
        statement_timeout_ms: int = 5000,
        query_timeout_sec: float | None = None,
        max_blocking_threads: int = DEFAULT_WATCHDOG_MAX_BLOCKING_THREADS,
    ):
        self.dsn = dsn
        self.namespace = int(namespace)
        self.runtime_key = int(runtime_key)
        self.launch_key = int(launch_key)
        self.connect_timeout = int(connect_timeout)
        self.statement_timeout_ms = int(statement_timeout_ms)
        if query_timeout_sec is None:
            query_timeout_sec = (self.statement_timeout_ms / 1000.0) if self.statement_timeout_ms > 0 else 5.0
        self.query_timeout_sec = max(0.05, float(query_timeout_sec))
        self.max_blocking_threads = max(1, int(max_blocking_threads))
        self._op_slots = threading.BoundedSemaphore(self.max_blocking_threads)
        self._psycopg = None
        if create_schema:
            with self._connect() as conn:
                conn.execute(SCHEMA_SQL_POSTGRES)

    def _load_psycopg(self):
        if self._psycopg is None:
            try:
                import psycopg
                from psycopg.rows import dict_row
                self._psycopg_v2 = False
                self._psycopg = (psycopg, dict_row)
            except ImportError:
                import psycopg2
                import psycopg2.extras
                self._psycopg_v2 = True
                self._psycopg = (psycopg2, psycopg2.extras.RealDictCursor)
        return self._psycopg

    def _connect(self):
        driver, dict_marker = self._load_psycopg()
        if not getattr(self, '_psycopg_v2', False):
            conn = driver.connect(
                self.dsn,
                autocommit=True,
                connect_timeout=self.connect_timeout,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
            try:
                if self.statement_timeout_ms > 0:
                    conn.execute(f'SET statement_timeout = {int(self.statement_timeout_ms)}')
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            return conn

        raw_conn = driver.connect(
            self.dsn,
            connect_timeout=self.connect_timeout,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )
        raw_conn.autocommit = True

        class _Psycopg2ConnWrapper:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=None):
                cur = self._inner.cursor()
                cur.execute(sql, params)
                return cur

            def cursor(self, row_factory=None):
                if row_factory is dict_marker:
                    return self._inner.cursor(cursor_factory=dict_marker)
                return self._inner.cursor()

            def transaction(self):
                inner = self._inner

                class _TxCtx:
                    def __enter__(self_tx):
                        self_tx._prev = inner.autocommit
                        inner.autocommit = False
                        return self_tx

                    def __exit__(self_tx, exc_type, exc, tb):
                        try:
                            if exc_type is not None:
                                inner.rollback()
                            else:
                                inner.commit()
                        finally:
                            inner.autocommit = self_tx._prev
                        return False

                return _TxCtx()

            @property
            def closed(self):
                return bool(self._inner.closed)

            def close(self):
                return self._inner.close()

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        wrapped = _Psycopg2ConnWrapper(raw_conn)
        try:
            if self.statement_timeout_ms > 0:
                wrapped.execute(f'SET statement_timeout = {int(self.statement_timeout_ms)}')
        except Exception:
            try:
                wrapped.close()
            except Exception:
                pass
            raise
        return wrapped

    def _run_with_timeout(self, conn, callback):
        """Run a blocking PostgreSQL operation with a client-side deadline.

        Server-side statement_timeout does not help when a network blackhole
        prevents the query from reaching PostgreSQL. On timeout we close the
        connection, which unblocks the worker thread and releases any session
        advisory lock held by that connection.
        """
        if self.query_timeout_sec <= 0:
            return callback()
        if not self._op_slots.acquire(blocking=False):
            raise LeaseWatchdogCapacityExceeded('PostgreSQL watchdog capacity exhausted')
        done = threading.Event()
        result = {}

        def worker():
            try:
                result['value'] = callback()
            except BaseException as exc:  # noqa: BLE001 - propagate to caller
                result['error'] = exc
            finally:
                done.set()
                self._op_slots.release()

        thread = threading.Thread(target=worker, name='scheduler-safety-pg-op', daemon=True)
        try:
            thread.start()
        except Exception:
            self._op_slots.release()
            raise
        if not done.wait(self.query_timeout_sec):
            try:
                conn.close()
            except Exception:
                pass
            done.wait(1.0)
            raise TimeoutError('PostgreSQL operation timed out on the client side')
        if 'error' in result:
            raise result['error']
        return result.get('value')

    def _fetch_record(self, conn, *, for_update: bool = False) -> SchedulerLeaseRecord | None:
        _, dict_row = self._load_psycopg()
        sql = f"SELECT {', '.join(COLUMNS)} FROM core_schedulerlease WHERE key = %s"
        if for_update:
            sql += ' FOR UPDATE'
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(sql, (LEASE_KEY,))
            row = cursor.fetchone()
        return _record_from_mapping(dict(row)) if row is not None else None

    def _upsert(self, conn, values: dict) -> None:
        columns = ', '.join(COLUMNS)
        placeholders = ', '.join('%s' for _ in COLUMNS)
        updates = ', '.join(f'{column} = EXCLUDED.{column}' for column in COLUMNS if column != 'key')
        sql = (
            f'INSERT INTO core_schedulerlease ({columns}) VALUES ({placeholders}) '
            f'ON CONFLICT (key) DO UPDATE SET {updates}'
        )
        conn.execute(sql, tuple(values[column] for column in COLUMNS))

    def _runtime_lock_held_by(self, conn, *, own_session: bool) -> bool:
        database_filter = "database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        own_filter = 'AND pid = pg_backend_pid()' if own_session else ''
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT 1
                  FROM pg_locks
                 WHERE locktype = 'advisory'
                   AND {database_filter}
                   AND classid = %s::oid
                   AND objid = %s::oid
                   AND objsubid = 2
                   AND granted
                   {own_filter}
                 LIMIT 1
                """,
                (self.namespace, self.runtime_key),
            )
            return cursor.fetchone() is not None

    def acquire(self, request: LeaseRequest) -> LeaseHandle:
        conn = self._connect()
        try:
            def op():
                with conn.cursor() as cursor:
                    cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', (self.namespace, self.runtime_key))
                    if not cursor.fetchone()[0]:
                        raise LeaseAlreadyHeld('PostgreSQL advisory lock is held')
                with conn.transaction():
                    with conn.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', (self.namespace, self.launch_key))
                    row = self._fetch_record(conn, for_update=True)
                    now = utcnow()
                    if (
                        row is not None
                        and row.status == LeaseStatus.RESERVED
                        and (row.reserved_until is None or row.reserved_until > now)
                    ):
                        raise LeaseReserved('managed-worker reservation is active')
                    token = (row.fencing_token if row is not None else 0) + 1
                    values = _active_values(
                        backend=self.backend_name,
                        token=token,
                        request=request,
                        now=now,
                    )
                    self._upsert(conn, values)
                return token

            token = self._run_with_timeout(conn, op)
            identity = _identity_from_request(request, token, self.backend_name)
            return LeaseHandle(identity=identity, backend=self, native=conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    def reserve(
        self,
        request: LeaseRequest,
        *,
        launcher_pid: int | None,
        ttl_sec: float = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> LeaseReservation:
        conn = self._connect()
        try:
            def op():
                with conn.transaction():
                    with conn.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', (self.namespace, self.launch_key))
                    if self._runtime_lock_held_by(conn, own_session=False):
                        raise LeaseAlreadyHeld('PostgreSQL advisory lock is held')
                    row = self._fetch_record(conn, for_update=True)
                    now = utcnow()
                    if row is not None and row.status == LeaseStatus.ACTIVE:
                        raise LeaseAlreadyHeld('active lease row requires reconciliation before reservation')
                    if (
                        row is not None
                        and row.status == LeaseStatus.RESERVED
                        and (row.reserved_until is None or row.reserved_until > now)
                    ):
                        raise LeaseReserved('managed-worker reservation is active')
                    token = (row.fencing_token if row is not None else 0) + 1
                    expires_at = now + timedelta(seconds=float(ttl_sec))
                    values = _reserved_values(
                        backend=self.backend_name,
                        token=token,
                        request=request,
                        now=now,
                        expires_at=expires_at,
                        launcher_pid=launcher_pid,
                    )
                    self._upsert(conn, values)
                return token, expires_at

            token, expires_at = self._run_with_timeout(conn, op)
            return LeaseReservation(
                instance_id=request.instance_id,
                fencing_token=token,
                expires_at=expires_at,
                launcher_pid=launcher_pid,
                source=request.source if isinstance(request.source, Source) else Source(request.source),
                owner_type=request.owner_type if isinstance(request.owner_type, OwnerType) else OwnerType(request.owner_type),
                lease_backend=self.backend_name,
                lease_domain_id=request.lease_domain_id,
            )
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def release_orphaned_active(
        self,
        *,
        expected_instance_id: str | None,
        expected_fencing_token: int,
    ) -> bool:
        conn = self._connect()
        try:
            def op():
                with conn.transaction():
                    with conn.cursor() as cursor:
                        cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', (self.namespace, self.launch_key))
                    if self._runtime_lock_held_by(conn, own_session=False):
                        raise LeaseAlreadyHeld('PostgreSQL advisory lock is held')
                    row = self._fetch_record(conn, for_update=True)
                    if (
                        row is None
                        or row.status != LeaseStatus.ACTIVE
                        or row.owner_instance_id != expected_instance_id
                        or row.fencing_token != expected_fencing_token
                    ):
                        raise LeaseAlreadyHeld('orphaned active row does not match expected owner/token')
                    now = utcnow()
                    cursor = conn.execute(
                        """
                        UPDATE core_schedulerlease
                           SET status = 'RELEASED', released_at = %s, release_reason = %s, updated_at = %s
                         WHERE key = %s AND owner_instance_id = %s AND fencing_token = %s AND status = 'ACTIVE'
                        """,
                        (
                            _iso(now), 'orphaned_active_reclaimed', _iso(now),
                            LEASE_KEY, expected_instance_id, expected_fencing_token,
                        ),
                    )
                    return cursor.rowcount == 1

            return bool(self._run_with_timeout(conn, op))
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def redeem(self, reservation: LeaseReservation, request: LeaseRequest) -> LeaseHandle:
        if reservation.instance_id != request.instance_id:
            raise LeaseReserved('reservation instance_id does not match child')
        conn = self._connect()
        try:
            def op():
                with conn.cursor() as cursor:
                    cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', (self.namespace, self.runtime_key))
                    if not cursor.fetchone()[0]:
                        raise LeaseAlreadyHeld('PostgreSQL advisory lock is held')
                with conn.transaction():
                    row = self._fetch_record(conn, for_update=True)
                    now = utcnow()
                    if (
                        row is None
                        or row.status != LeaseStatus.RESERVED
                        or row.owner_instance_id != reservation.instance_id
                        or row.fencing_token != reservation.fencing_token
                        or row.reserved_until is None
                        or row.reserved_until <= now
                    ):
                        raise LeaseReserved('reservation is missing, expired or does not match')
                    values = _active_values(
                        backend=self.backend_name,
                        token=row.fencing_token,
                        request=request,
                        now=now,
                        launcher_pid=row.launcher_pid,
                    )
                    self._upsert(conn, values)
                    return row.fencing_token

            token = self._run_with_timeout(conn, op)
            identity = _identity_from_request(request, token, self.backend_name)
            return LeaseHandle(identity=identity, backend=self, native=conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    def probe(self) -> LeaseProbe:
        try:
            conn = self._connect()
        except Exception:
            return LeaseProbe(self.backend_name, False, False, None, ReasonCode.LEASE_PROBE_FAILED)
        try:
            def op():
                lock_held = self._runtime_lock_held_by(conn, own_session=False)
                row = self._fetch_record(conn)
                return lock_held, row

            lock_held, row = self._run_with_timeout(conn, op)
            return LeaseProbe(
                backend=self.backend_name,
                authority_available=True,
                lock_held=lock_held,
                row=row,
            )
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return LeaseProbe(self.backend_name, False, False, None, ReasonCode.LEASE_PROBE_FAILED)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def confirm(self, handle: LeaseHandle) -> bool:
        with handle.operation_lock:
            if handle.released or handle.lease_lost:
                return False
            conn = handle.native
            if conn is None or getattr(conn, 'closed', True):
                return False
            try:
                def op():
                    if not self._runtime_lock_held_by(conn, own_session=True):
                        return False
                    row = self._fetch_record(conn)
                    return bool(
                        row is not None
                        and row.status == LeaseStatus.ACTIVE
                        and row.owner_instance_id == handle.identity.instance_id
                        and row.fencing_token == handle.identity.fencing_token
                    )

                valid = bool(self._run_with_timeout(conn, op))
            except LeaseWatchdogCapacityExceeded:
                raise
            except Exception:
                handle.mark_suspected()
                try:
                    conn.close()
                except Exception:
                    pass
                return False
            if not valid:
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                try:
                    conn.close()
                except Exception:
                    pass
            return valid

    def touch(self, handle: LeaseHandle) -> bool:
        with handle.operation_lock:
            if not self.confirm(handle):
                return False
            conn = handle.native
            try:
                def op():
                    now = utcnow()
                    with conn.transaction():
                        cursor = conn.execute(
                            """
                            UPDATE core_schedulerlease
                               SET heartbeat_at = %s, updated_at = %s
                             WHERE key = %s AND owner_instance_id = %s AND fencing_token = %s AND status = 'ACTIVE'
                            """,
                            (_iso(now), _iso(now), LEASE_KEY, handle.identity.instance_id, handle.identity.fencing_token),
                        )
                        return cursor.rowcount == 1

                updated = bool(self._run_with_timeout(conn, op))
            except LeaseWatchdogCapacityExceeded:
                raise
            except Exception:
                handle.mark_suspected()
                try:
                    conn.close()
                except Exception:
                    pass
                return False
            if not updated:
                handle.mark_lost(ReasonCode.FENCING_MISMATCH)
                try:
                    conn.close()
                except Exception:
                    pass
            return updated

    def release(self, handle: LeaseHandle) -> None:
        with handle.operation_lock:
            conn = handle.native
            if conn is None:
                handle.mark_released()
                return
            try:
                if not handle.lease_lost and not getattr(conn, 'closed', True):
                    def op():
                        try:
                            with conn.transaction():
                                now = utcnow()
                                conn.execute(
                                    """
                                    UPDATE core_schedulerlease
                                       SET status = 'RELEASED', released_at = %s, release_reason = %s, updated_at = %s
                                     WHERE key = %s AND owner_instance_id = %s AND fencing_token = %s AND status = 'ACTIVE'
                                    """,
                                    (_iso(now), 'stopped', _iso(now), LEASE_KEY, handle.identity.instance_id, handle.identity.fencing_token),
                                )
                        except Exception:
                            pass
                        try:
                            with conn.cursor() as cursor:
                                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', (self.namespace, self.runtime_key))
                        except Exception:
                            pass
                        return True

                    try:
                        self._run_with_timeout(conn, op)
                    except Exception:
                        pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
                handle.mark_released()
                handle.native = None


__all__ = [
    'ADVISORY_NAMESPACE',
    'LAUNCH_LOCK_KEY',
    'RUNTIME_LOCK_KEY',
    'FileLock',
    'FencingMismatch',
    'LeaseAlreadyHeld',
    'LeaseError',
    'LeaseProbeFailed',
    'LeaseReservation',
    'LeaseReserved',
    'LeaseWatchdogCapacityExceeded',
    'PostgresAdvisoryLeaseBackend',
    'SQLiteLeaseBackend',
    'create_sqlite_schema',
    'utcnow',
]
