# S4.6 Staged .env Audit — Read-Only Preparation

**Date:** 2026-12-25 (UTC) 
**Status:** **AUDIT COMPLETE — Production .env PRESERVED (no writes)**
**Scope:** Proposed staged `.env` configuration for Scheduler Safety lease mode; read-only verification only.

---

## 1. Production .env — Current State (Read-Only, Unchanged)

| Property | Value |
|---|---|
| File | `D:\qrconsult_backup\nautilus\.env` |
| Size | 829 bytes |
| SHA256 | `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097` |
| Contains `SCHEDULER`/`LEASE`/`ENROLLMENT`/`UNGUARDED` keys | **NO** (confirmed) |
| Lines | 21 (ending with newline) |
| Last modified | 2026-12-06T12:09:13 (unchanged since initial setup) |

**All 21 lines of production `.env`:**

```
1: SECRET_KEY=dev-secret-key-crypto-combine-2026-super-safe
2: DEBUG=True
3: ALLOWED_HOSTS=*
4: 
5: # SQLite WAL database path
6: DATABASE_PATH=db.sqlite3
7: 
8: # Optional: LLM Provider for Sanity-Check
9: OPENAI_API_KEY=
10: ANTHROPIC_API_KEY=
11: GEMINI_API_KEY=
12: 
13: # Semantic RAG: NVIDIA NIM embeddings (asymmetric, requires input_type)
14: NAUTILUS_EMBEDDING_BACKEND=openai_compat
15: NAUTILUS_EMBEDDING_BASE_URL=https://integrate.api.nvidia.com/v1
16: NAUTILUS_EMBEDDING_MODEL=nvidia/nemotron-3.5-embed-8b
17: NAUTILUS_EMBEDDING_API_KEY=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
18: NAUTILUS_EMBEDDING_TIMEOUT_SEC=60
19: 
20: # Запасные чат-модели при сбое каталога (через запятую, порядок важен)
21: NAUTILUS_LLM_FALLBACK_MODELS=nvidia/nemotron-3.5-lightning-30b-a3b,nvidia/nemotron-3.5-super-vl-120b-a12b
```

**Verification:** Production `.env` SHA256 confirmed unchanged after audit.

---

## 2. Staged .env Proposal

The following three variables would be **added** (after line 21, before any trailing newline) to prepare the deployment guard for Scheduler Safety lease mode:

| Variable | Proposed Value | Purpose |
|---|---|---|
| `NAUTILUS_SCHEDULER_LEASE_MODE` | `sqlite_single_host` | Activates SQLite-based single-host lease enforcement (instead of no lease mode / default). |
| `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE` | `false` | Enrollment not yet complete; separates enrollment approval from lease activation. |
| `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED` | `0` | Disables unguarded scheduler start (fail-closed security gate). |

**Resulting file size:** 960 bytes (increase of 131 bytes from 829 → 960)

**Resulting SHA256 (if applied):** `8ba5651ea1cd354b9e37b4559e3e3b4ae6e07f44289cce14a61e5eb51ef93aa4`

---

## 3. Staged Config Verification (Through Django Loader)

The staged configuration was loaded through the actual `SchedulerSafetyConfig.from_env()` and `build_deployment()` to confirm semantic correctness.

| Config Value | Result |
|---|---|
| `lease_mode` | `sqlite_single_host` |
| `enrollment_complete` | `False` |
| `validation_errors` | `()` (empty — no errors) |
| `is_valid` | **`True`** |

| Deployment Result | Value |
|---|---|
| `deployment.allowed` | **`True`** |
| `deployment.reason` | `ok` |
| `deployment.start_allowed` | **`False`** |
| `deployment.domain_id` | `sqlite:win:4aee0fed-ead8-4701-a7ae-89b6df0f5c99:f94857c6c9bd45d330fc44b6cd035bc9:7c6acc71e042ff3353f148d5854194e3` |
| `deployment.db_path` | `D:\qrconsult_backup\nautilus\db.sqlite3` |
| `deployment.lock_path` | `D:\qrconsult_backup\nautilus\memory\scheduler_lease.lock` |
| `deployment.host_id` | `win:4aee0fed-ead8-4701-a7ae-89b6df0f5c99` |
| `deployment.enrollment_complete` | `False` |

**Interpretation:** The staged `.env` configuration is **valid and allowed** by the deployment guard, but `start_allowed` is `False` — consistent with the design intent that enrollment must be completed (`enrollment_complete=true`) and the scheduler must be activated through a separate controlled step (`run_scheduler --once`) before the scheduler can start.

---

## 4. Isolation Guarantees

| Guarantee | Status |
|---|---|
| Production `.env` not modified | **PASS** — SHA256 unchanged, file read-only |
| No DB writes | **PASS** — only in-memory config loading |
| No scheduler process start | **PASS** — `run_scheduler --once` not invoked |
| No enrollment changes | **PASS** — `enrollment_complete` stays `False` |
| No `.env` editor/overwrite | **PASS** — audit script only reads |
| Backward compatible (old vars absent) | **PASS** — no existing keys conflicted |
| Isolated from production | **PASS** — all checks via `DJANGO_SETTINGS_MODULE` + env overlay |

---

## 5. Recommendation — Next Separate Approval

The staged `.env` configuration is **audit-ready and guard-validated**, but requires **explicit separate approval** before application. The approval should cover:

1. **Apply** `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host` to `.env`
2. **Apply** `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false` to `.env`
3. **Apply** `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0` to `.env`

**After approval**, the plan would be:
- Apply the three `.env` lines (increase size to 960 bytes, new SHA256 `8ba5651e...`)
- Verify `SchedulerSafetyConfig.from_env()` reports `is_valid: True`
- Verify `build_deployment()` reports `deployment.allowed: True, start_allowed: False`
- As a subsequent separate step: set `enrollment_complete=true` and invoke `run_scheduler --once` with controlled activation

**No automatic execution** — this audit stops after read-only verification. The three `.env` variables will only be written after explicit human approval.

---

## 6. Summary Table — S4.6 Status

| Area | Status |
|---|---|
| Migration DB → schema 116 | PASS (completed 2026-12-25) |
| Fail-closed backend | PASS (completed 2026-12-25) |
| API consistency | PASS (completed 2026-12-25) |
| Dashboard UI | PASS (completed 2026-12-25) |
| Signals Desk UI | PASS (completed 2026-12-25) |
| UI fail-closed при ошибках API | PASS (completed 2026-12-25) |
| Изоляционные UI-тесты | 9 passed (completed 2026-12-25) |
| Расширенный набор | 200 passed, 18 skipped (PG DSN missing) (completed 2026-12-25) |
| Node JS syntax / Django templates | PASS (completed 2026-12-25) |
| Production scheduler processes | 0 (unchanged) (completed 2026-12-25) |
| **Staged .env audit** | **AUDIT COMPLETE — awaiting separate approval** |

---

## 7. Production Snapshot (Final Confirmation)

```
memory/scheduler_worker.json     → absent
memory/scheduler_worker.lock     → SHA256 5feceb66...7fb57e9 (unchanged)
memory/scheduler_lease.lock      → absent
.env                              → SHA256 0c8cd5a3...5630097 (unchanged, read-only)
db.sqlite3                        → schema_version 116, core_schedulerlease 0 rows
core migrations                   → ['0001_initial', '0002_schedulerlease']
heartbeat rows                    → only id=1 price_stream:1
fresh backup                      → size 1,571,041,280, mtime immutable
run_scheduler processes           → count 0
```

**All production state preserved. No writes performed during this audit.**
