"""Lease table schema for the isolated backend.

SQLite tests use a temporary database. The S4.1 Django migration
``apps/core/migrations/0002_schedulerlease.py`` mirrors this additive table;
it is not applied to the working database during S4.1.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

LEASE_KEY = 'market_data_scheduler'

COLUMNS = (
    'key',
    'backend',
    'status',
    'owner_instance_id',
    'fencing_token',
    'lease_domain_id',
    'source',
    'owner_type',
    'enrollment_version',
    'pid',
    'process_identity',
    'process_started_at',
    'host_id',
    'boot_id',
    'instance_started_at',
    'acquired_at',
    'reserved_until',
    'launcher_pid',
    'heartbeat_at',
    'released_at',
    'release_reason',
    'updated_at',
)

SCHEMA_SQL_SQLITE = """
CREATE TABLE IF NOT EXISTS core_schedulerlease (
    key TEXT PRIMARY KEY CHECK (key = 'market_data_scheduler'),
    backend TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RELEASED'
        CHECK (status IN ('RESERVED', 'ACTIVE', 'RELEASED')),
    owner_instance_id TEXT,
    fencing_token INTEGER NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    lease_domain_id TEXT,
    source TEXT,
    owner_type TEXT,
    enrollment_version TEXT,
    pid INTEGER,
    process_identity TEXT,
    process_started_at TEXT,
    host_id TEXT,
    boot_id TEXT,
    instance_started_at TEXT,
    acquired_at TEXT,
    reserved_until TEXT,
    launcher_pid INTEGER,
    heartbeat_at TEXT,
    released_at TEXT,
    release_reason TEXT,
    updated_at TEXT NOT NULL
);
"""

SCHEMA_SQL_POSTGRES = """
CREATE TABLE IF NOT EXISTS core_schedulerlease (
    key VARCHAR(64) PRIMARY KEY CHECK (key = 'market_data_scheduler'),
    backend VARCHAR(32) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'RELEASED'
        CHECK (status IN ('RESERVED', 'ACTIVE', 'RELEASED')),
    owner_instance_id VARCHAR(36),
    fencing_token BIGINT NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
    lease_domain_id VARCHAR(255),
    source VARCHAR(16),
    owner_type VARCHAR(24),
    enrollment_version VARCHAR(32),
    pid BIGINT,
    process_identity VARCHAR(200),
    process_started_at TEXT,
    host_id VARCHAR(160),
    boot_id VARCHAR(160),
    instance_started_at TEXT,
    acquired_at TEXT,
    reserved_until TEXT,
    launcher_pid BIGINT,
    heartbeat_at TEXT,
    released_at TEXT,
    release_reason VARCHAR(64),
    updated_at TEXT NOT NULL
);
"""


def create_sqlite_schema(db_path: Path | str) -> None:
    """Create the isolated test/lease table in the given SQLite database."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA_SQL_SQLITE)
        conn.commit()
    finally:
        conn.close()
