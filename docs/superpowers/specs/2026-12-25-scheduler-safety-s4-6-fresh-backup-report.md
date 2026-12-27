# S4.6 Fresh Production Backup — Report

**Date:** 2026-12-25 (UTC)  
**Status:** **PASS — FRESH BACKUP CREATED AND VERIFIED**  
**Scope:** fresh production SQLite backup with unique label `s4_6_pre_cleanup_migration`; no production DB changes, no migration, no enrollment, no scheduler start.

---

## 1. Preflight (read-only; `2026-12-25T21:26:00.987050Z`)

- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows = `0`.
- `memory/scheduler_worker.json`: absent.
- `memory/scheduler_lease.lock`: absent.
- Source DB read-only: `integrity_check=ok`, `foreign_key_check_count=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`.
- Heartbeat rows: only `id=1 name=price_stream:1 last_seen=2026-10-20 23:28:33.683066` (legacy `id=3` absent after Operation B).
- Previous backup `...\scheduler_safety_backup_20261225T125648Z_eea56cd8`: exists, size `1,570,471,936`, mtime `2026-12-25T15:57:08.733699+03:00`, manifest `verified`, SHA256 `2aef36a4...db949`.
- Existing backup dirs before run: only old backup folder.

**Preflight decision: PASS.**

---

## 2. Backup executed

- Command:
  ```powershell
  .\.venv\Scripts\python.exe scripts\scheduler_safety_backup.py `
    --source D:\qrconsult_backup\nautilus\db.sqlite3 `
    --backup-root D:\qrconsult_backup\nautilus_scheduler_backups `
    --label s4_6_pre_cleanup_migration --execute
  ```
- Method: `sqlite3.Connection.backup`; source opened read-only URI `mode=ro`; no WAL checkpoint performed.
- Created backup dir:
  `D:\qrconsult_backup\nautilus_scheduler_backups\scheduler_safety_backup_20261225T212656Z_595fe05e`
- Files:
  - `db.sqlite3` — size `1,571,041,280`
  - `db.sqlite3-wal` — size `0`
  - `db.sqlite3-shm` — size `32,768`
  - `manifest.json` — size `1,305`
- Manifest:
  - `status=verified`
  - `label=s4_6_pre_cleanup_migration`
  - `created_at=2026-12-25T21:26:56.976725+00:00`
  - `backup_sha256=e77100eb56c371d4e18e92f78f777c303919d81cbff06b2a95b626bfb260bec1`
  - `backup_size=1571041280`
  - `verification.integrity_check=ok`, `journal_mode=wal`, `page_count=383555`, `page_size=4096`
  - `verification.has_core_schedulerlease=false`, `core_migrations=['0001_initial']`
  - `manifest_sha256=1ecb6f3bf6108a14d2832fe98cc8d22aa895ae372c245a3191a42a82742550b2`
- New backup SHA256 computed independently matches manifest: **true**; size matches: **true**.

---

## 3. Independent verification

- CLI `--verify-only` returned `ok=true`; same SHA256/size/integrity/schema/migrations.
- Backup SQLite read-only:
  - `PRAGMA integrity_check=ok`
  - `PRAGMA foreign_key_check_count=0`
  - `journal_mode=wal`, `page_size=4096`
  - `sqlite_master` count `313`; hash `5e3edf1785de5b234fbbd1c13f304b68e8062fb946d95abe4fa96818f2e73380` — identical to source.
  - Table count `68`; `django_migrations` count `114`; core migrations `['0001_initial']`.
  - `core_schedulerlease` absent.
  - Heartbeat rows: only `id=1 price_stream:1` (legacy `id=3` absent).
- Header check note: source raw SQLite header `schema_cookie=115` (`PRAGMA schema_version=115`), backup files (both old verified backup and new backup) have normalized SQLite Online Backup header `schema_version=1` / `change_counter=1`; `sqlite_master` content hash matches source exactly. This is expected backup-api artifact, not schema divergence.
- Previous backup unchanged: size `1,570,471,936`, mtime unchanged `2026-12-25T15:57:08.733699+03:00`, manifest still `verified`, SHA256 still `2aef36a4...db949`.
- Source production DB post-check: `integrity_check=ok`, `foreign_key_check_count=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`, heartbeat rows only `id=1`.
- Scheduler processes post-check: `run_scheduler_count=0`; legacy/29704 PID rows `0`.

---

## 4. Not performed / next approval

Not performed: migration `core.0002_schedulerlease`, `.env` changes, enrollment, scheduler start/activation, backup restore/cleanup, code changes.

**Next stage requires separate approval:** apply migration `core.0002_schedulerlease` with pre/post verification and rollback readiness.
