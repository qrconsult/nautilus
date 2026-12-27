# S4.6 Operation B — Reconcile Legacy Scheduler Heartbeat Row Report

**Date:** 2026-12-25 (UTC)  
**Status:** **PASS — OPERATION B COMPLETED**  
**Scope:** only Operation B — delete exactly one legacy scheduler heartbeat row (`core_systemheartbeat id=3`, `market_data_scheduler`) after exact archive/owner verification. No other production changes.

---

## 1. Preflight (read-only)

- UTC start: `2026-12-25T21:22:36.299661Z` (Python `21:22:36.952882Z`).
- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows = `0`.
- Operation A state: `memory/scheduler_worker.json` absent.
- `memory/scheduler_worker.lock`: exists, size 1, SHA256 `5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9`, mtime `2026-12-22T13:36:00.344519+03:00`.
- `memory/scheduler_lease.lock`: absent.
- `.env`: size 829, SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`, unchanged; no scheduler/lease/enrollment keys.
- Heartbeat archive `memory/archive/scheduler_safety/legacy_heartbeat_20261225T135808Z.json`: exists, size `1856`, SHA256 `e9f475abac302ffa2c853815695b3f52654c3fcf130018efc4c64cb656e01103`.
- Live target pre-check: exactly 1 matching row:
  - `id=3`, `name=market_data_scheduler`
  - `last_seen=2026-12-25 13:41:42.793851`
  - `details` (raw TEXT, length 240): `{"state": "running", "mode": "AUTO", "execution_mode": "SIGNALS", "source": "worker", "pid": 24736, "interval_min": 5, "git_commit": "b18cc92ee563", "workdir": "D:\\qrconsult_backup\\nautilus", "snapshot_ok": true, "snapshot_symbols": 1790}`
- Exact match against archive `row` fields (`id`, `name`, `last_seen`, `details`): **all identical**. Row had not been updated and did not acquire a new owner.
- Other heartbeat row `id=1 name=price_stream:1 last_seen=2026-10-20 23:28:33.683066 details={"state":"stopped","mode":"price","ticks":5}` unchanged.
- DB read-only: `integrity_check=ok`, `foreign_key_check_count=0`, `journal_mode=wal`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`.
- Backup `...\scheduler_safety_backup_20261225T125648Z_eea56cd8\db.sqlite3`: exists, size `1,570,471,936`, size matches manifest, manifest `verified`, SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949`, integrity `ok`.

**Preflight decision: PASS.**

---

## 2. Operation B executed

- UTC start: `2026-12-25T21:23:34.325927Z`.
- Transaction: `BEGIN IMMEDIATE` (SQLite, timeout 30s, busy timeout 30000ms).
- Inside transaction:
  - target select returned exactly 1 row;
  - every archived field (`id`, `name`, `last_seen`, `details`) matched expected archive exactly before DELETE;
  - executed:
    ```sql
    DELETE FROM core_systemheartbeat
     WHERE id=3 AND name='market_data_scheduler';
    ```
  - asserted `rowcount == 1`;
  - asserted remaining rows matching `id=3 OR name='market_data_scheduler'` = `0`;
  - `COMMIT`.
- UTC end: `2026-12-25T21:23:34.348830Z`.
- No DDL; no other rows deleted/updated; no files written by Operation B.

---

## 3. Post-check (read-only; `2026-12-25T21:23:41.219392Z`)

- `target_id3_match_count=0`; `id1_present=True`.
- Heartbeat rows now only:
  `{"details": "{\"state\": \"stopped\", \"mode\": \"price\", \"ticks\": 5}", "id": 1, "last_seen": "2026-10-20 23:28:33.683066", "name": "price_stream:1"}`.
- DB read-only: `integrity_check=ok`, `foreign_key_check_count=0`, `journal_mode=wal`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`.
- `memory/scheduler_worker.json`: absent.
- `memory/scheduler_worker.lock`: unchanged, SHA256 `5feceb66...7fb57e9`, mtime unchanged.
- `memory/scheduler_lease.lock`: still absent.
- `.env`: unchanged, SHA256 `0c8cd5a3...5630097`.
- Archives unchanged:
  - `legacy_heartbeat_20261225T135808Z.json`: size `1856`, SHA256 `e9f475abac302ffa2c853815695b3f52654c3fcf130018efc4c64cb656e01103`.
  - `scheduler_worker_legacy_20261225T135808Z.json`: size `64`, SHA256 `6f6ac3a8...73a1ae1`.
  - `scheduler_worker_legacy_20261225T135808Z.manifest.json`: size `832`, SHA256 `81fe2b027d925095800e0383894021250746b92db9da39a6fd4c3006a44b4370`.
  - `scheduler_worker_original_retired_20261225T211718Z.json`: size `64`, SHA256 `6f6ac3a8...73a1ae1`.
- Backup unchanged: exists, size matches manifest, manifest `verified`, SHA256 `2aef36a4...db949`.
- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows `0`.
- Consumer checks (read-only production code):
  - `scheduler_safety.integration.runtime.load_launch_file_evidence()` → `None`.
  - `RuntimeServiceManager.external_scheduler_active()` → `False`.
- Legacy evidence inputs (`launch_file_without_lease` and `heartbeat_without_lease`) are now absent. No false RUNNING introduced.

---

## 4. Rollback readiness (not executed)

- Exact original row is preserved in `memory/archive/scheduler_safety/legacy_heartbeat_20261225T135808Z.json` (`row` object; verified SHA256 `e9f475...e01103`).
- Exact rollback procedure (only with separate approval, if needed): insert the original row with exact `id=3`, `name='market_data_scheduler'`, `last_seen='2026-12-25 13:41:42.793851'`, and exact raw `details` string from archive, only after confirming no current `id=3` or `market_data_scheduler` row exists; verify canonical row matches archive. Alternatively restore verified backup with all DB writers stopped by separate approval.
- If a new guarded scheduler creates new heartbeat/lease state before rollback, stop and reconcile manually; do not overwrite new owner state.
- Rollback was **not** executed (not requested/approved).

---

## 5. Not performed / next approvals

Not performed: fresh production backup (S4.6 Stage 4), migration `core.0002_schedulerlease`, `.env` changes, enrollment, scheduler start/activation, backup restore/cleanup, code changes, Obsidian vault changes.

Next stage requires separate approval: fresh production backup and verification, then separately migration `0002_schedulerlease`.
