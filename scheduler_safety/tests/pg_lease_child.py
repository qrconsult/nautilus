"""Test-only PostgreSQL child process for S3.1 integration tests."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

from scheduler_safety.lease import LeaseError, PostgresAdvisoryLeaseBackend
from scheduler_safety.process import get_default_inspector
from scheduler_safety.types import LeaseRequest, OwnerType, Source

DSN_ENV = 'SCHEDULER_SAFETY_TEST_POSTGRES_DSN'


def _request():
    try:
        identity = get_default_inspector().identity_for_pid(0)
        pid = identity.pid
        process_identity = identity.process_identity
        host_id = identity.host_id
        boot_id = identity.boot_id
        started_at = identity.process_started_at
    except Exception:
        pid = os.getpid()
        process_identity = None
        host_id = None
        boot_id = None
        started_at = None
    return LeaseRequest(
        instance_id=str(uuid.uuid4()),
        source=Source.WORKER,
        owner_type=OwnerType.MANAGED_WORKER,
        pid=pid,
        process_identity=process_identity,
        process_started_at=started_at,
        host_id=host_id,
        boot_id=boot_id,
        instance_started_at=started_at,
    )


def _emit(payload):
    print(json.dumps(payload, default=str), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('hold', 'try'))
    parser.add_argument('--wait-until', type=float, default=0.0)
    parser.add_argument('--hold-sec', type=float, default=0.0)
    args = parser.parse_args()
    dsn = os.environ.get(DSN_ENV, '').strip()
    if not dsn:
        _emit({'ok': False, 'error': f'{DSN_ENV} is not set'})
        return 1

    backend = PostgresAdvisoryLeaseBackend(dsn, create_schema=True, connect_timeout=5)
    request = _request()
    if args.mode == 'hold':
        try:
            handle = backend.acquire(request)
        except Exception as exc:
            _emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
            return 1
        _emit({
            'ok': True,
            'instance_id': handle.identity.instance_id,
            'fencing_token': handle.identity.fencing_token,
            'pid': handle.identity.pid,
            'process_identity': handle.identity.process_identity,
            'host_id': handle.identity.host_id,
        })
        try:
            sys.stdin.readline()
        finally:
            backend.release(handle)
        return 0

    if args.wait_until:
        while time.time() < args.wait_until:
            time.sleep(0.005)
    try:
        handle = backend.acquire(request)
    except LeaseError as exc:
        _emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
        return 2
    except Exception as exc:
        _emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
        return 3
    try:
        if args.hold_sec:
            time.sleep(args.hold_sec)
    finally:
        backend.release(handle)
    _emit({
        'ok': True,
        'instance_id': handle.identity.instance_id,
        'fencing_token': handle.identity.fencing_token,
    })
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
