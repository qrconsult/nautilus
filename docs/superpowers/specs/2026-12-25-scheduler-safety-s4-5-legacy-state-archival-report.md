# Scheduler Safety S4.5 — Legacy State Archival & Reconciliation Report

**Дата:** 2026-12-25  
**Статус:** **PASS — LEGACY ARTIFACTS ARCHIVED**  
**Scope:** read-only preflight + создание архивных копий launch metadata и legacy heartbeat. Оригиналы не изменялись/не удалялись; production DB, `.env`, migration, enrollment, scheduler processes, backup не изменялись.

---

## A. Итоговый статус

**PASS — LEGACY ARTIFACTS ARCHIVED**

- Оба legacy tree по-прежнему остановлены; `remaining_run_scheduler_count=0`.
- `memory/scheduler_worker.json` скопирован в `memory/archive/scheduler_safety/` без изменения оригинала.
- Legacy heartbeat row `core_systemheartbeat` (`name='market_data_scheduler'`, PK `id=3`) извлечена read-only и сохранена в отдельный архивный JSON; production row не изменялась.
- SHA256 оригиналов и архивов проверены; manifest verified; production DB integrity/foreign keys/схема проверены read-only.
- Reconciliation analysis выполнен; код не изменялся.
- Backup и lock files не изменялись; никаких следующих этапов S4.5 не выполнялось.

---

## B. Preflight (read-only, UTC)

**Окно preflight:** `2026-12-25T13:56:07.619909Z` — `2026-12-25T13:57:29.517044Z`.

### B.1 Scheduler processes
- `manage.py run_scheduler` процессов: **0**.
- PID `26784`, `29300`, `24736`, `22620`: отсутствуют.
- PID `29704` (из stale launch metadata): отсутствует; `target_or_29704_row_count=0`.
- Replacement scheduler processes не обнаружены.

### B.2 Legacy heartbeat (production DB)
- DB: `D:\qrconsult_backup\nautilus\db.sqlite3`, read-only URI `mode=ro`.
- Таблица: `core_systemheartbeat`; схема:
  `id INTEGER PK AUTOINCREMENT`, `name varchar(64) NOT NULL UNIQUE`, `last_seen datetime NOT NULL`, `details TEXT NOT NULL CHECK (JSON_VALID(details) OR details IS NULL)`.
- Matching row: `name='market_data_scheduler'`, **PK `id=3`**; matching count = 1.
- Всего строк в `core_systemheartbeat`: 2 (вторая: `id=1, name='price_stream:1', last_seen=2026-10-20 23:28:33.683066`, не относится к scheduler).
- Точная запись:
  - `id`: `3` (int)
  - `name`: `market_data_scheduler` (str)
  - `last_seen`: `2026-12-25 13:41:42.793851` (str, SQLite datetime text)
  - `details` (raw text, без преобразования):
    ```json
    {"state": "running", "mode": "AUTO", "execution_mode": "SIGNALS", "source": "worker", "pid": 24736, "interval_min": 5, "git_commit": "b18cc92ee563", "workdir": "D:\\qrconsult_backup\\nautilus", "snapshot_ok": true, "snapshot_symbols": 1790}
    ```
  - lease-related fields: отсутствуют (`instance_id`, `fencing_token`, `lease_domain_id`, `enrollment_version` = null/absent).
  - Canonical row hash for comparison: `6fd7a8995b6974bef0ef4ba532c01009bea7e1d37f01bad29f44c56d2caf3b54`.
- Stability check: повторное чтение через 10 секунд — `heartbeat_stable_after_10s=True` (row идентична).

### B.3 Launch metadata
- Path: `D:\qrconsult_backup\nautilus\memory\scheduler_worker.json`.
- Content: `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}`.
- Size: `64` байт; mtime UTC `2026-12-25T11:12:38.295918Z`; SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`.
- PID `29704` не существует (не активный Nautilus scheduler).

### B.4 Lock files / config / DB
- `memory/scheduler_worker.lock`: exists, size `1`, content `b'0'`, mtime UTC `2026-12-22T10:36:00.344519Z`, SHA256 `5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9`.
- `memory/scheduler_lease.lock`: отсутствует.
- `memory/archive/scheduler_safety/`: отсутствовал до архивирования.
- Production DB: `integrity_check=ok`, `foreign_key_check=0`, `journal_mode=wal`, `schema_version=115`, `core_schedulerlease` отсутствует, core migrations `['0001_initial']`.
- `.env`: SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`, scheduler/lease/enrollment/allow-ключей нет.
- Backup: существует, размер `1,570,471,936`, SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949`, manifest `verified`.

### B.5 Preflight decision
Все условия выполнены: legacy trees отсутствуют, новых scheduler процессов нет, heartbeat стабилен, launch metadata соответствует ожидаемому stale-состоянию, PID/ownership неоднозначностей нет. **Продолжение разрешено.**

---

## C. Launch metadata archive

| Параметр | Значение |
|---|---|
| Original path | `D:\qrconsult_backup\nautilus\memory\scheduler_worker.json` |
| Archive path | `D:\qrconsult_backup\nautilus\memory\archive\scheduler_safety\scheduler_worker_legacy_20261225T135808Z.json` |
| Manifest path | `D:\qrconsult_backup\nautilus\memory\archive\scheduler_safety\scheduler_worker_legacy_20261225T135808Z.manifest.json` |
| Archive timestamp UTC | `2026-12-25T13:58:08.112117+00:00` |
| Original SHA256 | `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1` |
| Archive SHA256 | `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1` |
| File size | `64` байт |
| Original modification time | `2026-12-25T11:12:38.295918+00:00` (`mtime_ns=1798197158295917900`) |
| Reason | `legacy scheduler metadata after controlled shutdown` |
| Source shutdown report | `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-5-legacy-shutdown-report.md` |
| Verification status | `verified` |

Проверка: `archive content == original content`, SHA256 равны, manifest JSON валиден и значения совпадают, исходный файл существует на месте, его SHA256/mtime/size не изменились. **Оригинал не удалялся, не перемещался и не переименовывался.**

---

## D. Heartbeat archive

| Параметр | Значение |
|---|---|
| Table | `core_systemheartbeat` |
| Primary key | колонка `id`, значение `3` |
| Archive path | `D:\qrconsult_backup\nautilus\memory\archive\scheduler_safety\legacy_heartbeat_20261225T135808Z.json` |
| Archive size | `1856` байт |
| Archive SHA256 | `e9f475abac302ffa2c853815695b3f52654c3fcf130018efc4c64cb656e01103` |
| Extracted at UTC | `2026-12-25T13:58:08.121...Z` (поле `extracted_at_utc` в файле) |
| Extraction mode | `sqlite3` read-only URI `mode=ro` |
| DB path | `D:\qrconsult_backup\nautilus\db.sqlite3` |
| DB schema_version | `115` |
| Flags | `archived_copy_only=true`, `production_row_modified=false` |
| Reason | `legacy scheduler heartbeat after controlled shutdown` |
| Source report | `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-5-legacy-shutdown-report.md` |

Архивный JSON содержит:
- `row` — точные исходные поля (`id=3`, `name`, `last_seen` raw string, `details` raw string без парсинга/реформатирования; исходный JSON в details имеет исходные пробелы и порядок полей);
- `row_declared_types`: `{'id': 'INTEGER', 'name': 'varchar(64)', 'last_seen': 'datetime', 'details': 'TEXT'}`;
- `row_python_types`: `{'id': 'int', 'name': 'str', 'last_seen': 'str', 'details': 'str'}`;
- `schema_sql`, `primary_key_columns`, `primary_key`, `extracted_at_utc`, `db_file_metadata` (size/mtime/WAL/SHM metadata), `db_schema_version`, reason/report/flags.

Проверка:
- JSON архива валиден, читается повторно;
- `row` архива == live production row (`db_live_row_equals_archive=True`);
- production row после извлечения не изменялась (id/name/last_seen/details идентичны preflight и архиву);
- production DB использовалась только read-only (`mode=ro`), без `UPDATE/DELETE/INSERT/DDL`.

**Важно:** архивная копия heartbeat и оригинальная heartbeat row в production DB — разные объекты. Оригинальная row **остаётся в production DB без изменений**.

---

## E. Reconciliation analysis

### E.1 Ответы на вопросы

1. **Может ли stale `memory/scheduler_worker.json` быть ошибочно воспринят новым кодом как активный scheduler?**  
   Нет как authoritative RUNNING: новый resolver получает `LaunchFileEvidence` через `scheduler_safety/integration/runtime.py:load_launch_file_evidence`; `detect_legacy_evidence()` добавляет `launch_file_without_lease` (instance_id отсутствует), и resolver возвращает `UNKNOWN`/`STALE` с `LEGACY_NO_LEASE`, который блокирует guarded Start. Однако legacy-чтение файла остаётся: `scheduler_worker.read_launch()` используется `spawn_worker` (проверка свежести launch <60s — для stale файла не срабатывает), `stop_worker`, и `views.py` signals page. UI-параметр `worker_managed` использует launch pid; здесь pid 29704 ≠ heartbeat pid 24736 → `false`, но сама зависимость от stale launch сохраняется. Для безопасного старта S4 файл является legacy-evidence и должен быть обработан только на следующем approved этапе.

2. **Может ли heartbeat с `state=running` и мёртвым PID повлиять на API/UI?**  
   Новый effective state API (`/api/system/services/`, `/api/signals/live/`) не показывает RUNNING: heartbeat без lease identity → `legacy_evidence`, resolver возвращает `UNKNOWN / LEGACY_NO_LEASE` (или `STALE`, если heartbeat stale и process ALIVE), `running=false`, `can_start=false`. Но legacy/UI слой зависит от heartbeat: `RuntimeServiceManager.external_scheduler_active()` проверяет только `source in (worker,docker)` и `age <= 15m` без проверки PID — в течение 15 минут после остановки он может возвращать `True` при мёртвом PID; это влияет на legacy `heartbeat.authoritative`, signals/overview UI (`worker_active`, `worker_managed`, статус), а также на legacy precheck `start_loop`/API start/LabJob на 409. `scheduler_activity()` проверяет `pid_alive(pid)`, поэтому `heartbeat_fresh=false`, `active=false`, `process_alive=false`; `views.py` signals page `worker_active` берётся из `external_scheduler_active()`, поэтому в течение окна свежести может быть временно показан active, пока heartbeat не станет stale. Сейчас heartbeat stale (`last_seen=2026-12-25 13:41:42`, >15 минут к моменту postcheck), поэтому `external_scheduler_active=false`; записи не удалялись.

3. **Какие компоненты читают legacy launch metadata?**  
   - `apps/core/scheduler_worker.py`: `read_launch()`, `spawn_worker()` (age check), `stop_worker()`, вспомогательные `_update_launch_file_pid`/`register_worker_pid` (write-пути).  
   - `apps/execution/views.py` (signals page, `read_launch()` и `hb_pid == launch.pid` для `worker_managed`).  
   - `scheduler_safety/integration/runtime.py:load_launch_file_evidence()` (через `load_state_inputs` → `build_channel_state_inputs` → `detect_legacy_evidence`).  
   - `scheduler_safety/resolver.py:detect_legacy_evidence()` (legacy evidence → UNKNOWN/STALE `LEGACY_NO_LEASE`).  
   - тесты.

4. **Какие компоненты читают legacy heartbeat?**  
   - `apps/core/runtime_manager.py`: `external_scheduler_active()`, `scheduler_activity()`, `start_loop()` precheck.  
   - `apps/core/scheduler_worker.py`: `_heartbeat_pid()`, `external_scheduler_alive()`, `stop_worker()`, `_mark_stopped()` (write), spawn prechecks.  
   - `apps/execution/mvp_views.py`: `/api/system/services/` (`scheduler_heartbeat`, legacy `authoritative`, effective payload).  
   - `apps/execution/views.py`: overview/signals pages (`heartbeat`, `scheduler_heartbeat_age`, `worker_active`, `data_as_of_display`, `/api/signals/live/` payload).  
   - `apps/core/management/commands/watchdog.py` (read/error if stale).  
   - `scheduler_safety/integration/runtime.py:_load_heartbeat_detailed()` → `effective_scheduler_state()` → `scheduler_state_payload()` (новый resolver/API).  
   - `apps/strategies/lab_jobs.py` (чтение counters/details после цикла; precheck `external_scheduler_active`), `apps/strategies/lab_api.py` (precheck).  
   - writers: `apps/market_data/tasks.py` (heartbeat `market_data_scheduler`), `apps/execution/streaming.py` (другой heartbeat name), тесты.

5. **Где legacy heartbeat используется только для отображения?**  
   `templates/dashboard.html` и `templates/signals_desk.html` через `/api/system/services/` (`scheduler_heartbeat`/`last_status`/`heartbeat_fresh`/`authoritative`/`fresh`), legacy overview/signals context (`heartbeat`, `scheduler_heartbeat_age`, `data_as_of_display`, `last_heartbeat_display`), `api_system_services` legacy поля `scheduler_heartbeat`/`last_status`, `api_signals_live` `scheduler.last_heartbeat_display`/`snapshots`; `watchdog` — диагностический CLI (exit 1 при stale); `lab_jobs` counters — отчётные counters, не authority. Новые `state`/`reason_code`/`heartbeat_state` поля — authoritative.

6. **Где heartbeat влияет на решение о запуске/остановке scheduler?**  
   - `RuntimeServiceManager.start_loop()`: `external_scheduler_active()` → блокирует local scheduler.  
   - `apps/execution/mvp_views.py` POST `/api/system/services/` (`action=start`) → `external_scheduler_active()` → 409.  
   - `apps/strategies/lab_api.py` / `apps/strategies/lab_jobs.py` `scheduler_once` precheck `external_scheduler_active()` → 409/RuntimeError.  
   - `scheduler_worker.spawn_worker()`: `external_scheduler_active() and external_scheduler_alive()`, `_heartbeat_pid()` + `pid_alive()`.  
   - `scheduler_worker.stop_worker()`: heartbeat `source/pid`, age ≤15m (manual_confirmed для stale), lease identity checks; плюс guard authorization.  
   - `scheduler_safety` `detect_legacy_evidence`/resolver: legacy heartbeat без lease identity блокирует Start (`LEGACY_NO_LEASE`); `run_market_data_scheduler`/`require_lease_checkpoint` (в staged safety mode).  
   - `SchedulerGuard` preflight effective state; `spawn_worker` guard reservation; `RuntimeServiceManager._loop` etc.

7. **Может ли отсутствие `core_schedulerlease` привести к неправильному определению состояния?**  
   Код fail-closed: `runtime._stored_domain_id()` ловит отсутствие таблицы и возвращает `None` (проверка ожидаемого domain пропускается, но не выдаётся за успех); `SQLiteLeaseBackend.probe()` ловит ошибку чтения таблицы → `LeaseProbe(authority_available=False, reason=LEASE_PROBE_FAILED)`; resolver → `UNKNOWN / LEASE_PROBE_FAILED`. При отсутствии lease mode deployment guard → `UNKNOWN / DEPLOYMENT_MISMATCH` раньше probe. `scheduler_state_payload` fallback при исключении → `UNKNOWN / LEASE_PROBE_FAILED`. Ложного RUNNING нет. До применения `0002` нельзя подтвердить lease ownership; guarded start отклоняется. После миграции таблица должна существовать, иначе состояние остаётся UNKNOWN.

8. **Какие изменения необходимы для безопасной миграции на SchedulerLease?**  
   Отдельные approval-этапы: (а) архивировать/переместить/удалить stale `memory/scheduler_worker.json` после подтверждения отсутствия процессов (сейчас только архивная копия; оригинал остаётся); (б) архивировать/очистить legacy heartbeat row `core_systemheartbeat name='market_data_scheduler'` в approved окне (иначе `heartbeat_without_lease` остаётся legacy evidence и блокирует Start даже после миграции); (в) применить `0002_schedulerlease`; (г) staged `.env`: `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`; (д) проверить deployment/domain/host/DB/lock и отсутствие legacy workers/WSL/Docker launch channels; (е) только после staged fail-closed проверки — отдельный approval на enrollment/controlled start. Код S4 уже готов к `SchedulerLease` (модель/migration/guard/runtime/resolver), но legacy artifacts currently намеренно блокируют старт.

9. **Какие проверки должны выполняться после migration `0002_schedulerlease`?**  
   Read-only: `PRAGMA integrity_check=ok`, `PRAGMA foreign_key_check=0`, таблица `core_schedulerlease` существует с ожидаемыми 22 колонками/3 CHECK constraints, `django_migrations` core содержит `0002_schedulerlease` (и `0001_initial`), таблица пуста (0 rows) до первого lease, существующие таблицы не изменены, `schema_version` изменился ожидаемо после DDL; `makemigrations --check --dry-run core`; отсутствие ACTIVE lease/`memory/scheduler_lease.lock`; отсутствие legacy scheduler/launch/heartbeat evidence (иначе API останется UNKNOWN/LEGACY_NO_LEASE); staged config с enrollment=false → все каналы fail closed, API не RUNNING; backup manifest/hash доступен.

10. **Какие признаки должны однозначно подтверждать, что новый scheduler — единственный владелец?**  
    Одновременно: OS lifetime lock `memory/scheduler_lease.lock` удерживается конкретным процессом; `SchedulerLease` row `ACTIVE` с `backend=sqlite_filelock`, `instance_id`, уникальным `fencing_token`, `lease_domain_id`, `source`, `owner_type`, `pid`, `process_identity`, `host_id`; heartbeat свежий и содержит те же `instance_id/fencing_token/enrollment_version`; process probe `ALIVE` и observed identity совпадает; нет других `manage.py run_scheduler`/wrapper процессов; resolver/API `state=RUNNING`, `running=true`, `owner` соответствует каналу, `can_start=false`, нет `UNKNOWN/CONFLICT/STALE`; legacy launch/heartbeat evidence отсутствует; keeper подтверждает fencing; после остановки lock освобождён, row `RELEASED`, процесс отсутствует; никакого второго владельца/дубликата.

### E.2 Таблица legacy artifacts

| Legacy artifact | Current state | Consumers | Risk | Recommended handling |
|---|---|---|---|---|
| `memory/scheduler_worker.json` | Exists; stale PID 29704 (не существует), started_at `09:11:34 UTC`; SHA256 `6f6ac3...`; архивная копия создана, оригинал на месте | `scheduler_worker.read_launch/spawn_worker/stop_worker`, signals `views.py`, `runtime.load_launch_file_evidence` → `detect_legacy_evidence`, resolver, тесты | Stale launch → `launch_file_without_lease` (блокирует guarded Start, UNKNOWN); UI может использовать launch для `worker_managed`; старый код может прочитать файл | Архивировать и оставить оригинал до отдельного approval; после подтверждения отсутствия процессов — approved rename/remove; не удалять сейчас |
| Legacy heartbeat `core_systemheartbeat` id=3 `market_data_scheduler` | Exists; `source=worker`, `pid=24736`, `state=running`, `last_seen=2026-12-25 13:41:42.793851`, lease fields null; стабильна; архивная копия создана, production row не изменена | `runtime_manager.external_scheduler_active/scheduler_activity`, `scheduler_worker` heartbeat functions/spawn/stop, `mvp_views`, `views` UI/API, `watchdog`, `runtime._load_heartbeat_detailed` → resolver, `lab_jobs`/`lab_api` | `heartbeat_without_lease` блокирует guarded Start (UNKNOWN LEGACY_NO_LEASE); legacy `external_scheduler_active` до 15m может считать мёртвый worker активным (сейчас stale); UI legacy поля/authoritative могут вводить в заблуждение; не является authoritative status | Не изменять; на отдельном approval архивировать/очистить legacy row (или иной согласованный reconciliation) после backup; не полагаться на неё как на status |
| `core_schedulerlease` table/row | Table отсутствует; row отсутствует; core migrations `0001_initial` | `runtime._stored_domain_id`, `SQLiteLeaseBackend.probe/acquire`, `SchedulerGuard`, resolver, API serializer | Без таблицы probe → UNKNOWN `LEASE_PROBE_FAILED`, guarded Start отклоняется; нельзя подтвердить lease ownership; domain check пропускается до migration | Применить `0002_schedulerlease` только separate approval после backup/stop/cleanup; затем read-only проверки |
| `memory/scheduler_lease.lock` | Отсутствует | `FileLock.probe/acquire`, `SQLiteLeaseBackend`, `SchedulerGuard`, resolver | Отсутствие lock = нет активного владельца; ручное создание/удаление может нарушить authority | Не создавать/не удалять вручную; управляется только SchedulerGuard/lease backend |
| `memory/scheduler_worker.lock` | Exists; size 1, content `0`, mtime 2026-12-22, SHA256 `5feceb...` | `scheduler_worker._launch_lock` — mutex запуска UI worker, не lease authority | Stale lock file не является OS-held lock после процессов; ручное удаление не требуется и не разрешено; при spawn mutex используется | Оставить без изменений; не удалять сейчас; при будущем cleanup только approved с доказательством отсутствия процессов |
| `memory/archive/scheduler_safety/*` | Новые архивы launch metadata + manifest + legacy heartbeat JSON; оригиналы не изменены | Нет production-кода; только audit/evidence | Нет runtime-риска; содержит исторические данные (не секреты) | Хранить как доказательство; не подключать к runtime; не удалять без archive policy |
| Legacy scheduler processes | 4 PID отсутствуют; `remaining_run_scheduler_count=0` | OS process list, heartbeat writers, scheduler registry | Нет живых legacy writer; heartbeat остаётся stale | Не запускать legacy; следующий этап только по approval |
| Production backup | Exists; SHA256 `2aef36...`, manifest verified | Rollback evidence | Не изменять/не удалять | Хранить; использовать только по approved rollback |

---

## F. Post-checks (после архивирования)

Проверено read-only в `2026-12-25T13:58:57.981646Z`:

- **Scheduler processes:** `remaining_run_scheduler_count=0`; PIDs `26784/29300/24736/22620/29704` отсутствуют.
- **Original launch:** существует, size `64`, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`, mtime UTC `2026-12-25T11:12:38.295918Z` — совпадает с preflight.
- **Launch archive:** существует, size `64`, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`; `content_equals_original=True`; manifest JSON валиден, `verification_status=verified`, SHA/size совпадают.
- **Heartbeat archive:** существует, size `1856`, SHA256 `e9f475abac302ffa2c853815695b3f52654c3fcf130018efc4c64cb656e01103`; JSON валиден; flags `archived_copy_only=true`, `production_row_modified=false`; `row` архива == live production row.
- **Production DB read-only:** `integrity_check=ok`, `foreign_key_check=0`, `schema_version=115`, `core_schedulerlease` отсутствует, `core_migrations=['0001_initial']`, `heartbeat_total_rows=2`, matching legacy rows=1; live heartbeat row `id=3` не изменена (`db_live_row_equals_archive=True`).
- **`.env`:** SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097` unchanged.
- **Memory:** `memory/scheduler_worker.json` SHA256 `6f6ac3...` unchanged; `memory/scheduler_worker.lock` SHA256 `5feceb...` unchanged; `memory/scheduler_lease.lock` отсутствует.
- **Backup:** exists, size `1,570,471,936`, SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949`; manifest `verified`.
- **Archive dir files:** `legacy_heartbeat_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.json`, `scheduler_worker_legacy_20261225T135808Z.manifest.json`.

---

## G. Не выполненные действия

Явно не выполнялось (требует отдельных разрешений):

- удаление или перемещение/переименование исходной `memory/scheduler_worker.json`;
- изменение/очистка/удаление legacy heartbeat row в production DB;
- удаление или изменение `memory/scheduler_worker.lock`;
- создание/изменение `memory/scheduler_lease.lock`;
- migration `core 0002_schedulerlease`;
- изменение `.env` / lease mode / enrollment / allow_unguarded;
- controlled `run_scheduler --once`;
- запуск постоянного scheduler owner;
- rollback/restore/cleanup backup;
- изменение кода приложения, deployment guard, Docker, WSL, сервисов, процессов.

**Работа остановлена после создания отчёта. Следующие этапы S4.5 требуют отдельного разрешения.**
