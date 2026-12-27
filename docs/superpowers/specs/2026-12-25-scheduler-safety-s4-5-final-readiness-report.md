# Scheduler Safety S4.5 — Final Readiness Report

**Дата:** 2026-12-25  
**Режим:** read-only preflight + подготовка скриптов/документации/изолированных тестов.  
**Финальный статус:** **READY FOR OPERATOR APPROVAL**  
**Production activation:** **НЕ ВЫПОЛНЕНА** (S4.5.5 не активирован; S4.5.0 — GO для подготовки/approval gates).

---

## 1. Executive Summary

Выполнена полная read-only подготовка перехода с двух legacy scheduler worker на единственный lease-защищённый scheduler:

- Актуальный process inventory подтвердил **два живых legacy дерева**: `29300 → 26784` и `22620 → 24736`, оба `manage.py run_scheduler`, owner `WIN-GV5029AIISU\user`, без lease-полей в heartbeat, старый `git_commit=b18cc92ee563`.
- Внешние Windows/Docker launch channels не найдены; **WSL Ubuntu-26.04 остановлена**, её внутренние cron/systemd не инспектировались без запуска distro → **UNKNOWN** (требует подтверждения оператора).
- Рабочая SQLite БД: `PRAGMA integrity_check = ok`, `journal_mode=wal`, размер main DB `1,570,140,160` байт, WAL `10,089,912` байт, SHM `32,768` байт; `core_schedulerlease` отсутствует, применена только `core.0001_initial`; свободно ~203.7 GB.
- Конфигурация не активирована: `NAUTILUS_SCHEDULER_LEASE_MODE`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED` отсутствуют в `.env` и process env.
- API: оба endpoint используют единый effective-state serializer; `running == (state == RUNNING)`; отсутствие lease/таблицы/legacy heartbeat не даёт ложного RUNNING. Изолированные API-тесты зелёные.
- Подготовлены и протестированы: backup-скрипт (SQLite Online Backup API, read-only source, dry-run default), stop plan для каждого дерева, migration plan с проверкой на временной БД, staged enrollment plan, activation runbook, rollback plan.
- Все production gates явно перечислены в §15. Ни один production process не остановлен, миграция не применена, `.env`/memory-файлы/рабочая БД не изменены.

---

## 2. S4.5.0 Final Read-only Preflight

### 2.1. Process inventory (актуальный)

| PID | PPID | Роль | Executable | Command line | Created (MSK) | Owner | Observed process identity |
|---:|---:|---|---|---|---|---|---|
| **29300** | 26532 (не существует) | wrapper Tree A | `D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe` | `manage.py run_scheduler` | 2026-12-25 02:15:33.387730 | `WIN-GV5029AIISU\user` | `win:filetime:134426277333877302` |
| **26784** | 29300 | worker Tree A | `C:\Users\user\AppData\Roaming\uv\python\cpython-3.13-windows-x86_64-none\python.exe` | `"uv python" manage.py run_scheduler` | 2026-12-25 02:15:33.542110 | `WIN-GV5029AIISU\user` | `win:filetime:134426277335421108` |
| **22620** | 26532 (не существует) | wrapper Tree B | `D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe` | `manage.py run_scheduler` | 2026-12-25 12:11:34.009822 | `WIN-GV5029AIISU\user` | `win:filetime:134426634940098223` |
| **24736** | 22620 | worker Tree B | `C:\Users\user\AppData\Roaming\uv\python\cpython-3.13-windows-x86_64-none\python.exe` | `"uv python" manage.py run_scheduler` | 2026-12-25 12:11:34.047866 | `WIN-GV5029AIISU\user` | `win:filetime:134426634940478662` |

- Других процессов `manage.py run_scheduler` не обнаружено.
- Оба wrapper-процесса имеют несуществующего родителя PID `26532` (detached/orphaned).
- Process identity получена read-only через Win32 creation filetime (`probe_process` с контрольным expected identity; observed identity зафиксирована).
- **Heartbeat:** `core_systemheartbeat.name='market_data_scheduler'`, `source=worker`, `state=ok/running`, `pid=26784` (в ранее наблюдаемых срезах также `pid=24736` — оба worker'а перезаписывают одну запись), `git_commit=b18cc92ee563`, `workdir=D:\qrconsult_backup\nautilus`; lease-поля `instance_id`, `fencing_token`, `lease_domain_id`, `enrollment_version`, `host_id`, `process_identity` = `null`.
- **Launch metadata:** `memory/scheduler_worker.json` = `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}`; PID `29704` **не существует** — launch-файл stale и не соответствует live workers. `memory/scheduler_worker.lock` = `0` (1 байт, mtime 2026-12-22). `memory/scheduler_lease.lock` — отсутствует.
- **Logs:** `logs/scheduler_web_launch.log` активно обновляется (последние строки — сигнальные карточки/циклы), размер ~12 MB.
- Вывод: оба дерева — именно Nautilus legacy scheduler; к S4 lease-контуру они не относятся; текущий heartbeat не является lease owner.

### 2.2. External scheduler inventory

| Источник | Проверка | Результат |
|---|---|---|
| Windows Task Scheduler | `Get-ScheduledTask`, всего 206 задач, фильтр по actions `nautilus|qrconsult_backup|run_scheduler|manage.py` | **0 совпадений** |
| Windows Services | `Win32_Service` фильтр Name/DisplayName/PathName | **0 совпадений** |
| Startup folders | User/All Users Startup | только `desktop.ini` |
| Registry Run | HKCU/HKLM `...\Run` | scheduler-записей нет |
| PowerShell profiles | `$PROFILE` / CurrentUserAllHosts/AllUsers* | профиль пользователя существует, совпадений `nautilus|run_scheduler|manage.py|scheduler` нет |
| Docker | `docker ps -a` | только `spannercg-omni` (Up) и 2 exited Spanner-контейнера; Nautilus scheduler контейнеров нет |
| WSL | `wsl.exe -l -v` | `Ubuntu-26.04` **Stopped**, `docker-desktop` Running; внутренние `cron/systemd/cron.d` не инспектировались, чтобы не запускать distro → **UNKNOWN** |
| PostgreSQL/Redis local | порты `5432`, `6432` | не слушаются; `SCHEDULER_SAFETY_TEST_POSTGRES_DSN` не задан |
| Repo launch channels | поиск `run_scheduler`/`NAUTILUS_SCHEDULER_*` | `scripts/start_dev.ps1` (ручной dev launcher, не запускался — auto-migrate), `docker-compose.yml` scheduler (не запущен, запрещён в SQLite-профиле), тестовые/CI контуры |

**UNKNOWN launch channels:** внутренние cron/systemd/systemd timers WSL `Ubuntu-26.04`; внешние скрипты/планировщики вне repo (если есть) — операционное подтверждение. До activation оператор должен подтвердить отсутствие или отдельно разрешить read-only инспекцию WSL.

### 2.3. Database readiness

| Параметр | Значение |
|---|---|
| DB engine / path | SQLite / `D:\qrconsult_backup\nautilus\db.sqlite3` |
| Main DB size | 1,570,140,160 байт (~1.46 GiB) |
| WAL / SHM | `db.sqlite3-wal` 10,089,912 байт; `db.sqlite3-shm` 32,768 байт |
| Journal mode | `wal` (`wal_autocheckpoint=1000`) |
| `PRAGMA integrity_check` | **ok** |
| `PRAGMA foreign_key_check` | 0 нарушений |
| page_count × page_size | 383,335 × 4,096 |
| `core_schedulerlease` | **отсутствует** |
| `django_migrations` для `core` | только `0001_initial` |
| Свободное место | 203,655,897,088 байт (~189.7 GiB) |
| Существующие backup-файлы | не найдены в repo root/memory |
| Возможность backup | да: требуемый запас `source + 512 MiB ≈ 2.11 GB` доступен |

Миграция `core.0002_schedulerlease` не применена; БД готова к контролируемому backup и последующей миграции после approval gates.

### 2.4. Configuration readiness

- `.env` (sha256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097`) **не содержит** scheduler/lease/enrollment/unguarded-ключей.
- Process env текущего процесса: scheduler/lease/enrollment/allow-переменные отсутствуют.
- `load_scheduler_safety_config()`: `lease_mode=unknown`, `enrollment_complete=False`, `validation_errors=('lease_mode_missing',)`.
- `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED` отсутствует (fail-closed default).
- Deployment identity (read-only, без credentials):
  - host_id: `win:4aee0fed-ead8-4701-a7ae-89b6df0f5c99`
  - boot_id: `win-boot:2026-12-24T13:35:06Z`
  - DB path: `D:\qrconsult_backup\nautilus\db.sqlite3`
  - lock path: `D:\qrconsult_backup\nautilus\memory\scheduler_lease.lock` (родитель `memory/` существует; lock-файл отсутствует)
  - domain id: `sqlite:win:4aee0fed-ead8-4701-a7ae-89b6df0f5c99:f94857c6c9bd45d330fc44b6cd035bc9:7c6acc71e042ff3353f148d5854194e3`
- Текущий deployment guard: `allowed=False, reason=lease_mode_unknown, start_allowed=False`.
- Гипотетическая staged-конфигурация (`lease_mode=sqlite_single_host`, `enrollment_complete=false`) без применения: `allowed=True, reason=ok, start_allowed=False`, domain id совпадает.
- Секреты/credentials в отчёт не включены; `.env` не изменялся.

### 2.5. API readiness

Код (read-only):
- `/api/system/services/` (`apps/execution/mvp_views.py:1092-1103`) и `/api/signals/live/` (`apps/execution/views.py:3023-3033`) используют общий `apps/core/scheduler_observability.scheduler_state_payload` → `effective_scheduler_state` → `serialize_scheduler_state`.
- `running` строго равен `state == RUNNING` (`scheduler_safety/integration/api.py:58,72`); оба endpoint обновляют `running` из payload.
- Отсутствующая `SchedulerLease` таблица/ошибка probe → `UNKNOWN / lease_probe_failed`; без lease mode текущий deployment guard → `UNKNOWN / deployment_mismatch`.
- Legacy heartbeat без lease → `UNKNOWN / legacy_no_lease` (не lease owner, `can_start=false`, `running=false`).
- Свежий heartbeat + мёртвый процесс → `UNKNOWN / heartbeat_process_mismatch` (не RUNNING).
- `local`/`external`/`owner` вычисляются только по активному authority lock + ACTIVE row.
- Изолированные API consistency тесты зелёные (`SchedulerApiConsistencyIntegrationTests`: STOPPED/RUNNING/STALE/unconfigured, одинаковые state-поля в обоих API; `running == (state == RUNNING)`).
- Production HTTP API с credentials не вызывался; start/stop API не вызывались. Readiness подтверждён кодом и изолированными API/serializer тестами.

### 2.6. S4.5.0 verdict

**S4.5.0: GO (для подготовки и перехода к operator approval gates).**  
**NO-GO для фактической активации** до выполнения перечисленных approval gates в §15 и подтверждения UNKNOWN WSL-каналов.

---

## 3. S4.5.1 Backup Preparation

### Процедура
- Скрипт: `scripts/scheduler_safety_backup.py` + модуль `scheduler_safety/backup.py`.
- Метод: SQLite **Online Backup API** через `sqlite3.Connection.backup` из **read-only** source-соединения (`file:...?mode=ro`).
- WAL consistency: backup API копирует транзакционно согласованный снимок, включая закоммиченные WAL-кадры; **checkpoint не запускается**, `-wal`/`-shm` не копируются вручную и не изменяются; backup-файл self-contained.
- Уникальное имя: `scheduler_safety_backup_<UTC timestamp>_<uuid8>/db.sqlite3` + `manifest.json`.
- Dry-run — режим по умолчанию: только stat source + проверка свободного места; **source DB не открывается**, nothing is created.
- `--execute` создаёт backup только после отдельного approval; проверяет запас места (`source size + 512 MiB`); после backup проверяет `PRAGMA integrity_check`, page_count/page_size, journal_mode, migrations, `sha256`; пишет manifest с `created_at`, source size/mtime, backup sha256/size, verification, restore note.
- `--verify-only <file>` проверяет существующий backup read-only.

### Команды (не выполнять execute без approval)
```powershell
# Dry-run (безопасно, уже проверено; ничего не создаёт)
.\.venv\Scripts\python.exe scripts\scheduler_safety_backup.py `
  --source db.sqlite3 `
  --backup-root D:\qrconsult_backup\nautilus_scheduler_backups `
  --label s4_5_preflight

# EXECUTE — только после отдельного approval на backup production DB
.\.venv\Scripts\python.exe scripts\scheduler_safety_backup.py `
  --source db.sqlite3 `
  --backup-root D:\qrconsult_backup\nautilus_scheduler_backups `
  --label s4_5_pre_migration --execute

# Verify existing backup
.\.venv\Scripts\python.exe scripts\scheduler_safety_backup.py `
  --verify-only D:\qrconsult_backup\nautilus_scheduler_backups\<backup_dir>\db.sqlite3
```

Подготовительный dry-run выполнен: `status=planned`, `dry_run=true`, `wal_checkpoint_performed=false`, backup root после dry-run отсутствует. Реальный backup **не создавался**.

### Restore procedure (rollback only, separate approval)
1. Остановить **все** процессы, пишущие в SQLite (scheduler, web, auxiliary), подтвердить отсутствие процессов/соединений с DB (нельзя восстанавливать поверх работающего процесса).
2. Сохранить диагностику: manifest, логи, `db.sqlite3*` текущего состояния (переместить/архивировать по approved rollback runbook, не удалять без необходимости).
3. Восстановить `db.sqlite3` из verified backup (manifest `status=verified`, `integrity_check=ok`, sha256 совпадает).
4. Удалить/переместить старые `db.sqlite3-wal`/`-shm` текущей БД, чтобы не смешать их с восстановленным main-файлом.
5. Read-only проверить `PRAGMA integrity_check`, migrations state; запуск web/scheduler — только по отдельному approval.
6. Никогда не удалять ACTIVE lease/lock при живом/неподтверждённом владельце.

---

## 4. S4.5.2 Legacy Scheduler Retirement Preparation

### Tree A
- Wrapper: PID **29300**, `D:\...\.venv\Scripts\python.exe manage.py run_scheduler`, created `2026-12-25T02:15:33.387730+03:00`, parent `26532` (dead), owner `WIN-GV5029AIISU\user`, identity `win:filetime:134426277333877302`.
- Worker: PID **26784**, `uv python ... manage.py run_scheduler`, created `2026-12-25T02:15:33.542110+03:00`, parent `29300`, owner `WIN-GV5029AIISU\user`, identity `win:filetime:134426277335421108`.

### Tree B
- Wrapper: PID **22620**, `D:\...\.venv\Scripts\python.exe manage.py run_scheduler`, created `2026-12-25T12:11:34.009822+03:00`, parent `26532` (dead), owner `WIN-GV5029AIISU\user`, identity `win:filetime:134426634940098223`.
- Worker: PID **24736**, `uv python ... manage.py run_scheduler`, created `2026-12-25T12:11:34.047866+03:00`, parent `22620`, owner `WIN-GV5029AIISU\user`, identity `win:filetime:134426634940478662`.

### Read-only pre-check перед каждым деревом (обязательно, не выполнять stop при mismatch)
```powershell
Get-CimInstance Win32_Process -Filter "ProcessId=26784 OR ProcessId=29300" |
  Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine,CreationDate
# Проверить parent-child: 26784.ParentProcessId == 29300
# Проверить executable/cmdline/owner/creation time против таблицы выше.
```
```python
# Read-only identity check (ожидаемый identity из таблицы выше; ALIVE = identity совпала)
from scheduler_safety.process import probe_process
probe_process(26784, 'win:filetime:134426277335421108', 'win:4aee0fed-ead8-4701-a7ae-89b6df0f5c99')
```
Если PID отсутствует/изменился/identity mismatch/parent-child нарушен — **остановиться и пересобрать inventory** (approval gate).

### Stop sequence (НЕ ВЫПОЛНЯТЬ без approval; только targeted PID, без `/IM python.exe`)
**Tree A:**
1. Проверить identity/PID/parent/cmdline/owner (см. выше); подтвердить heartbeat/logs.
2. Завершить child worker targeted: `taskkill /PID 26784 /T /F` (только PID 26784, не массовый kill).
3. Подтвердить отсутствие PID 26784; если wrapper 29300 ещё жив — повторно проверить его identity/cmdline/creation time и завершить targeted: `taskkill /PID 29300 /F`.
4. Подтвердить отсутствие обоих PID; heartbeat больше не обновляется; других `run_scheduler` не добавилось.

**Tree B:**
1. Проверить identity/PID/parent/cmdline/owner для 22620/24736.
2. Завершить child worker targeted: `taskkill /PID 24736 /T /F`.
3. Подтвердить отсутствие 24736; если wrapper 22620 жив — повторно проверить identity и `taskkill /PID 22620 /F`.
4. Подтвердить отсутствие обоих PID.

**Критерии завершения stage:** все 4 PID absent; `Get-CimInstance Win32_Process | Where CommandLine -match 'manage\.py run_scheduler'` пусто; новых scheduler-процессов нет; lease lock отсутствует. **Не удалять/не менять** launch/heartbeat files на этом этапе — это отдельный approval step.

> UI `stop_worker` для legacy worker'ов не использовать: они без active S4 lease/reservation; guard остановку отклонит; launch PID 29704 не совпадает с live worker.

---

## 5. S4.5.3 Migration Preparation

- Migration: `apps/core/migrations/0002_schedulerlease.py`.
- Dependency graph: `dependencies = [('core', '0001_initial')]`; `0001_initial` применена; других зависимостей нет.
- Operation: только `migrations.CreateModel(SchedulerLease, db_table='core_schedulerlease')`; существующие таблицы не изменяются.
- SQL (проверено на временной БД через `sqlmigrate core 0002_schedulerlease`):
```sql
BEGIN;
CREATE TABLE "core_schedulerlease" (
  "key" varchar(64) NOT NULL PRIMARY KEY,
  "backend" varchar(32) NOT NULL,
  "status" varchar(16) NOT NULL,
  "owner_instance_id" varchar(36) NULL,
  "fencing_token" bigint NOT NULL,
  "lease_domain_id" varchar(255) NULL,
  "source" varchar(16) NULL,
  "owner_type" varchar(24) NULL,
  "enrollment_version" varchar(32) NULL,
  "pid" bigint NULL,
  "process_identity" varchar(200) NULL,
  "process_started_at" datetime NULL,
  "host_id" varchar(160) NULL,
  "boot_id" varchar(160) NULL,
  "instance_started_at" datetime NULL,
  "acquired_at" datetime NULL,
  "reserved_until" datetime NULL,
  "launcher_pid" bigint NULL,
  "heartbeat_at" datetime NULL,
  "released_at" datetime NULL,
  "release_reason" varchar(64) NULL,
  "updated_at" datetime NOT NULL,
  CONSTRAINT "core_schedulerlease_singleton_key" CHECK ("key" = 'market_data_scheduler'),
  CONSTRAINT "core_schedulerlease_fencing_nonnegative" CHECK ("fencing_token" >= 0),
  CONSTRAINT "core_schedulerlease_status_valid" CHECK ("status" IN ('RESERVED', 'ACTIVE', 'RELEASED'))
);
COMMIT;
```
- Обратимость: Migration reverse = `DeleteModel`; проверено на изолированной temp SQLite: `0001` → no table; `0002` → table + 22 columns; rollback to `0001` → table absent. Индексы: `sqlite_autoindex_core_schedulerlease_1` (PK).
- Влияние на старый код: старые worker'ы таблицу игнорируют; поэтому legacy должны быть остановлены до миграции/активации. Миграция не включает enrollment и не создаёт lease row.
- Точная команда применения (НЕ ВЫПОЛНЯТЬ без approval):
```powershell
.\.venv\Scripts\python.exe manage.py migrate core 0002_schedulerlease --verbosity 2
```
- Предварительные условия после будущего approval: backup verified; legacy workers stopped; внешние scheduler отсутствуют/подтверждены; подтверждение отсутствия дубликатов; затем выполнить только эту миграцию; read-only проверить `PRAGMA integrity_check`, наличие таблицы/колонок, `core` migrations `['0001_initial','0002_schedulerlease']`, отсутствие lease row; enrollment остаётся false.

---

## 6. S4.5.4 Enrollment Preparation

### Staged configuration (НЕ применять к `.env` без отдельного approval)
```dotenv
NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host
NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false
NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0
```
Порядок применения (каждый шаг — separate gate):
1. Backup verified; legacy stopped; external launch channels подтверждены.
2. Migration `0002` применена и проверена read-only.
3. Изменён production `.env` staged-конфигурацией (enrollment=false, allow_unguarded=0); новые процессы/веб при необходимости перезапущены оператором.
4. Проверка fail-closed staged-режима (изолированные тесты уже подтверждают логику; на production — read-only проверки API/CLI без start):
   - все start-каналы отклоняются с `ENROLLMENT_INCOMPLETE` / `DEPLOYMENT_REJECTED`;
   - `legacy heartbeat without lease` → `UNKNOWN / LEGACY_NO_LEASE`, не lease owner и не RUNNING;
   - отсутствие lease → `STOPPED/CLEAN` (при enrollment=true) или `UNKNOWN/ENROLLMENT_INCOMPLETE` (при false), не RUNNING;
   - API `/api/system/services/` и `/api/signals/live/` не сообщают ложный RUNNING;
   - `ensure_scheduler_running` disabled; Docker scheduler forbidden.
5. Только после успешной проверки staged-режима — отдельный approval на `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true` (без автоматического включения).

Изолированная проверка S4.5.4 (`test_s4_5_enrollment_prep.py`): все launch channels при enrollment=false → `StartRejected(ENROLLMENT_INCOMPLETE)`, legacy heartbeat → `UNKNOWN/LEGACY_NO_LEASE` (owner none), отсутствие lease → `STOPPED/CLEAN` с `running=false`.

---

## 7. S4.5.5 Controlled Activation Runbook

**Все шаги ниже — только после отдельных approval gates; не выполнять сейчас.**

### Pre-launch checklist (read-only evidence)
- [ ] Backup manifest verified (`status=verified`, `integrity_check=ok`, sha256), backup path зафиксирован.
- [ ] Migration `0002` применена; read-only таблица `core_schedulerlease` существует; lease row отсутствует.
- [ ] Legacy workers отсутствуют: 4 PID absent, `manage.py run_scheduler` поиск пуст.
- [ ] Внешние scheduler отсутствуют или отключены оператором; WSL cron/systemd подтверждены (или инспекция approved).
- [ ] Staged config применён; enrollment=true подтверждён отдельным approval; `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`.
- [ ] Process identity/host_id соответствует domain id; lock path отсутствует; DB path canonical.
- [ ] Stale legacy launch file `memory/scheduler_worker.json` (PID 29704 dead) архивирован/перемещён по отдельному approval; stale legacy `SystemHeartbeat` row (без lease identity) архивирован/удалён по отдельному approval (иначе resolver вернёт `UNKNOWN/LEGACY_NO_LEASE` и старт будет отклонён).
- [ ] API initial state: ожидается `STOPPED/CLEAN` (или иной fail-closed без RUNNING/CONFLICT/STALE); `can_start=true` только при enrollment=true и чистом состоянии.

### Контролируемый запуск (один канал, без параллельного второго scheduler)
**Рекомендуемый первый smoke-запуск — CLI `--once` (CLI_ONCE), один цикл с чистым release:**
```powershell
# Только после approval gate на запуск; проверить, что нет других run_scheduler
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'manage\.py\s+run_scheduler' }

.\.venv\Scripts\python.exe manage.py run_scheduler --once --verbosity 2
```
Проверки во время/после:
1. Lease acquired: `core_schedulerlease` row ACTIVE на время цикла; `memory/scheduler_lease.lock` существует; затем row RELEASED и lock отсутствует после завершения (clean release в `finally`).
2. Heartbeat `market_data_scheduler` содержит lease metadata: `instance_id`, `fencing_token`, `lease_domain_id`, `process_identity`, `host_id`, `source=worker`; `state` проходит running/ok; lease identity соответствует row.
3. Один контролируемый cycle; проверить `scheduled_job`/`run_full_cycle` checkpoints, `load_cached_onchain_snapshot`/`refresh_onchain_snapshot` fencing, вердикты/данные без дублирования.
4. Процесс завершился; `run_scheduler` процессов нет; lease row RELEASED; lock отсутствует; дубликатов нет.
5. API `/api/system/services/` и `/api/signals/live/` согласованы; свежий heartbeat после release может дать fail-closed UNKNOWN (не RUNNING) — зафиксировать reason; при необходимости очистка/await stale только по отдельному approval.
6. Сохранить доказательства: stdout/stderr, lease row snapshot, heartbeat, API payload, process list.

**Если требуется постоянный единственный owner (отдельный approval после успешного one-shot):**
- Запустить ровно один разрешённый long-running канал (предпочтительно UI managed worker с reservation/redeem/ownership-stop или CLI `manage.py run_scheduler` — выбрать один, не оба).
- Убедиться: process identity/lease domain/ownership совпадают; heartbeat lease metadata; API `RUNNING`, `owner` соответствует каналу, `running=true`; нет второго процесса; observer jobs работают в lease-context.
- Остановка — только через ownership-safe `stop_worker` (для managed) или контролируемое завершение с подтверждением identity; после остановки проверить release/orphan reconciliation, отсутствие ACTIVE lease без owner, отсутствие дубликатов.
- **Никогда не запускать второй scheduler для проверки.**

---

## 8. Rollback Plan

1. **Остановить новый scheduler** через его канал (UI managed stop с ownership guard или targeted verified process stop); подтвердить отсутствие всех его процессов. Не удалять ACTIVE lease/lock, пока владелец не доказан отсутствующим.
2. Если процесс остановлен аварийно: подтвердить dead по process identity; освободить/маркировать orphaned ACTIVE row только через approved reconcile (`stop_worker` cleanup / lease backend), не удалять lock вручную.
3. **Enrollment=false** (отдельный config approval); остановить новые циклы; убедиться, что start-каналы снова fail-closed.
4. Вернуть конфигурацию к предыдущему состоянию (убрать staged scheduler keys) только по отдельному approval; сохранить копию конфигурации/диагностику.
5. Сохранить диагностику: логи, lease row, heartbeat, launch, backup manifest; зафиксировать причину rollback.
6. Проверить lease/launch/heartbeat: нет ACTIVE lease без живого owner; launch/heartbeat не вводят resolver в ложный RUNNING.
7. **Backup restore только при необходимости и по отдельному approval:** остановить всех DB writers, проверить manifest/integrity/sha, восстановить backup, убрать старые несовместимые `-wal`/`-shm`, read-only проверить integrity/migrations; никогда не восстанавливать поверх работающего процесса.
8. Rollback triggers: `lease_lost`/suspected storm, watchdog saturation, CONFLICT/UNKNOWN/legacy evidence, deployment/domain mismatch, duplicate owners, crash loop, data integrity concern, API/state inconsistency.

---

## 9. Test Results (изолированно)

- Основной набор (scheduler safety + integration + launch channels + onchain fencing + observer lifecycle + stop TOCTOU + isolation + API serialization + scheduler regressions):
  **334 passed, 19 skipped, 19 subtests passed**.
- Signals/signal review: **145 passed, 16 subtests passed**.
- Новые S4.5 prep tests:
  - `scheduler_safety/tests/test_s4_5_backup.py`: **4 passed** (dry-run ничего не создаёт; WAL uncheckpointed backup+manifest verified; уникальные каталоги; corruption rejected).
  - `scheduler_safety/tests/test_s4_5_enrollment_prep.py`: **3 passed** (enrollment=false reject всех каналов; legacy heartbeat не owner/не RUNNING; отсутствие lease → STOPPED/running=false).
- Migration checks:
  - `manage.py makemigrations --check --dry-run core` → **No changes detected in app 'core'**.
  - `sqlmigrate core 0002_schedulerlease` на изолированной temp DB → SQL CreateModel только новой таблицы.
  - temp SQLite forward/rollback: `0001` (no table) → `0002` (table + 22 columns) → rollback `0001` (no table).
  - `test_s4_1_migration.py` входит в зелёный набор.
- SQLite test DB checks: все тесты использовали temp SQLite/тестовую in-memory DB; test isolation guard активен; production `memory/`/`.env`/DB не затронуты.
- **SKIPPED (не маскировались):** 18 PostgreSQL integration tests — `SCHEDULER_SAFETY_TEST_POSTGRES_DSN is not set`; локальный PostgreSQL не слушает 5432/6432, изолированная тестовая PostgreSQL недоступна; + 1 POSIX-only тест на Windows (`os.kill for POSIX`).
- **FAIL:** нет.

---

## 10. Modified / New Files (S4.5 preparation)

Новые файлы:
- `scheduler_safety/backup.py`
- `scripts/scheduler_safety_backup.py`
- `scheduler_safety/tests/test_s4_5_backup.py`
- `scheduler_safety/tests/test_s4_5_enrollment_prep.py`
- `docs/superpowers/specs/2026-12-25-scheduler-safety-s4-5-final-readiness-report.md`

Предыдущие изменения S4.2–S4.4.2 остаются в рабочем дереве без новых изменений production-кода в S4.5 фазе. Production код, `.env`, DB, миграции, memory-файлы и процессы в S4.5 не менялись. Commit/push не выполнялся.

---

## 11. Production State Before / After

| Объект | До | После | Изменение |
|---|---|---|---|
| `memory/scheduler_worker.json` | sha256 `6F6AC3A81B86BC45621C57DA3F26375E56E3177D8C282498C545E53EA73A1AE1`, mtime 14:12:38 | тот же sha256/mtime | **нет** |
| `memory/scheduler_worker.lock` | sha256 `5FECEB66FFC86F38D952786C6D696C79C2DBC239DD4E91B46729D73A27FB57E9`, mtime 22.12 | тот же sha256/mtime | **нет** |
| `.env` | sha256 `0C8CD5A39B1626F875D563BBE6FDCCFD04558009D7C990A9891D65E8A5630097` | тот же sha256/mtime | **нет** |
| `memory/scheduler_lease.lock` | отсутствует | отсутствует | **нет** |
| backup root `D:\qrconsult_backup\nautilus_scheduler_backups` | отсутствует | отсутствует | **нет** |
| Рабочая DB: `core_schedulerlease` / core migrations | нет / `0001_initial` | нет / `0001_initial` | **нет** |
| Процессы legacy scheduler | 26784/29300, 24736/22620 | те же PID/creation time | **не трогались** |
| Heartbeat | live legacy worker, без lease-полей | live legacy worker продолжает обновляться (pid меняется между 26784/24736) | естественная активность legacy, не наши записи |

Все проверки production DB выполнялись `sqlite3` в `mode=ro`; backup dry-run не открывал source DB и ничего не создавал.

---

## 12. Unresolved Risks

1. Два legacy worker'а остаются активными до отдельного approval; они продолжают писать heartbeat/DB/onchain cache без lease; их необходимо остановить до миграции/enrollment/activation.
2. WSL `Ubuntu-26.04` остановлена; внутренние cron/systemd не проверены → **UNKNOWN**; до activation требуется подтверждение оператора/отдельная инспекция.
3. Launch-файл `memory/scheduler_worker.json` stale (PID 29704 dead); legacy heartbeat без lease-полей; для чистого preflight потребуется approved cleanup (архивирование launch file и legacy heartbeat row).
4. Миграция `0002` не применена; lease таблица отсутствует; backup production DB ещё не создан (требуется отдельный approval).
5. Production `.env` не переведён в staged-конфигурацию; enrollment=false; `NAUTILUS_SCHEDULER_LEASE_MODE` отсутствует.
6. Backup после остановки legacy перед миграцией рекомендуется выполнить повторно (quiescent snapshot) по отдельному approval; текущий backup script поддерживает это.
7. PostgreSQL integration tests остаются skipped без `SCHEDULER_SAFETY_TEST_POSTGRES_DSN` (SQLite single-host target; PG contour отдельно).
8. Test isolation guard действует в pytest-процессе; другие runners требуют аналогичной дисциплины (в этом этапе использовался pytest).

---

## 13. Actions Requiring Separate Operator Approval

1. **Backup production DB:** выполнить `scripts/scheduler_safety_backup.py --execute` (чтение рабочей DB и создание backup вне repo).
2. **Остановить Tree A:** targeted stop PID 26784, затем PID 29300 после повторной identity-проверки.
3. **Остановить Tree B:** targeted stop PID 24736, затем PID 22620 после повторной identity-проверки.
4. **WSL/external channel confirmation:** подтвердить отсутствие cron/systemd в `Ubuntu-26.04` или разрешить read-only инспекцию/запуск distro.
5. **Очистка stale legacy launch file** `memory/scheduler_worker.json` (архивирование/перемещение) после подтверждения отсутствия legacy processes.
6. **Очистка/архивирование legacy heartbeat row** `core_systemheartbeat.name='market_data_scheduler'` (изменение production DB; только после backup и подтверждения отсутствия процессов).
7. **Применить миграцию:** `python manage.py migrate core 0002_schedulerlease --verbosity 2` после verified backup и остановки legacy.
8. **Изменить production `.env`:** staged config `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`; при необходимости перезапустить web/новые процессы.
9. **Включить enrollment:** `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true` только после staged fail-closed проверки.
10. **Запустить production scheduler:** один канал, сначала controlled `run_scheduler --once` smoke, затем при необходимости постоянный единственный owner; каждый запуск — отдельный approval.
11. **Rollback actions:** остановка нового scheduler, возврат enrollment/config, восстановление backup/очистка lease/launch/heartbeat — только по отдельному approval.

---

## 14. Final Verdict

- **S4.5.0:** GO (preparation complete; activation blocked by approval gates + WSL confirmation).
- **S4.5.1 Backup Prep:** READY (scripted/tested, not executed on production).
- **S4.5.2 Legacy Stop Prep:** READY (two verified plans, not executed).
- **S4.5.3 Migration Prep:** READY (SQL/reversibility checked on temp DB, not applied).
- **S4.5.4 Enrollment Prep:** READY (staged config/tests fail-closed, not applied).
- **S4.5.5 Activation Prep:** READY (runbook prepared, not executed).
- **Rollback Plan:** READY.
- **Test suites:** PASS (334 + 145; 19 skipped explained; 0 failed).

**FINAL STATUS: READY FOR OPERATOR APPROVAL.**  
Ни одно production-действие из §13 не выполнено; S4.5 activation не начата.
