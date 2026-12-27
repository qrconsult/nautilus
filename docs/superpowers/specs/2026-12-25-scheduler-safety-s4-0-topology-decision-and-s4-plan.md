# Scheduler Safety — S4.0 Topology Decision & S4.1–S4.5 Plan

**Дата:** 2026-12-25  
**Статус:** проектирование. Реализация S4 не разрешена и не начата.  
**Основание:** S4.0 read-only диагностика (Windows host + SQLite, активный legacy UI-spawn worker PID 26784, Docker PostgreSQL профиль не запущен, PgBouncer не обнаружен, `scheduler_safety` только в изолированном пакете).  
**Ограничения:** только новый проектный документ. Код, шаблоны, API, БД, миграции, `.env`, конфигурация, Docker/Compose, процессы, `enrollment_complete`, торговые настройки и существующие незакоммиченные изменения не изменяются. Commit/push не выполняется.

---

## 1. Исходные факты S4.0

- Host: Windows 11, репозиторий `D:\qrconsult_backup\nautilus`.
- Web: `manage.py runserver 127.0.0.1:8000` (PID 26532 в process tree).
- Фактическая БД: SQLite `D:\qrconsult_backup\nautilus\db.sqlite3` (~1.56 GB, WAL), Django `ENGINE=sqlite3`, `DEBUG=True`, `REDIS_URL` не задан.
- Активный scheduler: external worker (`manage.py run_scheduler`, PID 26784, wrapper PID 29300), запущен как дочерний процесс web (UI `spawn_worker`); `memory/scheduler_worker.json` соответствует PID 26784; heartbeat `source=worker`, PID 26784, свежий.
- Worker работает из snapshot `git_commit=b18cc92ee563`; `scheduler_safety` в нём не интегрирован.
- PostgreSQL/PgBouncer на host не запущены, порты 5432/6432 не слушаются; Docker-контейнеров Nautilus нет; Compose PostgreSQL/TimescaleDB профиль описан, но не запущен.
- В `.env` нет `DB_ENGINE`, `POSTGRES_*`, `REDIS_URL`, `NAUTILUS_SCHEDULER_*`; для Compose отсутствует `POSTGRES_PASSWORD`.
- `scheduler_safety` — isolated package; production-импортов нет.
- Windows Task Scheduler: 206 задач, 0 совпадений по nautilus/scheduler/run_scheduler/manage.py/python; WSL/systemd/cron внутри WSL не проверялись → UNKNOWN.
- Старые Nautilus Docker images не обнаружены; `postgres:16-alpine` — локальный тестовый образ с прошлой PostgreSQL-валидации, без контейнера.

---

## 2. Сравнение вариантов топологии

### 2.1. Сводная матрица

| Критерий | Вариант A: SQLite single-host | Вариант B: PostgreSQL shared (web/worker/Docker) |
|---|---|---|
| Где живут scheduler-процессы | Только текущий Windows-host/kernel; web + worker/local loop/CLI на одном host | Host web/worker + Docker scheduler (и при необходимости несколько web-процессов) |
| БД | Существующая `db.sqlite3` (WAL) на локальном ФС | Одна canonical PostgreSQL/TimescaleDB DB для всех scheduler-процессов |
| Допустимые каналы | `run_scheduler` CLI/`--once`, `start_dev.ps1`, UI `spawn_worker`/`stop_worker`, `RuntimeServiceManager` local, LabJob `scheduler_once` через guard; Docker scheduler запрещён | Все перечисленные + Docker Compose `scheduler`; все используют один PostgreSQL lease-домен |
| Единый lease | OS lifetime file lock (`memory/scheduler_lease.lock`) + `SchedulerLease` row → `source=sqlite_filelock` | Dedicated session advisory lock PostgreSQL + `SchedulerLease` row → `source=postgres_advisory` |
| Crash | ОС освобождает file lock; row может остаться `ACTIVE`; process probe DEAD + no legacy → `STOPPED(clean_after_crash)` | PostgreSQL закрывает сессию → advisory lock освобождается; resolver аналогично, с учётом host/process probe |
| Stale heartbeat | Process ALIVE + heartbeat STALE → `STALE`, Start запрещён; process DEAD/no lock → recovery после подтверждения | То же; для Docker `process_state=N/A`, RUNNING только FRESH+active lease |
| UNKNOWN | Ошибка probe/DB/process, отсутствие identity, host mismatch, enrollment incomplete → `UNKNOWN`, Start запрещён | Дополнительно network partition/закрытая dedicated session/PgBouncer/недоступный lease probe → `UNKNOWN`; host mismatch для удалённого worker → UNKNOWN |
| CONFLICT | Local + external/legacy или несколько owners → `CONFLICT`, авто-остановки нет | Local + external/docker/несколько instance/legacy → `CONFLICT`; авто-остановки нет |
| Deployment guard | Режим `sqlite_single_host`; запрет `source=docker`, `DB_ENGINE=postgres`, второго host/kernel, network FS; domain id `sqlite:<host_id>:<db_hash>:<lock_hash>` | Режим `postgres_shared`; один canonical DB/domain id; direct/session connection (без transaction pooling); SQLite/Docker смешивание запрещено |
| Несколько web-процессов | Допустимы только на одном host/kernel с общей локальной ФС; один OS lease; in-memory `_state` не authority | Допустимы на разных hosts/процессах, если все используют ту же canonical PG DB и session advisory lock |
| Влияние на рабочую БД | Минимальное: SQLite остаётся; добавить таблицу `SchedulerLease` согласованной миграцией; backup перед миграцией | Требуется перенос/переключение рабочей БД на PostgreSQL или отдельная canonical PG DB; большой объём миграции данных (SQLite ~1.56 GB) и deployment-изменения |
| Влияние на развёртывание | Не нужен PostgreSQL/Docker; сохраняется текущий Windows-host; Docker scheduler отключается; нужен deployment guard и локальный supervisor/rollback | Нужны PostgreSQL/TimescaleDB, Docker/Compose запуск, dedicated connections, проверка PgBouncer/session policy, сетевые/операционные изменения |
| Основные риски | Локальная ФС/NFS/OneDrive; второй host/Docker обойдёт OS lock; нет горизонтального масштабирования; process probe только на этом host | Сложнее миграция и topology; PgBouncer transaction pooling ломает session lock; network partition/watchdog; Docker restart/backoff; multi-host process probe |
| Когда выбирать | Немедленная S4-интеграция на текущем рабочем host без миграции БД | Требуется Docker scheduler, несколько hosts/контейнеров, Linux/gunicorn production, shared lease между host и Docker |

### 2.2. Вариант A — SQLite single-host

**Допустимые каналы:** только на одном Windows-host/kernel:

- CLI `manage.py run_scheduler`;
- `manage.py run_scheduler --once`;
- `scripts/start_dev.ps1` (запускает `manage.py run_scheduler` на том же host);
- UI `spawn_worker`/`stop_worker` (дочерний worker на том же host);
- `RuntimeServiceManager.start_loop('scheduler')` (in-process поток в web);
- LabJob `scheduler_once` — только через общий guard/lease;
- `ensure_scheduler_running` — только через guard либо удалить/запретить.

**Запрещено:** Docker Compose `scheduler`, любой `NAUTILUS_SCHEDULER_SOURCE=docker`, PostgreSQL lease-домен, второй host/kernel, network FS (SMB/NFS/OneDrive/сетевой диск) для `db.sqlite3` или lock-файла.

**Единый lease:**

- Authority — OS lifetime lock `memory/scheduler_lease.lock` (Windows `LockFileEx`/`msvcrt.locking`), удерживается открытым fd; автоматически освобождается ОС при смерти процесса.
- `SchedulerLease` row в SQLite хранит `instance_id`, `fencing_token`, `source/owner`, `enrollment_version`, `lease_domain_id`, heartbeat/status; authority всегда проверяется через `FileLock.probe`, а не через `status`.
- `lease_domain_id` = `sqlite:<host_id>:<resolved_db_path_hash>:<resolved_lock_path_hash>`; `host_id` = Windows MachineGuid (как в S3.3 process identity).
- `acquire`/`reserve`/`redeem`/`release`/`reconcile` выполняются под FileLock и SQLite `BEGIN IMMEDIATE`; `operation_lock` сериализует keeper/guard/release; watchdogs ограничены.

**Crash / stale / UNKNOWN / CONFLICT:**

- Crash worker: ОС снимает FileLock; row может остаться `ACTIVE`; process probe `DEAD` + heartbeat/launch matching + нет legacy → `STOPPED(clean_after_crash)`; explicit Start реклеймит row с новым fencing token.
- Stale heartbeat + process ALIVE: `STALE`, Start запрещён; ручной managed stop возможен только при полном ownership/identity и подтверждении.
- Stale heartbeat + process DEAD/no lock: восстановление только после подтверждения отсутствия второго владельца/legacy; без авто-рестарта.
- UNKNOWN: ошибка SQLite/FileLock/process probe, отсутствие identity, enrollment incomplete, deployment mismatch → Start запрещён.
- CONFLICT: local + external/legacy owner или несколько instance → CONFLICT, автоматической остановки нет.
- Keeper: 15-секундный tick, timeout/retry; `SUSPECTED`/`LOST` fail-stop, без auto-reacquire; capacity exhaustion остаётся `SUSPECTED` до операторского вмешательства.

**Deployment guard и второй scheduler:**

- `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host` (default неизвестен → fail-closed).
- Startup guard каждого канала проверяет: `DB_ENGINE=sqlite`, `source != docker`, `host_id` совпадает с domain, DB/lock paths локальные, domain id совпадает, нет legacy evidence, `enrollment_complete` только после rollout.
- Отказ при `DB_ENGINE=postgres`, `POSTGRES_*` lease mode, `NAUTILUS_SCHEDULER_SOURCE=docker`, наличии Docker scheduler/контейнеров, network FS, чужом host_id.
- Второй scheduler не проходит OS lock; UI/guard/backend дополнительно проверяют effective state и fencing.

**Несколько web-процессов:**

- Только на одном host/kernel; все web-процессы используют один и тот же локальный `db.sqlite3` и `memory/scheduler_lease.lock`.
- In-memory `RuntimeServiceManager._state` не authority; local loop только через shared guard.
- Несколько web-процессов могут иметь независимые UI-состояния, но effective state вычисляется общим lease/OS lock; Start из второго процесса отклоняется при активном/STALE/UNKNOWN lease.
- Network FS/несколько hosts не поддерживаются.

**Влияние на рабочую БД и deployment:**

- Рабочая SQLite DB сохраняется; S4.1 добавляет аддитивную таблицу `SchedulerLease` согласованной миграцией (после backup; не в S4.0).
- Не требуется PostgreSQL/PgBouncer/Docker; текущий Windows-host и web/worker остаются.
- Нужны deployment guard, активация enrollment (default false) и контролируемый rollout; Docker Compose scheduler остаётся выключенным/запрещённым этим профилем.

### 2.3. Вариант B — PostgreSQL shared

**Допустимые каналы:** все поддерживаемые scheduler-каналы, включая Docker Compose `scheduler`, при условии одного canonical PostgreSQL lease-домена (host web/local/worker + Docker + несколько web-процессов).

**Единый lease:**

- Dedicated psycopg3 connection, session advisory lock `pg_try_advisory_lock(1312900436, 1)` (namespace 0x4E415554); lease row/fencing в canonical DB.
- `acquire`/`reserve`/`redeem`/`release`/`reconcile` под dedicated connection и launch xact lock; watchdog закрывает connection при timeout/network blackhole.
- Lease connection обязан идти **мимо PgBouncer transaction/statement pooling** (direct/session), иначе authority теряется; домен `postgres:<system_identifier>:<database_oid>:<namespace>:<runtime_key>`, без fallback на hash DSN.

**Crash / stale / UNKNOWN / CONFLICT:**

- Crash: закрытие сессии PostgreSQL освобождает advisory lock; orphaned ACTIVE row не является живым владельцем; process DEAD + no legacy + authority free → `STOPPED(clean_after_crash)`.
- Stale heartbeat + process ALIVE → `STALE`, Start запрещён; managed stop только с ownership/identity; Docker — без UI stop.
- UNKNOWN: потеря соединения/network partition, lease probe/close error, PgBouncer/domain mismatch, отсутствие identity host/process → Start запрещён; watchdog/client deadline обеспечивает fail-closed.
- CONFLICT: local + external/docker, несколько instance/владельцев, legacy → CONFLICT, без auto-stop.
- Для multi-host worker без доверенного remote process probe process_state=`UNKNOWN` (кроме Docker `N/A` по policy).

**Deployment guard:**

- `NAUTILUS_SCHEDULER_LEASE_MODE=postgres_shared`; один canonical DB; domain id совпадает; `DB_ENGINE=postgres`; SQLite/Docker смешивание запрещено; PgBouncer session/direct validated; Docker разрешён только с PG; restart policy с backoff при busy/UNKNOWN.
- Все web/worker/Docker используют один lease; второй scheduler отклоняется session lock; Docker не останавливается через UI.

**Несколько web-процессов:** допустимы на разных hosts/процессах, если все подключаются к одной canonical PG DB и проходят domain guard; authority — session lock, не `_state`.

**Влияние на рабочую БД и deployment:**

- Требуется перевести рабочую БД с SQLite на PostgreSQL (или создать/подключить canonical PostgreSQL DB с данными), настроить `DB_ENGINE=postgres`, `POSTGRES_*`, Redis/Compose, Docker/сервисы, direct/session PgBouncer policy; это существенно сложнее и требует отдельного плана миграции 1.56 GB SQLite и backup/rollback.
- Требует проверки PgBouncer (если используется вне Compose), сетевой стабильности, multiple hosts, watchdog/partition, Docker restart policy.

---

## 3. Разбор отдельных каналов

| Канал | Решение для SQLite single-host (рекомендуется) | Решение для PostgreSQL shared (если выбран) |
|---|---|---|
| LabJob `scheduler_once` | Перевести `_execute_scheduler_once` на `SchedulerGuard.acquire_start`/release вокруг `run_market_data_scheduler`; не запускать при UNKNOWN/STALE/CONFLICT/legacy; release в `finally`; `run_verdicts` в том же lease-контексте; добавить тест конкуренции с UI/local worker | То же с Postgres lease; проверить `lease_domain_id`; не доверять только `external_scheduler_active` |
| CLI `--once` | `Command.handle --once` вызывает guard/acquire до `run_full_cycle(force_secondary=True)`, release в `finally`; `force_secondary` не обходит lease; при busy/STALE/UNKNOWN отказ | То же + PG session lock; Docker/CLI используют один canonical DB |
| `onchain_dca` | Привязать фоновый refresh к lease handle (проверка перед сетевыми вызовами и перед `_write_disk_cache`/`os.replace`); при `lease_lost` — fail-stop без auto-retry; для web `indicators.py` не запускать lease-unaware async refresh (только чтение кэша или refresh через scheduler); предпочтительно синхронный refresh в lease-проверенном цикле | То же, плюс проверка lease в фоновом потоке при network blackhole; тесты после `lease_lost` нет `os.replace` |
| `RuntimeServiceManager` | Local `start_loop('scheduler')` через guard/OS lease; `_state` только UI; stop только своего local loop; при внешнем/чужом lease start отклонён; `external_scheduler_active` не заменяет effective state | То же, плюс session lock/shared lease; multi-web процессы координируются через PG |
| `spawn_worker` / `stop_worker` | Reservation→redeem с instance_id/process identity; launch-file только после reservation; ownership stop только при полном совпадении lease/launch/heartbeat/process; worker на том же host и том же SQLite/lock | То же + owner/docker policy; Docker worker не останавливается UI; PG domain id |
| `ensure_scheduler_running` | Удалить/запретить или перевести на общий guard; не запускать при busy/STALE/UNKNOWN/legacy; добавить статический тест отсутствия обходов | То же + lease domain/session guard; без direct start |
| `start_dev.ps1` | Запускает только `run_scheduler`, который сам берёт SQLite lease; скрипт не обходит guard; при busy/UNKNOWN worker выходит с понятным кодом | Запускает worker с PG domain config; guard/mode проверка |
| Docker Compose `scheduler` | **Запрещён** deployment guard для `sqlite_single_host` | Разрешён только `postgres_shared` с canonical DB, direct/session PgBouncer, restart/backoff, domain guard |
| UI/local web | Web остаётся на Windows SQLite; `runserver`/один host; in-process local loop только через guard; несколько web-процессов только same host/kernel | Web/gunicorn могут быть multi-host, но все scheduler-каналы — shared PG lease |
| Внешние ОС-планировщики/старые скрипты | Операционно подтвердить отсутствие; SQLite host остаётся только один; старые скрипты не должны запускать worker в обход guard | Подтвердить отсутствие/миграцию внешних каналов; иначе они создают второй lease-домен |

---

## 4. Рекомендуемая топология

### Рекомендация: **SQLite single-host на текущем Windows-host** для S4.1–S4.5

**Аргументы:**

1. Текущая рабочая БД — SQLite `db.sqlite3` (~1.56 GB); PostgreSQL/PgBouncer не запущены, Docker профиль Nautilus не работает. Переход на PostgreSQL shared потребовал бы миграции большой рабочей БД и изменения deployment до доказательства safety-интеграции.
2. SQLite single-host уже является поддерживаемым контуром S2.2/S3.3: OS lifetime lock, single-host/kernel, `host_id`/domain, process identity, watchdog, crash recovery и тесты реализованы и проверены.
3. Текущий рабочий сценарий — Windows host + web/worker (UI spawn_worker); для него достаточно SQLite OS lock, без Docker/PgBouncer/сетевой инфраструктуры.
4. Это позволяет провести S4.1–S4.5 контролируемо, не смешивая интеграцию safety с миграцией БД и инфраструктурным переходом.

**Обязательные условия действия рекомендации:**

- `NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`; `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false` до controlled enrollment.
- Deployment guard жёстко отклоняет `source=docker`, `DB_ENGINE=postgres`, PostgreSQL lease mode, второй host/kernel, network FS/SMB/NFS/OneDrive и наличие Docker scheduler.
- Все scheduler-каналы из §3 (включая LabJob, `--once`, `onchain_dca`, `RuntimeServiceManager`, `spawn_worker`, `ensure_scheduler_running`) проходят через единый guard; новые production-вызовы `run_market_data_scheduler` вне guard запрещены.
- `db.sqlite3` и `memory/scheduler_lease.lock` находятся на локальной ФС одного Windows-host; backup перед S4.1.
- Docker Compose scheduler остаётся остановленным/запрещённым в этом профиле; Docker-профиль может быть включён только после отдельного решения о PostgreSQL-топологии.

### Когда рекомендация меняется на PostgreSQL shared

Перейти на PostgreSQL shared (после отдельного S4.0/PG validation) необходимо, если:

- требуется Docker Compose `scheduler` или контейнерный scheduler;
- нужны несколько hosts/контейнеров или горизонтальное масштабирование web/gunicorn;
- планируется production на Linux/нескольких ОС;
- локальная ФС Windows недоступна/не гарантирует надёжный OS lock (сетевой диск, SMB/NFS/OneDrive) или требуется общий lease между host и Docker;
- рабочая БД уже мигрирована/будет мигрирована на PostgreSQL canonical DB по отдельному утверждённому плану;
- появляется требование единого lease для внешних/удалённых worker.

При переходе необходимо: повторно подтвердить PgBouncer direct/session policy, канонический DB/domain id, выполнить миграцию БД с backup/rollback, отключить SQLite scheduler и все старые каналы, пройти PG integration tests в CI.

---

## 5. D1–D11: закрытие по этапам

| ID | Требование | Решение для SQLite single-host | Когда закрыть | Статус сейчас |
|---|---|---|---|---|
| D1 | PgBouncer/session policy | Runtime SQLite — PgBouncer не используется; deployment guard обязан запрещать PostgreSQL/Docker scheduler; при будущем PG-переходе — прямой session/direct connection, transaction pooling запрещён | Guard/проверка режима — до S4.2; production enrollment — проверить фактическую топологию | **Не внедрено; для SQLite закрывается deployment guard** |
| D2 | Restart storm / backoff | Локальные каналы/супервизор не делают auto-restart при lease busy/UNKNOWN; `start_dev`/UI/CLI возвращают понятный отказ; Docker scheduler запрещён | Политика и проверка — до S4.2; production runbook — до enrollment | **Не подтверждено** |
| D3 | `lease_domain_id` fail-closed | `sqlite:<host_id>:<db_hash>:<lock_hash>` в lease/heartbeat/identity; mismatch/unknown → deployment_mismatch; PG domain не активен | Проект/поле и guard — до S4.1/S4.2 | **Не реализовано; поле/миграция требуют S4.1** |
| D4 | LabJob/ensure decision | LabJob `scheduler_once` → guard/lease; `ensure_scheduler_running` → guard или удалить/запретить; без прямых вызовов | До S4.2 | **Код-пути есть; не интегрированы** |
| D5 | `--once` invariant | Guard/acquire/release вокруг `--once`; `force_secondary` не обходит lease; busy/STALE/UNKNOWN отказ | До S4.2 | **Не реализовано** |
| D6 | Observability | События lease state/lost/suspected/conflict, holder/domain, watchdog saturation/orphan ACTIVE; API/логи/healthcheck | Логи/события — до S4.2; API/UI S4.4; production alert/runbook — до enrollment | **Не реализовано** |
| D7 | Zombie lock/crash runbook | SQLite OS lock снимается ОС при смерти; stale lock-файл не authority; runbook/операционная очистка после подтверждения отсутствия процесса; SQLite single-host | До production enrollment | **Только проект; ops не подтверждено** |
| D8 | TTL/staleness single source | Единая конфигурация порогов/интервалов; keeper 15s и freshness 15m не смешивать; resolver — authority; зафиксировать в config | До S4.1/S4.2 | **Не реализовано** |
| D9 | `onchain_dca` lease-bound | Проверка lease перед network/write; fail-stop без auto-retry; web async refresh отключить/привязать; тесты «нет os.replace после lease_lost» | До S4.2 (или до S4.3 side effects, но блокирует enrollment); tests до enrollment | **Подтверждённый дефект; не исправлено** |
| D10 | CI с PostgreSQL | CI `.github` сейчас без PG service/DSN; добавить PostgreSQL service job для `scheduler_safety` PG integration tests (даже при SQLite runtime) | До S4.2 merge gate; green до enrollment | **Не подтверждено; CI без PG** |
| D11 | Rollback triggers | Триггеры rollback (lease_lost/suspected storm, CONFLICT, deployment mismatch, orphan, watchdog saturation, crash loop) + owner/runbook; отработать drill | Runbook — до S4.2; drill/owner — до enrollment | **Есть проект S3.3; ops не подтверждён** |

**Дополнительные prerequisites вне D1–D11:**

- Остановить/заморозить legacy worker PID 26784 и все старые каналы только после отдельного разрешения; до этого S4-интеграция не включается; enrollment=false.
- Backup SQLite DB/WAL перед S4.1; согласовать миграцию `SchedulerLease` (аддитивная таблица) отдельным approval.
- Подтвердить отсутствие внешних scheduler-каналов (Windows Task Scheduler 0 совпадений; WSL/systemd/cron — UNKNOWN; старые скрипты/образы — операционно).
- Проверить локальность ФС для `db.sqlite3` и `memory/scheduler_lease.lock` (не SMB/NFS/OneDrive).
- Unit/integration/concurrency тесты `scheduler_safety` и CI PG job должны быть зелёными до enrollment.

---

## 6. Последовательность S4.1–S4.5 (не выполнять без отдельного разрешения)

### S4.1 — Schema/domain/config freeze

- Зафиксировать SQLite single-host mode, `lease_domain_id`, TTL/freshness config, enrollment default false.
- Подготовить проект аддитивной миграции `SchedulerLease` (поле domain_id) для SQLite; тест на временной БД; backup план.
- Deliverables: schema/migration, config keys, domain guard test plan.
- Exit: migration test on disposable SQLite + backup/rollback documented; production DB не изменена до approval.

### S4.2 — Integration into all launch channels (SQLite runtime)

- Внедрить `SchedulerGuard`/backend/keeper в `run_scheduler`, CLI, `--once`, `start_dev.ps1` (через `run_scheduler`), `spawn_worker`/`stop_worker`, `RuntimeServiceManager.start_loop`, LabJob `scheduler_once`; закрыть/запретить `ensure_scheduler_running`.
- Внедрить deployment guard SQLite single-host (запрет Docker/PG/чужого host/network FS), reservation/redeem/ownership stop, fencing/checkpoints.
- Закрыть D1–D5, D8, D10 (CI PG job), D11 runbook.
- Tests: all existing + SQLite/PG CI + concurrency/crash/connection/fencing/keeper-release/transient failures/managed worker lifecycle.
- Exit: staging/disposable validation; no production enrollment yet.

### S4.3 — Side effects & onchain_dca

- Lease-bound `onchain_dca` (или синхронный/вынесенный refresh); fencing pre-checks для DB-записей/side effects по S2.2 inventory; observability events (D6/D9).
- Tests: lease loss during refresh → no `os.replace`; no auto-retry; no background thread survives stop; side-effect guards.
- Exit: D6 partial/full and D9 closed; production enrollment still off.

### S4.4 — API consistency

- Единый effective state payload для `/api/system/services/` и `/api/signals/live/` (`state/running/active/local/external/owner/process_state/heartbeat_state/reason_code/can_*`), сохранение старых полей; `running = state == RUNNING`.
- UI capabilities/disable actions accordingly; S4 API tests and backward compatibility.
- Exit: API tests green; no manual UI state guessing.

### S4.5 — Controlled enrollment & verification

- Остановить legacy каналы только после отдельного разрешения; очистить/подтвердить heartbeat/launch; backup.
- Deployment guard в SQLite mode; enrollment=false → проверить отказ Start/legacy; затем включить enrollment оператором после checklist (D1–D11 green).
- Запустить один контролируемый цикл через разрешённый канал; проверить RUNNING/STOPPED/STALE/UNKNOWN/CONFLICT, crash/kill, connection loss, fencing, watchdog capacity, keeper/release, managed worker lifecycle.
- Exit: acceptance S4, independent review, monitoring/runbook; production enablement decision отдельно.

---

## 7. Rollback S4.1–S4.5

1. Остановить новый scheduler штатным способом (после разрешения); подтвердить `probe.lock_held=false`/OS lock free и отсутствие процессов.
2. Выключить `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE`; прекратить новые циклы.
3. Откатить код всех каналов одновременно; не допускать одновременной работы старого и нового scheduler.
4. Очистить/пометить `SchedulerLease` row, launch-файл и legacy heartbeat только после подтверждения отсутствия процессов; не удалять аддитивную таблицу без backup/approval.
5. При проблемах миграции — восстановить SQLite backup (с учётом WAL/консистентности); проверить old worker/канал и heartbeat.
6. Проверить один scheduler максимум, отсутствие Docker/PG lease-домена, отсутствие внешних каналов; при сомнении — `UNKNOWN`, ручное вмешательство.
7. Rollback triggers: `lease_lost`/suspected storm, watchdog saturation, CONFLICT, deployment_mismatch, orphan ACTIVE без восстановления, crash loop, расхождение API/effective state.

**Для варианта PostgreSQL shared** rollback дополнительно включает закрытие dedicated sessions/проверку `pg_locks`, сохранение/бэкап миграционной таблицы и возврат к прежней БД только по утверждённому backup-плану; до отдельного решения этот путь не выбирается.

---

## 8. Открытые вопросы / UNKNOWN

1. Фактический production deployment target: остаётся ли Windows+SQLite или планируется Docker/PostgreSQL. Рекомендация SQLite действует при явном сохранении текущего host-профиля и запрете Docker scheduler.
2. Внешний PgBouncer/production DB topology — UNKNOWN; для SQLite runtime не требуется, для будущего PG-перехода требуется direct/session проверка.
3. WSL/systemd/cron и внешние ОС-планировщики вне Windows Task Scheduler — UNKNOWN. Task Scheduler: 0 совпадений.
4. Активные/будущие внешние скрипты/образы за пределами repo — требуют операционного подтверждения.
5. Точное окно остановки legacy worker PID 26784; выполняется только отдельным разрешением и после backup/runbook.
6. Нужно ли сохранять Docker PostgreSQL профиль как будущую опцию; если да — D1/D10 и PG integration CI обязательны до переключения.

---

## 9. Явно вне этого документа

- Изменение кода, шаблонов, API, БД, миграций, `.env`, конфигурации, Docker/Compose, зависимостей.
- Запуск/остановка scheduler, legacy worker или других процессов.
- Включение `enrollment_complete`.
- Торговые действия, LIVE/Advisor, изменение стратегий.
- Commit/push.
