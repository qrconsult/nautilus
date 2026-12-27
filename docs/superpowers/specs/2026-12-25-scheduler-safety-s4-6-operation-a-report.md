# S4.6 Operation A — Retire Original Launch Metadata Report

**Date:** 2026-12-25 (UTC)  
**Status:** **PASS — OPERATION A COMPLETED**  
**Scope:** only Operation A — move original `memory/scheduler_worker.json` to a unique retired archive path. No other production changes.

---

## 1. Preflight (read-only)

- UTC start: `2026-12-25T21:16:13.505455Z` (Python `21:16:14.424248Z`).
- Scheduler processes: `run_scheduler_count=0`; legacy/29704 PID rows = `0`.
- Original `memory/scheduler_worker.json`: exists, size `64`, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`, mtime `2026-12-25T14:12:38.295918+03:00`; content `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}`.
- Existing archive copy: `memory/archive/scheduler_safety/scheduler_worker_legacy_20261225T135808Z.json` exists, size 64, SHA256 `6f6ac3a8...73a1ae1`; manifest `verification_status=verified`.
- `memory/scheduler_worker.lock`: exists, size 1, SHA256 `5feceb66...7fb57e9`; untouched.
- `memory/scheduler_lease.lock`: absent.
- `.env`: SHA256 `0c8cd5a3...5630097`; no scheduler/lease/enrollment/allow keys.
- DB read-only: `integrity_check=ok`, `foreign_key_check_count=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`; heartbeat rows `id=1 price_stream:1` and `id=3 market_data_scheduler` unchanged.
- Backup available, size `1,570,471,936`, manifest `verified`, SHA256 `2aef36a4...db949`.

**Preflight decision: PASS.**

---

## 2. Operation A executed

- UTC start: `2026-12-25T21:17:18.983089Z`.
- Action: atomic `os.rename` of `D:\qrconsult_backup\nautilus\memory\scheduler_worker.json` → `D:\qrconsult_backup\nautilus\memory\archive\scheduler_safety\scheduler_worker_original_retired_20261225T211718Z.json`.
- UTC end: `2026-12-25T21:17:18.989119Z`.
- Destination was checked absent before rename; no overwrite occurred.
- Content identical: size `64`, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`; original mtime preserved `2026-12-25T14:12:38.295918+03:00`.
- No content transformation; no other files modified.

---

## 3. Post-check (read-only; `2026-12-25T21:17:33.493162Z`)

- Original path `memory/scheduler_worker.json`: **absent**.
- Retired path: exists, size 64, SHA256 `6f6ac3a8...73a1ae1` (matches expected/original).
- Existing archive copy and manifest unchanged (`scheduler_worker_legacy_20261225T135808Z.json`, SHA256 `6f6ac3a8...73a1ae1`; manifest `verified`).
- `memory/scheduler_worker.lock`: unchanged, size 1, SHA256 `5feceb66...7fb57e9`, mtime unchanged.
- `memory/scheduler_lease.lock`: still absent.
- Archive dir contents: `legacy_heartbeat_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.manifest.json`, `scheduler_worker_original_retired_20261225T211718Z.json`.
- `.env`: SHA256 `0c8cd5a3...5630097` unchanged.
- DB read-only: `integrity_check=ok`, `foreign_key_check_count=0`, `schema_version=115`, `core_schedulerlease` absent, core migrations `['0001_initial']`; heartbeat rows unchanged (`id=1 price_stream:1`, `id=3 market_data_scheduler`).
- Backup: exists, size matches manifest, manifest `verified`, SHA256 unchanged.
- Scheduler processes: `run_scheduler_count=0`; legacy/29704 rows `0`.
- Consumer effect: `scheduler_safety.integration.runtime.load_launch_file_evidence()` returns `None`; `launch_file_without_lease` evidence is gone. Heartbeat row `id=3` remains `heartbeat_without_lease`; guarded Start remains blocked until separately approved Operation B. No false RUNNING introduced.

---

## 4. Rollback readiness (not executed)

- Retired file is exact original bytes/SHA256 `6f6ac3a8...73a1ae1`; destination `memory/scheduler_worker.json` is absent.
- Rollback procedure: verify retired SHA, verify original active path absent and no new managed-worker launch metadata exists, then move retired file back to `memory/scheduler_worker.json`; verify SHA/size. If a new guarded launch file exists, do not overwrite — stop and reconcile.
- Rollback was **not** executed (not requested/approved).

---

## 5. Not performed / next approvals

Not performed: Operation B (heartbeat row `id=3` deletion/reconciliation), fresh backup, migration `0002_schedulerlease`, `.env` change, enrollment, scheduler start/activation, backup restore/cleanup, any code changes.

Each next step requires separate approval.
