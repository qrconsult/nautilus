from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from scheduler_safety.backup import BackupError, make_backup, verify_backup


def _create_wal_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.execute('CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY, value TEXT)')
    conn.execute("INSERT INTO demo(value) VALUES ('before_wal')")
    conn.commit()
    return conn


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_dry_run_creates_nothing_and_does_not_open_source():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / 'source.sqlite3'
        conn = _create_wal_db(source)
        conn.close()
        wal_before = (root / 'source.sqlite3-wal')
        wal_state_before = (
            wal_before.exists(),
            wal_before.stat().st_size if wal_before.exists() else None,
            wal_before.stat().st_mtime_ns if wal_before.exists() else None,
        )
        backup_root = root / 'backups'
        source_sha_before = _sha256(source)

        plan = make_backup(
            source, backup_root, execute=False, label='dry-run-test',
            timestamp=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
        )

        assert plan['status'] == 'planned'
        assert plan['dry_run'] is True
        assert plan['wal_checkpoint_performed'] is False
        assert plan['source_open_mode'] == 'read-only (uri mode=ro)'
        assert not backup_root.exists()
        assert not Path(plan['backup_dir']).exists()
        assert _sha256(source) == source_sha_before
        wal_after = (root / 'source.sqlite3-wal')
        wal_state_after = (
            wal_after.exists(),
            wal_after.stat().st_size if wal_after.exists() else None,
            wal_after.stat().st_mtime_ns if wal_after.exists() else None,
        )
        assert wal_state_after == wal_state_before


def test_execute_creates_verified_backup_with_uncheckpointed_wal_and_manifest():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / 'source.sqlite3'
        conn = _create_wal_db(source)
        conn.execute("INSERT INTO demo(value) VALUES ('uncheckpointed_wal_row')")
        conn.commit()
        wal = root / 'source.sqlite3-wal'
        assert wal.exists() and wal.stat().st_size > 0
        wal_size_before = wal.stat().st_size

        backup_root = root / 'backups'
        result = make_backup(
            source, backup_root, execute=True, label='approved-test',
            timestamp=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
        )
        try:
            assert result['status'] == 'verified'
            assert result['dry_run'] is False
            backup_file = Path(result['backup_file'])
            manifest_file = Path(result['manifest_file'])
            assert backup_file.exists()
            assert manifest_file.exists()
            assert wal.exists() and wal.stat().st_size >= wal_size_before

            manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
            assert manifest['status'] == 'verified'
            assert manifest['source'] == str(source.resolve())
            assert manifest['verification']['integrity_check'] == 'ok'
            assert manifest['backup_sha256'] == _sha256(backup_file)

            verified = verify_backup(backup_file)
            assert verified['integrity_check'] == 'ok'
            assert verified['sha256'] == _sha256(backup_file)

            check = sqlite3.connect(f'file:{backup_file.as_posix()}?mode=ro', uri=True)
            try:
                rows = [r[0] for r in check.execute('SELECT value FROM demo ORDER BY id')]
            finally:
                check.close()
            assert rows == ['before_wal', 'uncheckpointed_wal_row']
        finally:
            conn.close()


def test_execute_uses_unique_directories_for_same_timestamp():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / 'source.sqlite3'
        conn = _create_wal_db(source)
        conn.close()
        stamp = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        first = make_backup(source, root / 'backups', execute=True, timestamp=stamp)
        second = make_backup(source, root / 'backups', execute=True, timestamp=stamp)
        assert first['backup_dir'] != second['backup_dir']
        assert Path(first['backup_file']).exists()
        assert Path(second['backup_file']).exists()


def test_verify_backup_rejects_corrupted_file():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / 'source.sqlite3'
        conn = _create_wal_db(source)
        conn.close()
        result = make_backup(source, root / 'backups', execute=True, timestamp=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc))
        backup_file = Path(result['backup_file'])
        data = bytearray(backup_file.read_bytes())
        data[0:16] = b'not-a-sqlite-db!'
        backup_file.write_bytes(data)
        try:
            verify_backup(backup_file)
        except Exception as exc:
            assert isinstance(exc, (BackupError, sqlite3.DatabaseError))
        else:
            raise AssertionError('verify_backup must reject corrupted SQLite file')
