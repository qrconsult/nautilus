# S4.6 Migration `core.0002_schedulerlease` — Report

**Date:** 2026-12-25 (UTC)  
**Status:** **PASS — MIGRATION `core.0002_schedulerlease` APPLIED AND VERIFIED**  
**Scope:** apply only `core.0002_schedulerlease` after approved fresh backup; no production scheduler start, no enrollment, no `.env` change.

---

## 1. Preflight (read-only; `2026-12-25T21:32:14.839678Z`)

- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows `0`.
- `memory/scheduler_worker.json`: absent; `memory/scheduler_lease.lock`: absent.
- `memory/scheduler_worker.lock`: exists, size 1, SHA256 `5feceb66...7fb57e9`, unchanged.
- `.env`: SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`, unchanged.
- Source DB read-only:
  - `integrity_check=ok`, `foreign_key_check_count=0`, `journal_mode=wal`
  - `schema_version=115`, table count `68`
  - `core_schedulerlease` absent; core migrations `['0001_initial']`
  - heartbeat rows: only `id=1 price_stream:1`
- Fresh backup verified: `...\scheduler_safety_backup_20261225T212656Z_595fe05e\db.sqlite3`, size `1,571,041,280`, SHA256 `e77100eb...0bec1` matches manifest, manifest `status=verified`, label `s4_6_pre_cleanup_migration`.
- Migration file `apps/core/migrations/0002_schedulerlease.py`: depends only on `core.0001_initial`; operation only `CreateModel SchedulerLease`; reversible via `DeleteModel`.
- `manage.py migrate core 0002_schedulerlease --plan` → only `Create model SchedulerLease`.

**Preflight decision: PASS.**

---

## 2. Migration executed

- Command:
  ```powershell
  .\.venv\Scripts\python.exe manage.py migrate core 0002_schedulerlease --verbosity 2
  ```
- UTC start: `2026-12-25T21:33:31.381191Z`; UTC end: `2026-12-25T21:33:39.509394Z`.
- Output: `Applying core.0002_schedulerlease... OK (2.289s)`; exit code `0`.
- Standard Django post-migrate handlers added content type `core | schedulerlease` and 4 permissions; no other migration applied.

---

## 3. Post-check (read-only; `2026-12-25T21:33:49.603946Z`)

- DB:
  - `integrity_check=ok`
  - `foreign_key_check_count=0`
  - `journal_mode=wal`
  - `schema_version=116` (was 115, expected DDL change)
  - table count `69` (was 68)
  - core migrations `['0001_initial', '0002_schedulerlease']`; `showmigrations core` shows `[X] 0002_schedulerlease`
- Table `core_schedulerlease`:
  - exists; `lease_row_count=0`
  - 22 columns matching `SchedulerLease` model
  - PK `key` (`varchar(64) NOT NULL PRIMARY KEY`)
  - 3 CHECK constraints present:
    - `core_schedulerlease_singleton_key` (`key = 'market_data_scheduler'`)
    - `core_schedulerlease_fencing_nonnegative` (`fencing_token >= 0`)
    - `core_schedulerlease_status_valid` (`status IN ('RESERVED', 'ACTIVE', 'RELEASED')`)
  - indexes: only SQLite PK autoindex `sqlite_autoindex_core_schedulerlease_1` (expected; no extra indexes defined in migration)
- `manage.py makemigrations --check --dry-run core` → `No changes detected in app 'core'` (exit 0).
- Heartbeat rows unchanged: only `id=1 price_stream:1`; legacy `id=3` remains absent.
- `memory/scheduler_worker.json` absent; `memory/scheduler_lease.lock` absent; `memory/scheduler_worker.lock` SHA256 unchanged; `.env` SHA256 unchanged.
- Fresh backup unchanged: exists, size matches manifest, manifest `verified`, SHA256 `e77100eb...0bec1`.
- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows `0`.

---

## 4. Rollback readiness (not executed)

- Before any scheduler use (table empty, no lease/lock), rollback if separately approved:
  - `.\.venv\Scripts\python.exe manage.py migrate core 0001_initial` — reverses only this migration (drops `core_schedulerlease`), then verify migrations/integrity/table state; or
  - restore verified fresh backup `...\scheduler_safety_backup_20261225T212656Z_595fe05e\db.sqlite3` with all DB writers stopped by separate approval; preserve diagnostics and never restore over running processes.
- Do not manually delete an ACTIVE lease/lock owned by a process.
- Rollback was **not** executed.

---

## 5. Not performed / next approval

Not performed: `.env` lease staging, enrollment, guarded Start, `run_scheduler --once`, persistent scheduler activation, code changes, cleanup/restore of backups.

**Next stage requires separate approval:** S4.6 post-migration verification (read-only/isolated fail-closed checks; no scheduler start/enrollment) and/or separately staged `.env` lease mode with enrollment disabled.
