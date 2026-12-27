"""Test-only child for S4.1 same-host deployment/lease concurrency test."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

from scheduler_safety.config import LeaseMode, SchedulerSafetyConfig
from scheduler_safety.deployment import SQLiteDeploymentGuard
from scheduler_safety.lease import LeaseError, SQLiteLeaseBackend
from scheduler_safety.types import LeaseRequest, OwnerType, Source


def _emit(payload):
    print(json.dumps(payload, default=str), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('try',))
    parser.add_argument('--db', required=True)
    parser.add_argument('--lock', required=True)
    parser.add_argument('--host', required=True)
    parser.add_argument('--wait-until', type=float, default=0.0)
    parser.add_argument('--hold-sec', type=float, default=0.0)
    args = parser.parse_args()

    config = SchedulerSafetyConfig(lease_mode=LeaseMode.SQLITE_SINGLE_HOST)
    check = SQLiteDeploymentGuard.check(
        config,
        db_engine='sqlite',
        db_path=args.db,
        lock_path=args.lock,
        host_id=args.host,
        current_host_id_value=args.host,
        source='worker',
    )
    if not check.allowed:
        _emit({'ok': False, 'error': f'deployment_rejected:{check.reason.value}'})
        return 1

    if args.wait_until:
        while time.time() < args.wait_until:
            time.sleep(0.005)

    request = LeaseRequest(
        instance_id=str(uuid.uuid4()),
        source=Source.WORKER,
        owner_type=OwnerType.MANAGED_WORKER,
        pid=os.getpid(),
        lease_domain_id=check.domain_id,
    )
    backend = SQLiteLeaseBackend(args.db, args.lock, create_schema=False)
    try:
        handle = backend.acquire(request)
    except LeaseError as exc:
        _emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'domain_id': check.domain_id})
        return 2
    except Exception as exc:
        _emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}', 'domain_id': check.domain_id})
        return 3
    try:
        if args.hold_sec:
            time.sleep(args.hold_sec)
    finally:
        backend.release(handle)
    _emit({'ok': True, 'domain_id': check.domain_id, 'fencing_token': handle.identity.fencing_token})
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
