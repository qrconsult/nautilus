"""Safe SQLite backup preparation for Scheduler Safety S4.5.

Uses the SQLite Online Backup API from a read-only source connection. It never
runs WAL checkpoints, never copies/modifies ``-wal``/``-shm`` files, and never
writes to the source database. Dry-run is the default; ``execute=True`` is only
for an explicitly approved operator action.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import uuid
from urllib.parse import quote

BACKUP_MARGIN_BYTES = 512 * 1024 * 1024  # 512 MiB safety margin


class BackupError(RuntimeError):
    pass


def _readonly_uri(path: Path) -> str:
    resolved = path.resolve()
    return f'file:{quote(resolved.as_posix())}?mode=ro'


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _existing_parent(path: Path) -> Path:
    current = path
    while not current.exists():
        if current.parent == current:
            return current
        current = current.parent
    return current


def _verify_sqlite_file(path: Path) -> dict:
    if not path.exists() or not path.is_file():
        raise BackupError(f'SQLite file not found: {path}')
    conn = sqlite3.connect(_readonly_uri(path), uri=True)
    try:
        integrity = [row[0] for row in conn.execute('PRAGMA integrity_check').fetchall()]
        if integrity != ['ok']:
            raise BackupError(f'SQLite integrity_check failed for {path}: {integrity[:10]}')
        page_count = conn.execute('PRAGMA page_count').fetchone()[0]
        page_size = conn.execute('PRAGMA page_size').fetchone()[0]
        journal_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        user_version = conn.execute('PRAGMA user_version').fetchone()[0]
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        core_migrations = []
        if 'django_migrations' in tables:
            core_migrations = [
                row[0] for row in conn.execute(
                    "SELECT name FROM django_migrations WHERE app='core' ORDER BY id"
                ).fetchall()
            ]
    finally:
        conn.close()
    return {
        'path': str(path),
        'size': path.stat().st_size,
        'sha256': _sha256(path),
        'integrity_check': 'ok',
        'page_count': int(page_count),
        'page_size': int(page_size),
        'journal_mode': str(journal_mode),
        'user_version': int(user_version),
        'has_core_schedulerlease': 'core_schedulerlease' in tables,
        'core_migrations': core_migrations,
    }


def verify_backup(backup_file: Path | str) -> dict:
    """Verify an existing SQLite backup file read-only (integrity + sha256 + metadata)."""
    return _verify_sqlite_file(Path(backup_file))


def make_backup(
    source: Path | str,
    backup_root: Path | str,
    *,
    execute: bool = False,
    label: str = '',
    timestamp: datetime | None = None,
) -> dict:
    """Create (or dry-run) a unique consistent SQLite backup.

    The source is opened read-only with ``mode=ro`` and copied with
    ``sqlite3.Connection.backup`` (SQLite Online Backup API). WAL is not
    checkpointed and sidecar files are not touched.
    """
    source_path = Path(source)
    backup_root_path = Path(backup_root)
    if not source_path.exists() or not source_path.is_file():
        raise BackupError(f'Source database not found: {source_path}')
    source_stat = source_path.stat()
    now = timestamp or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    stamp = now.strftime('%Y%m%dT%H%M%SZ')
    suffix = uuid.uuid4().hex[:8]
    folder_name = f'scheduler_safety_backup_{stamp}_{suffix}'
    backup_dir = backup_root_path / folder_name
    backup_file = backup_dir / 'db.sqlite3'
    manifest_file = backup_dir / 'manifest.json'

    disk_target = _existing_parent(backup_root_path)
    free_bytes = shutil.disk_usage(disk_target).free
    required_bytes = source_stat.st_size + BACKUP_MARGIN_BYTES
    if free_bytes < required_bytes:
        raise BackupError(
            f'Insufficient free space on {disk_target}: free={free_bytes}, required>={required_bytes}'
        )

    plan = {
        'status': 'planned',
        'source': str(source_path.resolve()),
        'source_size': source_stat.st_size,
        'backup_root': str(backup_root_path.resolve()),
        'backup_dir': str(backup_dir.resolve()),
        'backup_file': str(backup_file.resolve()),
        'manifest_file': str(manifest_file.resolve()),
        'free_bytes': int(free_bytes),
        'required_bytes': int(required_bytes),
        'dry_run': not execute,
        'label': label,
        'method': 'sqlite3.Connection.backup',
        'source_open_mode': 'read-only (uri mode=ro)',
        'wal_checkpoint_performed': False,
    }
    if not execute:
        return plan

    backup_root_path.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(exist_ok=False)
    src = sqlite3.connect(_readonly_uri(source_path), uri=True)
    dst = None
    try:
        dst = sqlite3.connect(str(backup_file))
        src.backup(dst)
        dst.commit()
    except Exception as exc:
        raise BackupError(f'SQLite online backup failed: {exc}') from exc
    finally:
        if dst is not None:
            dst.close()
        src.close()

    verified = _verify_sqlite_file(backup_file)
    manifest = {
        'status': 'verified',
        'created_at': now.isoformat(),
        'label': label,
        'source': str(source_path.resolve()),
        'source_size_at_start': source_stat.st_size,
        'source_mtime_ns_at_start': source_stat.st_mtime_ns,
        'backup_file': str(backup_file.resolve()),
        'backup_sha256': verified['sha256'],
        'backup_size': verified['size'],
        'verification': verified,
        'method': 'sqlite3.Connection.backup (read-only source, no DDL/DML checkpoint)',
        'restore_note': (
            'Stop all DB writers first, move/keep diagnostics, restore this file as '
            'db.sqlite3, remove stale -wal/-shm only per approved rollback runbook, '
            'then run PRAGMA integrity_check read-only.'
        ),
    }
    manifest_file.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8',
    )
    return {**plan, 'status': 'verified', 'manifest': manifest}
