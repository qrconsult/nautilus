# Scheduler Safety — S2.1 Engineering Design (только проектирование)

**Дата:** 2026-12-25  
**Статус:** S2.1 — проектирование. Реализация S2 не разрешена и не начата.  
**Основание:** `2026-12-25-scheduler-safety-design.md` (S1) и `2026-12-25-scheduler-safety-s2-decisions.md` (решения D1–D6).  
**Границы:** только документ. Исходные спецификации, Python-код, шаблоны, API, БД, миграции, конфигурация, зависимости, scheduler и другие процессы не изменяются; тесты и миграции не запускаются; коммит не создаётся.

---

## 0. Цель S2.1

Превратить решения D1–D6 в инженерный проект для будущей изолированной реализации S2:

- границы модулей и контракты (без написания кода);
- модель данных lease/identity/heartbeat (будущие поля/таблица — не создаются сейчас);
- алгоритмы acquire/release/fail-stop и effective state;
- последовательности запуска/остановки для всех каналов;
- политика Docker/legacy/deployment guard;
- контракт API для S4 и план тестов S3;
- явные условия, при которых код S2 можно начинать.

Обозначения в документе: **новый** — предлагаемый модуль/сущность (в S2.1 не создаётся); **изменяемый (S2)** — существующий файл, который будет затронут только после утверждения.

---

## 1. Компонентная архитектура (будущая S2)

### 1.1. Предлагаемые модули

| Компонент | Ответственность | Статус |
|---|---|---|
| `apps/core/scheduler_safety/` (пакет или модуль) | Публичные контракты: состояния, identity, lease backend, process inspector, resolver, guard | новый, только проект |
| `scheduler_safety/types.py` | `SchedulerState`, `HeartbeatState`, `ProcessState`, `OwnerType`, `ReasonCode`, `SchedulerIdentity`, `LeaseHandle`, `ProcessProbe`, `EffectiveState` | новый |
| `scheduler_safety/lease.py` | `LeaseBackend` protocol; реализации `PostgresAdvisoryLease`, `SqliteFileLockLease`; discovery/lease probe | новый |
| `scheduler_safety/process.py` | `ProcessInspector` protocol; `WindowsProcessInspector`, `LinuxProcessInspector`, `DockerUnobservableInspector`; identity validation | новый |
| `scheduler_safety/state.py` | `EffectiveStateResolver`, `LegacyEvidenceDetector`, `DeploymentPolicy`, вычисление capabilities | новый |
| `scheduler_safety/guard.py` | `SchedulerGuard.acquire_start/confirm_started/verify_cycle/release`, `ManagedStopGuard` | новый |
| `scheduler_safety/heartbeat.py` | Расширение записи heartbeat identity-полями, lease keeper heartbeat renewal, проверка fencing | новый, точки вызова — будущие |
| `apps/core/runtime_manager.py` | Интеграция local loop: start/stop через guard, lease keeper и состояние | изменяемый (S2) |
| `apps/core/scheduler_worker.py` | Интеграция `spawn_worker`/`stop_worker`: identity/token, lease preflight, ownership stop | изменяемый (S2) |
| `apps/market_data/management/commands/run_scheduler.py` | Единая точка acquire lease для worker/CLI/start_dev/Docker; startup guard legacy; release в finally | изменяемый (S2) |
| `apps/market_data/tasks.py` | Heartbeat пишется с `instance_id`, `process_started_at`, `source`, `owner`, `fencing_token`; без изменения интервала | изменяемый (S2) |
| `apps/core/build_info.py` | `build_details`/identity metadata (если нужно) | возможно изменяемый (S2) |
| `apps/execution/mvp_views.py`, `apps/execution/views.py` | GET effective state и POST guard/409; API S4 отдельно | изменяемый (S4/S2) |
| `templates/dashboard.html`, `templates/signals_desk.html`, `static/js/...` | Отображение state/capabilities; кнопки только по capabilities | S5, не в S2.1 |
| `scripts/start_dev.ps1`, `docker-compose.yml` | Не должны обходить guard; проверка deployment/profile; конкретные правки — только S2 после согласования | изменяемый (S2) |

### 1.2. Ключевой принцип

**Все** пути запуска вызывают один и тот же `SchedulerGuard.acquire_start(...)` до первого цикла; все пути остановки проверяют ownership через один и тот же `ManagedStopGuard`/local guard. Ни один путь не должен использовать отдельную эвристику `external_scheduler_active()` как разрешение или запрет запуска.

---

## 2. Модель данных и identity (проект; миграции не создаются)

### 2.1. `SchedulerIdentity` (контракт)

| Поле | Тип | Обязательность | Описание |
|---|---|---|---|
| `instance_id` | UUID string | обязательна для new instance | Уникальный идентификатор запуска, не переиспользуется; для managed worker передаётся launcher→child заранее |
| `fencing_token` | int64 (монотонный) | выдаётся lease backend | Увеличивается при каждом успешном acquire; отвергает stale-side-effects |
| `source` | enum `local`/`worker`/`docker`/`in_app` | обязательна | Источник запуска (совместим с существующим `NAUTILUS_SCHEDULER_SOURCE`) |
| `owner` | enum `local`/`managed_worker`/`external_worker`/`docker` | обязательна для new instance | Ownership-класс |
| `pid` | int | обязателен для local/worker; `null` для docker | OS PID процесса |
| `process_started_at` | UTC timestamp | обязателен для local/worker; `null` для docker | **OS creation time** данного PID, не Python `started_at` |
| `host_id` | string | рекомендуется | Идентификатор host/boot/kernel (исключить совпадение PID между машинами/namespaces) |
| `lease_backend` | enum `postgres_advisory`/`sqlite_filelock` | обязательна | Каким lease владеет экземпляр |
| `git_commit` | string | опционально | существующее поле `build_details` |
| `started_at` | UTC timestamp | обязательно | Время старта экземпляра (для наблюдаемости) |

### 2.2. Будущая lease-строка `SchedulerLease` (проект; создание таблицы и миграция — отдельно в S2)

| Поле | Тип | Описание |
|---|---|---|
| `key` | string PK / unique | singleton, например `market_data_scheduler` |
| `owner_instance_id` | UUID | текущий/последний владелец |
| `fencing_token` | bigint | монотонно растёт; никогда не уменьшается |
| `source` / `owner` | string | классификация владельца |
| `pid` | int nullable | PID (null для docker) |
| `process_started_at` | timestamp nullable | OS identity процесса |
| `host_id` | string nullable | host/boot |
| `lease_backend` | string | `postgres_advisory` / `sqlite_filelock` |
| `status` | enum `ACTIVE`/`RELEASED`/`EXPIRED` | состояние записи; `ACTIVE` не означает сам по себе живой lease — authority зависит от backend probe |
| `acquired_at` | timestamp | время acquire |
| `heartbeat_at` | timestamp | последнее продление lease keeper (наблюдаемость) |
| `released_at` | timestamp nullable | время штатного release |

Ограничения проектирования:

- `fencing_token` выдаётся атомарно при acquire (под тем же критическим сечением, что и session lock/OS lock). Для PostgreSQL можно использовать `UPDATE ... RETURNING` под транзакцией после session lock; для SQLite — транзакцию с `BEGIN IMMEDIATE`/lock.
- Строка lease является **наблюдаемой/фенсинговой**, но взаимное исключение в PostgreSQL обеспечивает session advisory lock; в SQLite — OS file lock. Нельзя разрешать acquire только по `expires_at` lease-строки без проверки соответствующего authority.
- История предыдущих владельцев не обязательна для MVP S2, но `fencing_token` должен монотонно расти (можно отдельный sequence/counter в строке). Старые записи должны быть перезаписываемы под lock; аудит можно логировать.

### 2.3. Расширение `SystemHeartbeat.details` (JSON, без изменения модели/миграции)

В существующий JSON добавляются поля (сохраняя старые):

- `instance_id`, `process_started_at`, `source`, `owner`, `fencing_token`, `lease_backend`, `host_id`, `state` (`running`/`ok`/`stopped`/`error`).

Интервал записи heartbeat не меняется (15-минутный порог и текущий цикл записи остаются как есть). Lease keeper может вести отдельный `heartbeat_at` lease-строки чаще, но это не heartbeat задачи scheduler и не меняет бизнес-цикл.

### 2.4. Расширение `memory/scheduler_worker.json` (managed worker)

Проект:

- launcher заранее генерирует `instance_id` и `fencing_token`/`spawn_token`;
- launch-файл: `pid`, `launcher_pid`, `started_at`, `instance_id`, `process_started_at` (заполняет/уточняет child после старта), `source='worker'`, `owner='managed_worker'`;
- child `run_scheduler` получает `instance_id`/token через env/launch-файл, проверяет его, захватывает lease, затем обновляет launch-файл своим `pid`/`process_started_at` (аналогично существующему `register_worker_pid`, но с identity);
- если child не смог подтвердить identity/lease — выходит с ошибкой, не выполняя цикл; launcher/guard помечает UNKNOWN/cleanup.

### 2.5. Process identity handshake

1. Launcher (managed worker) генерирует `instance_id` (UUID) и передаёт child через env (`NAUTILUS_SCHEDULER_INSTANCE_ID`) и launch-файл.
2. Child при старте читает `instance_id`, получает свой OS `process_started_at` и `pid`, проверяет, что `instance_id` соответствует launch-файлу; записывает identity в lease/launch.
3. Для manual CLI/start_dev/Docker `instance_id` генерируется самим запускаемым процессом (нет launcher-файла); owner=`external_worker`/`docker`.
4. Local in-process loop генерирует `instance_id` в web-процессе; owner=`local`; `process_started_at` — creation time веб-процесса; PID веб-процесса.
5. Проверка identity всегда использует `pid + process_started_at (+ instance_id)`, а не только PID.

---

## 3. D6 — ProcessInspector: проектный контракт

### 3.1. Интерфейс (сигнатуры, не реализация)

```text
probe(pid: int, expected_started_at: datetime | None, expected_instance_id: str | None) -> ProcessProbe
ProcessProbe:
  state: ProcessState(ALIVE|DEAD|UNKNOWN|N/A)
  reason_code: str
  observed_pid: int | None
  observed_started_at: datetime | None
  probe_ms: int
```

`ProcessInspector` implementations:

- `WindowsProcessInspector` — WinAPI `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetProcessTimes`/`GetExitCodeProcess` через stdlib/ctypes (предпочтительно) без обязательного парсинга `tasklist`.
- `LinuxProcessInspector` — `/proc/<pid>/stat` (starttime field), `/proc/<pid>` + `os.kill(pid,0)`/`ProcessLookupError`, `boot_id`; permission handling.
- `DockerUnobservableInspector` — всегда `N/A` с reason `docker_process_unobservable` (policy D3).

### 3.2. Таблица результата

| Условие OS | Результат | Комментарий |
|---|---|---|
| Process найден, creation time совпал с `expected_started_at` (в допуске) | `ALIVE` | identity подтверждена |
| Process найден, но creation time/instance не совпал | `DEAD` (`identity_mismatch`) | PID reuse: старый экземпляр мёртв, новый чужой процесс не трогать |
| Process не найден (ENOENT/ERROR_INVALID_PARAMETER/нет PID) | `DEAD` (`no_such_process`) | только если OS-вызов успешно отработал |
| Permission denied (`EACCES`, `ERROR_ACCESS_DENIED`) | `UNKNOWN` (`permission_denied`) | не DEAD |
| Timeout пробы/WinAPI error/OSError | `UNKNOWN` (`timeout`/`os_error`) | не DEAD |
| `tasklist`/системное средство недоступно, returncode != 0, пустой или локализованный нечитаемый вывод | `UNKNOWN` (`tool_unavailable`/`parse_error`) | fallback не должен давать DEAD |
| Zombie/`Z` state | `DEAD` (reason `zombie`) | не активный scheduler; не убивать |
| Docker/PID namespace | `N/A` | policy D3 |
| Нет `process_started_at`/identity для проверки | `UNKNOWN` (`identity_unverified`) | нельзя ALIVE; для legacy старт блокируется |

Ограничение времени: один вызов `probe` ≤ 2 сек (значение фиксируется в S2; если toolkit вызов не может быть ограничен — выполнять в изолированном вызове/таймауте и возвращать UNKNOWN). Повторные probe в одном запросе к API кэшируются на время запроса, чтобы не делать N×timeout.

Допуск сравнения creation time: точное значение — решение S2 (рекомендуется фиксировать в одном месте конфигурации, например ±2 сек, с учётом разрешения ОС; не сравнивать с Python `started_at`).

---

## 4. D1 — LeaseBackend: проектный контракт и алгоритмы

### 4.1. Интерфейс

```text
class LeaseBackend:
  acquire(identity: SchedulerIdentity, *, fencing_required=True) -> LeaseHandle | LeaseError
  confirm(handle) -> bool
  release(handle) -> None
  probe() -> LeaseProbe        # безопасное чтение состояния без захвата
  touch(handle) -> None        # обновление heartbeat_at/наблюдаемости, не TTL-освобождение
  check_fencing(token, identity) -> bool
```

`LeaseProbe`:

- `authority_available: bool` (удалось ли достоверно проверить backend; false → UNKNOWN);
- `lock_held: bool` (сессия/OS lock удерживается);
- `owner_record: LeaseRecord | None`;
- `backend_kind: postgres_advisory | sqlite_filelock`;
- `reason_code`.

`LeaseHandle` содержит identity, fencing token, backend-specific handle (отдельное соединение/файловый дескриптор), `lease_keeper` event/status. Закрытие handle освобождает authority.

### 4.2. PostgreSQL backend (recommended primary)

**Инвариант:** пока live scheduler владеет PostgreSQL session advisory lock на выделенном долгоживущем соединении, ни один другой scheduler (web worker/local loop/worker/docker/host) не может получить тот же lock. Lease-строка и fencing token — обязательный слой наблюдаемости/защиты от stale side effects.

**Acquire sequence (проект):**

1. Открыть **отдельное** psycopg3 соединение (не брать соединение Django request/pool; не использовать PgBouncer transaction pooling; задать connect/read timeout; TCP keepalive).
2. Вычислить namespaced advisory key по имени/БД (`market_data_scheduler` + database identity), исключающий коллизии.
3. Выполнить `SELECT pg_try_advisory_lock(:key)` в autocommit/отдельной сессии:
   - `false` → lease занят, вернуть `LeaseError(already_held)`, соединение закрыть;
   - ошибка/таймаут → `LeaseError(probe_failed)` / UNKNOWN, старт запрещён.
4. В транзакции обновить `SchedulerLease`: `fencing_token = old + 1`, владелец/identity/source/owner/pid/started_at/host, `status='ACTIVE'`, `acquired_at=now`, `heartbeat_at=now`; зафиксировать. Ошибка записи → освободить advisory lock (`pg_advisory_unlock`) и вернуть ошибку.
5. Запустить `lease_keeper` (отдельный тонкий поток/цикл на этом же dedicated connection или контролируемом connection): периодически выполнять лёгкий `SELECT 1`/`UPDATE SchedulerLease.heartbeat_at` (не освобождать lock по TTL); при ошибке связи/потере соединения выставить `lease_lost` и fail-stop scheduler.
6. Вернуть `LeaseHandle`.

**Release:** выполнить `UPDATE status='RELEASED', released_at=now`, затем `pg_advisory_unlock(key)` и закрыть dedicated connection; при ошибке освобождения — закрыть соединение (PostgreSQL освободит session lock).

**Fail-stop при потере соединения/partition:**

- `lease_keeper` при ошибке/потере соединения немедленно выставляет `lease_lost`/`revoked`; scheduler thread не запускает новый цикл и не выполняет новые side effects.
- Внутри текущего цикла проверка `lease_guard` перед критическими записями/побочными действиями (Telegram и т.п.); при `lease_lost` — остановка/отказ от side effect.
- Перед закрытием/перезапуском соединение не «притворяется» живым; `probe()` при недоступности backend возвращает `authority_available=false` → effective state UNKNOWN; Start запрещён.
- После потери session lock старый процесс не имеет права продолжать; новый может захватить lock только после того, как PostgreSQL освободил старую сессию (TCP timeout/закрытие). `fencing_token` гарантирует, что старые записи с прежним token будут отвергнуты/не применены.

**Crash:** ОС/сеть закрывает соединение → PostgreSQL сам снимает session lock; lease-строка остаётся `ACTIVE` до следующего acquire/reaper. `probe()` видит `lock_held=false`, но при наличии старой `ACTIVE` записи без подтверждения освобождения состояния должно быть UNKNOWN до reaper/нового acquire; после успешного нового acquire (fencing+1) старый token недействителен.

**Connection loss / network partition matrix (проект):**

| Ситуация | PostgreSQL session lock | Lease keeper | Effective state / действия |
|---|---|---|---|
| Процесс убит | соединение закрыто → lock свободен | — | `lock_held=false`; после подтверждённого absence/очистки/нового acquire → STOPPED/новый STARTING; без авто-рестарта |
| DB разорвала соединение | lock освобождён | `lease_lost` | старый процесс fail-stop; state UNKNOWN/STALE до нового подтверждения; Start через новый acquire |
| Сетевой partition (old жив, связь с PG потеряна) | PG удерживает lock до TCP timeout, затем освобождает | `lease_lost` | старый не делает side effects; новый acquire ждёт освобождения lock; UNKNOWN/STALE в окне |
| PG недоступна новому | lock probe error | — | `authority_available=false` → UNKNOWN; Start запрещён |
| `pg_terminate_backend(old)` | lock освобождён | `lease_lost` | старый fail-stop; новый acquire возможен; fencing отвергает старые записи |

**Ограничения:** dedicated connection (не Django request connection; `CONN_MAX_AGE` не управляет им); запрет transaction pooling; key namespacing; `pg_advisory_unlock`/session close semantics; следить за `pg_locks` probe permissions (если нет прав — UNKNOWN, не STOPPED).

### 4.3. SQLite backend (single host/kernel only)

**Инвариант:** lifetime OS lock файла `memory/scheduler_lease.lock` (или согласованный filename), открытого эксклюзивно и удерживаемого на уровне ОС; дополнительно in-process singleton mutex для local loop. SQLite-таблица/строка lease используется только для identity/fencing/наблюдаемости, не как замена OS lock.

**Acquire sequence:**

1. Открыть lock-файл и захватить эксклюзивный OS lock без ожидания (Win: `msvcrt.locking`/LockFileEx; POSIX: `flock`/`fcntl`), не закрывая дескриптор до finish.
2. Проверить/создать in-process singleton (`RuntimeServiceManager` lock) — защита от двух local loop в одном process.
3. В SQLite транзакции (`BEGIN IMMEDIATE`) обновить lease-строку: fencing_token+1, identity, `status=ACTIVE`, `heartbeat_at`.
4. Записать identity в heartbeat/launch (как применимо). Вернуть handle с открытым fd.
5. **Release:** пометить `RELEASED`, освободить OS lock/закрыть fd, снять in-process singleton.

**Crash:** ОС закрывает fd → lock автоматически освобождается; lease-строка может остаться ACTIVE, но `probe()` проверяет OS lock (попытка/состояние без разрушения) и видит его свободным. Stale содержимое файла не считается lock; только удерживаемый OS lock.

**Ограничения:** только один host/kernel и локальная ФС; **не** NFS/SMB/shared volume; Docker scheduler с SQLite запрещён. `flock`/POSIX fcntl per-process semantics требует in-process mutex для local loop; на Windows — проверять поведение same-process fd в S3. Атомарность — kernel lock; SQLite busy_timeout остаётся.

### 4.4. Deployment guard / backend selection

- `DB_ENGINE=postgres` → разрешён только `PostgresAdvisoryLease` (lease backend `postgres_advisory`).
- `DB_ENGINE=sqlite` → разрешён только `SqliteFileLockLease` с ограничением single-host/kernel; `source=docker` при SQLite → отказ запуска/UNKNOWN (`deployment_mismatch`).
- Неизвестный/несоответствующий backend (например, host SQLite + Docker Postgres) не объединяются; deployment guard/конфигурация должны явно запрещать одновременный scheduler в разных lease-доменах. Если backend/режим не определён → старт запрещён, state UNKNOWN.
- Новая конфигурационная опция (название утвердить в S2): например, `NAUTILUS_SCHEDULER_LEASE_MODE=auto|postgres|sqlite` + проверка `NAUTILUS_SCHEDULER_SOURCE`; менять конфиги сейчас запрещено.
- `start_dev.ps1`/CLI/Docker должны запускать `run_scheduler`, который сам захватывает lease; обходной запуск без lease запрещён. Для Docker `NAUTILUS_SCHEDULER_SOURCE=docker` обязателен PostgreSQL/общая БД.

### 4.5. Fencing usage

- `fencing_token` хранится в lease/handle/heartbeat.
- Перед стартом каждого цикла и перед побочными действиями/критическими записями scheduler вызывает `guard.verify_cycle(handle)` → проверка `lease_keeper`/session/authority и актуальности token. При `False` — fail-stop, цикл не начинается/не продолжается.
- В БД-транзакциях, меняющих состояние, связанное с scheduler, по возможности проверять актуальность token в той же транзакции (конкретный набор таблиц/запросов фиксируется S2); как минимум heartbeat/lease запись и запуск/завершение цикла должны быть fenced.
- Старый token после нового acquire не должен позволять запись/изменение lease/heartbeat; попытка → `fencing_rejected`, fail-stop.

---

## 5. Effective State Resolver (алгоритм)

### 5.1. Входы snapshot

1. Heartbeat: существование, `last_seen`, возраст, source/pid/identity/fencing; классификация `FRESH/STALE/MISSING/INVALID`.
2. Lease probe: `authority_available`, `lock_held`, `owner_record`, backend.
3. Local instance registry (shared lease/lease row; не только in-memory `_state`).
4. Process probe для идентифицированного процесса: `ALIVE/DEAD/UNKNOWN/N/A`.
5. Legacy evidence (heartbeat без lease, launch-файл, старый PID) и `enrollment_complete` (все каналы enrolled).
6. Deployment policy result (Docker/SQLite/Postgres/mismatch).

### 5.2. Алгоритм (проект, порядок важен)

```text
resolve(snapshot):
  1. if deployment_policy.mismatch or not lease_probe.authority_available:
         return UNKNOWN(reason=deployment_mismatch/lease_probe_failed)
  2. detect conflicts:
        local_owners = count(active local instance/lease)
        external_owners = count(active external/docker lease/instance)
        if multiple distinct active owners or local+external:
             return CONFLICT(reason=...)
  3. if not enrollment_complete or legacy_evidence present:
        if legacy_evidence and heartbeat_state == STALE and process_state == ALIVE:
             return STALE(reason=legacy_no_lease)
        return UNKNOWN(reason=legacy_no_lease/enrollment_incomplete)
  4. if lease_probe.lock_held and owner_record exists:
        evaluate owner heartbeat/process:
          - owner heartbeat FRESH and process ALIVE, or docker policy FRESH+N/A:
                return RUNNING(owner=...)
          - heartbeat STALE and process ALIVE (or docker STALE):
                return STALE(owner=...)
          - heartbeat FRESH and process DEAD/UNKNOWN:
                return UNKNOWN(reason=heartbeat_process_mismatch/pid_unknown)
          - heartbeat MISSING and process ALIVE:
                return UNKNOWN(reason=heartbeat_missing_process_alive)
          - process UNKNOWN:
                return UNKNOWN(reason=pid_unknown)
          - heartbeat STALE and process DEAD:
                return UNKNOWN(reason=heartbeat_process_contradiction)  # до cleanup/reaper
          - heartbeat MISSING and process DEAD and all enrolled/no legacy:
                # lease lock held but no heartbeat while process dead -> unclear; UNKNOWN until release/reap
                return UNKNOWN(reason=lease_owner_unconfirmed)
  5. if not lease_probe.lock_held:
        if local in-app running owned by current shared lease/lock (SQLite/Postgres): handled in 4 via owner_record
        if heartbeat_state == MISSING and owner_record absent/none and no legacy and no active owner:
             return STOPPED(reason=clean)
        if heartbeat_state == STALE and process_state == DEAD and owner_record released/absent and all enrolled/no legacy:
             return STOPPED(reason=clean_after_crash)
        if owner_record ACTIVE but lock not held:
             return UNKNOWN(reason=lease_record_orphaned)  # reaper/cleanup needed; no false STOPPED
        if heartbeat_state == FRESH:
             return UNKNOWN(reason=fresh_heartbeat_without_lease)
        return UNKNOWN(reason=...)
  7. else -> UNKNOWN
```

Уточнение к шагу 4/5: для PostgreSQL `lock_held` определяется session lock; `owner_record` без удерживаемого session lock — orphan/старый; состояние UNKNOWN до reaper/cleanup, не STOPPED без подтверждения. Для SQLite `lock_held` = OS lock удерживается; `owner_record` ACTIVE без OS lock — orphan → UNKNOWN, пока не выполнен cleanup по правилам S2.

### 5.3. Capabilities (вычисляются только resolver)

- `can_start = (state == STOPPED) and enrollment_complete and lease_probe.authority_available and not legacy_evidence and not deployment_mismatch`
- `can_stop_local = (owner == local) and local_instance_owned_by_caller and state in (RUNNING, STALE)` (конкретная проверка local owner в guard)
- `can_stop_managed = (owner == managed_worker) and identity_proven and process_state == ALIVE and state in (RUNNING, STALE)`; для `STALE + ALIVE` это ручная capability (требует confirm на UI/API), для `UNKNOWN/CONFLICT` — false.
- `can_stop_docker` не предоставляется (Docker только внешний оператор).

### 5.4. Resolver не имеет права

- запускать/останавливать процессы;
- изменять lease/assessment;
- использовать `external_scheduler_active()` как замену snapshot;
- скрывать UNKNOWN/STALE как STOPPED;
- выполнять DNS/сетевые вызовы вне probe backend (probe инкапсулирует таймауты).

---

## 6. Launch/Stop последовательности (проект)

### 6.1. Local in-process start (`RuntimeServiceManager.start_loop('scheduler')`)

1. Под in-process lock проверить `_state['scheduler']['running']`; если уже running — вернуть текущий статус (идемпотентность; не создавать второй поток).
2. `SchedulerGuard.acquire_start(kind='local', source='in_app', owner='local', interval_min=...)`:
   - snapshot + resolve; `can_start` обязателен, иначе `LeaseError/StartRejected(reason)` (API 409; без изменения существующего контракта HTTP);
   - acquire lease backend (Postgres session lock + lease row/fencing; SQLite OS lock + lease row);
   - confirm under lock/short recheck; при неуспехе release и отказ.
3. Создать/запустить поток scheduler; установить `_state` running/last_status; зарегистрировать local identity в lease/heartbeat (без изменения heartbeat interval).
4. В цикле: перед выполнением цикла `verify_cycle(handle)`; при `lease_lost` — остановить цикл/поток, не выполнять side effects, выставить state UNKNOWN/STALE согласно resolver; поток завершается.
5. `stop_loop('scheduler')`: только если local owner/лейс принадлежит этому процессу; остановить thread event, дождаться завершения, release lease (SQLite OS lock/PG unlock + row RELEASED); если state CONFLICT/UNKNOWN — не маскировать другие владельцы, вернуть соответствующий статус.

### 6.2. `spawn_worker()` (managed external worker)

1. Под существующей `_launch_lock` и новым guard:
   - проверить `can_start`/resolve; наличие legacy/leave/active external → `SchedulerWorkerError('already active'/reason)` (API 409).
   - проверить launch-файл (свежий/старый), heartbeat/lease.
2. Сгенерировать `instance_id` (UUID), `spawn_token`; подготовить launch-файл с token/owner/source/launcher_pid/started_at (до/после Popen race — под lock).
3. Запустить `Popen([python, manage.py, run_scheduler], env={NAUTILUS_SCHEDULER_SOURCE: worker, NAUTILUS_SCHEDULER_INSTANCE_ID: instance_id, ...})`; записать launch-файл с launcher PID; child при старте получает свой реальный PID/creation time, проверяет token, захватывает lease; если не может — выходит без цикла.
4. Ответ API — существующий `{ok, pid, status:'starting'}`; effective state до первого heartbeat/lease confirmation = UNKNOWN/STARTING (резолвер не должен называть RUNNING до подтверждения).
5. Повторный `spawn_worker` до подтверждения: launch-файл/lease/guard блокируют (уже active/lease held); после падения child без heartbeat lease освобождён/cleanup; без авто-рестарта.

### 6.3. CLI / `start_dev.ps1` / Docker (`manage.py run_scheduler`)

1. `Command.handle` до создания APScheduler/выполнения `--once`:
   - определить source (env `NAUTILUS_SCHEDULER_SOURCE`, для docker обязан быть `docker`);
   - определить/валидировать lease backend по deployment policy (Docker/SQLite mismatch → отказ с сообщением и exit non-zero);
   - `SchedulerGuard.acquire_start(kind='external'/'docker', source=..., owner=external_worker/docker, ...)`: проверить legacy evidence и can_start (если enrollment gate не пройден → отказ; не выполнять цикл);
   - при успехе — запустить APScheduler/`once`, в `finally` release lease.
2. `start_dev.ps1` и Docker Compose не должны запускать scheduler в обход `run_scheduler`; скрипт может предварительно проверять exit code/выводить понятную ошибку. Конкретные правки скрипта/Docker — S2 после согласования; в S2.1 только требование.
3. `run_scheduler --once` тоже обязан захватывать lease; проверка legacy/effective state до выполнения одного цикла.

### 6.4. Managed worker stop (`stop_worker`)

1. Прочитать launch-файл и lease/heartbeat; проверить `owner=managed_worker`, `source=worker`, `instance_id`/`pid`/`process_started_at` совпадают в launch, lease и heartbeat.
2. `ProcessProbe`:
   - `UNKNOWN` → отказ (409/ошибка), kill не вызывать;
   - `DEAD` или identity mismatch → не kill; только cleanup после подтверждения отсутствия других владельцев/lease; API сообщает, что процесс уже отсутствует/нужна очистка;
   - `ALIVE` + identity proven:
     - state RUNNING → штатная managed stop (существующая семантика, с подтверждением UI);
     - state STALE → разрешена только явная ручная операция с confirm; backend проверяет capability; иначе отказ;
     - state UNKNOWN/CONFLICT → отказ.
3. Выполнить завершение только проверенного PID/identity (существующий `_terminate_pid`/аналог; без kill по PID only).
4. После завершения проверить `ProcessProbe=DEAD`; release lease/стоп-маркер/очистка launch-файла; если проверка не подтвердилась — state UNKNOWN/CONFLICT, ошибка оператору, без автоматического повтора kill.

### 6.5. Local stop

- Только local owner/владелец локального потока; проверить, что lease принадлежит этому local instance; остановить event/thread; release lease; не затрагивать external/docker и не пытаться остановить чужой процесс.
- При CONFLICT/UNKNOWN — не маскировать конфликт, вернуть отказ/предупреждение; не отправлять сигналы внешнему процессу.

---

## 7. Legacy evidence detector и enrollment gate (проект)

### 7.1. Признаки legacy/непривязанного процесса

`LegacyEvidenceDetector.collect()` возвращает список evidence:

- heartbeat `market_data_scheduler` существует (любой age/state/source), но lease-строка отсутствует или `instance_id`/`fencing_token` не соответствуют текущему enrolled lease;
- `memory/scheduler_worker.json` существует (в т.ч. просроченный/битый) без валидного matching lease/identity;
- PID из heartbeat/launch, для которого `ProcessProbe` = `ALIVE` или `UNKNOWN` при отсутствии lease identity (fail-closed: UNKNOWN также блокирует STOPPED/Start);
- launch-файл со старым `started_at`/launcher_pid, не совпадающий с новым запуском.

**Правило:** наличие любого legacy evidence → resolver возвращает `UNKNOWN` или `STALE` (`legacy_no_lease`), `can_start=false`; UI/stop guard не убивает legacy. `STOPPED` недостижим, пока evidence не снято подтверждённой остановкой/очисткой и `enrollment_complete=true`.

### 7.2. `enrollment_complete`

- Явный признак deployment/конфигурации (новая настройка, имя утвердить в S2), выставляемый только после того, как все launch-каналы обновлены до lease-aware guard (local loop, `spawn_worker`, `start_dev.ps1`, ручной CLI, Docker scheduler).
- До `enrollment_complete=true`: resolver всегда `UNKNOWN`/`STALE` при legacy/отсутствии подтверждения, **никогда STOPPED**; Start запрещён (fail-closed). Это согласуется с §4.4 Safety Design и устраняет противоречие §4.3/§4.4.
- Проверка `enrollment_complete` должна быть видна в API `reason_code=enrollment_incomplete`; это эксплуатационный gate, а не бизнес-настройка scheduler.

### 7.3. Процедура rollout (детализация для S2/S5)

1. Оператор останавливает legacy scheduler (все каналы) штатно вне приложения, очищает/помечает heartbeat/launch.
2. Развёртывается lease-aware код во всех каналах; `enrollment_complete=false` на время окна (Start новых scheduler запрещён; существующий legacy не убивается).
3. Проверяется, что `start_dev.ps1`/CLI/Docker вызывают guard; старые версии команд/образов недоступны.
4. Оператор подтверждает отсутствие legacy-процессов; выставляется `enrollment_complete=true` (или эквивалент deployment policy).
5. После этого `STOPPED` от lease probe/clean состояния впервые считается достоверным; явный Start разрешён.

---

## 8. D3 — Docker policy engineering details

1. `docker-compose` scheduler (`NAUTILUS_SCHEDULER_SOURCE=docker`) использует PostgreSQL (`DB_ENGINE=postgres`) и `PostgresAdvisoryLease`; SQLite/OS-filelock backend запрещён (startup guard отказ/exit).
2. `DockerUnobservableInspector` возвращает `N/A`; resolver трактует `process_state=N/A`:
   - `heartbeat FRESH` + `lease lock held/owner confirmed` → RUNNING;
   - `heartbeat STALE` → STALE;
   - `heartbeat MISSING`/lease not confirmed → UNKNOWN;
   - STOPPED только после освобождения session lock + отсутствия owner/legacy и политики очистки.
3. `stop_worker`/local `stop` не выполняют kill Docker; API/UI capability `can_stop_* = false`; Docker управляется только `docker stop`/оркестратором.
4. Host Windows + Docker одновременно:
   - если оба используют одну canonical PostgreSQL DB → один session advisory lock, только один владелец; проигравший получает `already active`/UNKNOWN и не запускается;
   - если host использует SQLite/другую БД → это разные lease-домены; deployment guard/конфигурация должны запрещать одновременный scheduler; до запрета состояние должно быть UNKNOWN/отказ.
5. Docker healthcheck/readiness (future S2/S5) должен проверять effective state/lease, а не только PID/порт контейнера; `restart: unless-stopped` учитывать как внешний restart, не как auto-restart приложения: новый instance_id и lease acquire после освобождения старого session lock.

---

## 9. D5 — API contract: инженерная конкретизация (для S4; сейчас не менять API)

### 9.1. Единый serializer

Новый helper (S4) формирует `scheduler` payload из одного `EffectiveState` + lease/identity; оба endpoint используют один источник. Никаких расчётов `running`/`active` в шаблонах/UI.

### 9.2. Поля и семантика

| Поле | Тип | Семантика |
|---|---|---|
| `state` | string | RUNNING / STOPPED / STALE / UNKNOWN / CONFLICT |
| `running` | bool | `state == RUNNING` |
| `active` | bool | `state in (RUNNING, STALE, CONFLICT)` |
| `local` | bool | есть local-владелец/активный local instance |
| `external` | bool | есть external/docker-владелец |
| `owner` | string/null | `local`/`managed_worker`/`external_worker`/`docker`/`none` |
| `process_state` | string | ALIVE / DEAD / UNKNOWN / N/A |
| `heartbeat_state` | string | FRESH / STALE / MISSING |
| `heartbeat_age_seconds` | number/null | возраст heartbeat |
| `reason_code` | string/null | причина состояния (см. enum) |
| `can_start` | bool | можно явно запустить (только STOPPED + enrollment+probe ok) |
| `can_stop_local` | bool | разрешён local stop |
| `can_stop_managed` | bool | разрешён ручной managed stop (ownership/identity/ALIVE; STALE+ALIVE — manual) |

`reason_code` (минимальный набор): `clean`, `legacy_no_lease`, `enrollment_incomplete`, `lease_probe_failed`, `heartbeat_stale`, `pid_unknown`, `heartbeat_process_mismatch`, `heartbeat_missing_process_alive`, `conflict_local_external`, `conflict_multiple_owners`, `docker_unobservable`, `deployment_mismatch`, `lease_record_orphaned`.

### 9.3. Совместимость

- `/api/system/services/`: сохраняются все текущие ключи; `scheduler` получает новые поля; `scheduler.running` становится `state == RUNNING` (изменение смысла из local-only → confirmed RUNNING; это согласовано S2 decisions; `local` сохраняет старую информацию о локальном владельце). `scheduler.active` — `state in (RUNNING, STALE, CONFLICT)`. `scheduler_heartbeat` сохраняет `last_seen`, `age_minutes`, `source`, `snapshots_*`; добавляет `state`, `heartbeat_state`, `process_state`; legacy `fresh`/`process_alive`/`authoritative` остаются deprecated-алиасами (mapping фиксирует S4).
- `/api/signals/live/`: `scheduler` сохраняет `running`, `external`, `interval_min`, `last_heartbeat_display`, `snapshots_*`; добавляет `state`, `active`, `local`, `owner`, `process_state`, `heartbeat_state`, `heartbeat_age_seconds`, `reason_code`, `can_start`, `can_stop_local`, `can_stop_managed`. `running` = `state == RUNNING`, `external` = наличие external/docker-владельца.
- POST `/api/system/services/`: существующие коды/поля сохраняются; guard возвращает 409 с причиной (как сейчас `already active`/ошибка) для запрещённых Start/Stop. Никаких новых endpoint; методы/payload не ломать; новые capabilities только в GET.
- S4 обязан покрыть contract-тестами наличие старых ключей, значения новых полей для всех 5 состояний и согласованность обоих endpoint.

---

## 10. Матрица отказов и поведения системы (проект S2)

| Сценарий | Lease probe / resolver | Запуск | Остановка | Примечание |
|---|---|---|---|---|
| Local RUNNING | lock held, owner local, FRESH+ALIVE | запрещён | только local владелец | in-process и shared lease согласованы |
| External worker RUNNING | lock held, owner managed/external, FRESH+ALIVE | запрещён | managed only с ownership; external — нет | запуск `start_worker` заблокирован |
| External/Docker STALE + ALIVE/N/A | lock held, STALE | запрещён | managed STALE+ALIVE — manual confirm; Docker — нет | Start не запускает второй |
| Fresh heartbeat + DEAD process | lock/lease maybe; resolver UNKNOWN | запрещён | нет kill; cleanup only | не RUNNING/STOPPED |
| Fresh heartbeat + UNKNOWN PID | UNKNOWN | запрещён | запрещена | fail-closed |
| No heartbeat + lease free + enrolled + no legacy | STOPPED | явный Start разрешён | cleanup | только steady state |
| No heartbeat + legacy evidence/неполный enrollment | UNKNOWN/STALE `legacy_no_lease` | запрещён | UI не убивает legacy | §4.4 gate |
| Lease probe error/timeout/deployment mismatch | UNKNOWN | запрещён | запрещена | не STOPPED |
| Two owners/local+external | CONFLICT | запрещён | авто-остановка запрещена; ручное решение | без выбора «победителя» |
| PG connection lost / network partition | lease keeper `lease_lost`; UNKNOWN/STALE | запрещён до нового acquire | старый fail-stop, без нового цикла | fencing token отвергает stale |
| DB unavailable | authority_available=false → UNKNOWN | запрещён | запрещена | API не 500, state UNKNOWN |
| PID reuse/identity mismatch | process DEAD/identity mismatch; UNKNOWN/cleanup | только после resolver | kill чужого запрещён | ownership по instance/start time |
| Docker SQLite/mixed separate DB | deployment mismatch → UNKNOWN/отказ | запрещён | Docker не трогать | deployment guard |
| Legacy worker stale/launch/PID | UNKNOWN/STALE `legacy_no_lease` | запрещён | нет через UI | только оператор |
| Worker crash (lease-aware, enrolled) | lock released; heartbeat stale, process DEAD; no legacy → STOPPED | явный Start после STOPPED | cleanup | без авто-рестарта; §4.4 приоритет |
| Worker crash (legacy/неполный enrollment) | legacy evidence/UNKNOWN | запрещён | нет | §4.3 не применяется до gate |
| Local thread crash / web process death | OS lock released; lease record orphan → UNKNOWN until cleanup/acquire | после подтверждения | cleanup | in-process state не authority |
| Multiple web processes start local | один OS/session lease, второй отказ | второй запрещён | владелец только | shared lease/registry |
| `pg_terminate_backend`/kill connection | old lease_lost/fail-stop; session lock free; new acquire allowed после recheck | зависит от resolver | — | fencing token +1 |

---

## 11. План тестов S3, вытекающий из S2.1

Тесты только в изолированной среде/mock/временная БД; рабочий scheduler не запускать/не останавливать без отдельного разрешения. Тестовые группы:

1. **Lease D1:** PostgreSQL session lock acquire/release/parallel threads/processes; kill connection/`pg_terminate_backend` auto-release; network drop/fail-stop; fencing token rejects stale writes; PG probe permission/error → UNKNOWN; SQLite OS lock same-host + crash release; no NFS/Docker; deployment guard matrix.
2. **Identity D2:** launcher→child handshake; new instance_id/token; PID reuse (creation time mismatch → DEAD, no kill); missing/unreadable creation time → UNKNOWN; stop ownership mismatch → 409/no kill; local loop vs multiple web processes.
3. **Process D6:** Windows/Linux mock matrix: ALIVE/DEAD/UNKNOWN/N/A; EACCES/ERROR_ACCESS_DENIED; timeout; tool unavailable/nonzero/empty/localized parse; zombie; invalid PID; identity mismatch; probe timeout budget.
4. **State resolver:** full S1 table + D1–D6 edge cases; priority §4.4 over §4.3; legacy evidence; fresh+dead; lease orphan; CONFLICT; enrollment incomplete; capability flags.
5. **Launch/stop integration:** all paths (`start_loop`, `spawn_worker`, `run_scheduler` CLI/`start_dev`/Docker, `--once`) acquire same lease; two concurrent Starts → one; stale/unknown blocks; stop ownership; stale+alive manual managed stop; no auto-restart.
6. **Docker D3:** DB policy, N/A, stop disabled, host+Docker same PG one winner, SQLite mismatch guard, container crash/restart.
7. **API D5:** both GET endpoints field contract, legacy keys, all states matrix, POST status/error compatibility, no UI client break (S4/S5 tests).
8. **Legacy rollout D4:** un-enrolled channel/flag, legacy heartbeat/launch/PID gate, cleanup→STOPPED, rollback.
9. **Regression:** heartbeat thresholds 15m, schedules/interval, `run_market_data_scheduler` business behavior, no changes to trading/strategies/DB schema beyond approved lease migration.

---

## 12. Works packages для будущей S2 (не начаты)

| WP | Содержание | Затрагивает |
|---|---|---|
| WP1 | Lease-модель/миграция `SchedulerLease` (отдельное согласование), types/enums | новый пакет, миграция, БД |
| WP2 | ProcessInspector Windows/Linux/Docker + три-стейт тесты | `scheduler_safety/process.py`, тесты |
| WP3 | LeaseBackend PostgreSQL/SQLite + lease keeper/fencing | `scheduler_safety/lease.py`, настройки подключения |
| WP4 | EffectiveStateResolver + LegacyEvidenceDetector + DeploymentPolicy | `scheduler_safety/state.py`, конфиг |
| WP5 | Guard для local loop/spawn_worker/stop_worker/run_scheduler | `runtime_manager.py`, `scheduler_worker.py`, `run_scheduler.py`, `tasks.py` |
| WP6 | API serializer/guard (S4) и UI capabilities (S5) | `mvp_views.py`, `views.py`, шаблоны (позже) |
| WP7 | Deployment guard: start_dev.ps1, Docker/Compose, enrollment flag | scripts/compose/config (после согласования) |
| WP8 | S3 тесты отдельным этапом | тесты/CI |
| WP9 | Rollout/rollback runbook | docs/operations (после согласования) |

**Условия старта S2 implementation:** утверждение S2.1; явное согласование миграции `SchedulerLease`; выбор/подтверждение D1 параметров (advisory key, dedicated connection, fencing scope, lease keeper interval), D2 tolerance/handshake, D3 Docker deployment guard, D6 native APIs/таймаут; согласование списка изменяемых файлов. До этого — никаких изменений.

---

## 13. Открытые параметры для утверждения перед S2

1. Точный schema/название модели `SchedulerLease` и необходимость миграции (в S2.1 миграции не создаются).
2. PG advisory key namespace/`database_oid`; dedicated connection params (timeout/keepalive/role); запрет PgBouncer transaction mode; как probe читает `pg_locks` при отсутствии прав.
3. Lease keeper interval/таймауты; конкретный набор DB-запись/операций, проверяемых fencing token; поведение при длинном цикле (>15 мин/8 мин).
4. Windows native API/ctypes vs согласованная зависимость; допуск сравнения `process_started_at`; формат `host_id`/boot_id.
5. Точный `reason_code` enum и mapping deprecated API aliases в S4; поведение `active` для `UNKNOWN`.
6. Название enrollment/deployment config flag; как host-SQLite vs Docker-Postgres запрещается в S2/S5.
7. Точная процедура cleanup/reaper `ACTIVE` lease-строки после crash/`lock_held=false` (кто и когда переводит в `RELEASED`), чтобы не было ни вечного UNKNOWN, ни ложного STOPPED.

---

## 14. Явно вне S2.1

- никаких изменений исходных Safety Design/Decisions;
- никаких изменений Python-кода, шаблонов, API, БД, миграций, конфигурации, зависимостей и существующих незакоммиченных изменений;
- никаких запусков/остановок scheduler или других процессов;
- никаких тестов/миграций, меняющих рабочее окружение;
- S2 implementation, S3–S5, Task 10.1, задачи 11–12, Carry-оптимизация, LIQUIDITY_HUNTER, Capacity Hardening и торговая логика не начинаются;
- коммит не создаётся.
