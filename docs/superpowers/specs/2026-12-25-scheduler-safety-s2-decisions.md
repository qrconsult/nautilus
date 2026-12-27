# Scheduler Safety — решения S2 по D1–D6

**Дата:** 2026-12-25  
**Статус:** проектные решения для обсуждения S2. Реализация S2 не начата.  
**Область:** только документ проектных решений. Исходный `2026-12-25-scheduler-safety-design.md`, код, шаблоны, API, БД, миграции, конфигурация, зависимости, процессы и расписания не изменяются.  
**Основание:** Safety Design S1 (`docs/superpowers/specs/2026-12-25-scheduler-safety-design.md`) и read-only диагностика Task 10.0.

---

## 0. Сводка рекомендуемых решений

| ID | Решение | Рекомендация | Блокирующее для S2? |
|---|---|---|---|
| D1 | Shared lifetime-lease | Гибрид по backend: PostgreSQL — session advisory lock на выделенном соединении + lease-строка с fencing token; SQLite — только OS lifetime file lock в пределах одного host/kernel + lease-строка в SQLite; Docker — только PostgreSQL-режим. Смешанная топология с SQLite и Docker запрещена. | Да |
| D2 | Process identity | Составная identity: `instance_id` (UUID, генерируется launcher/процессом), `pid`, `process_started_at` (OS creation time), `source`, `fencing_token`. PID без identity не является доказательством. | Да |
| D3 | Docker policy | Docker scheduler работает только с PostgreSQL и тем же canonical DB; process_state=`N/A`; RUNNING только при FRESH heartbeat + active lease; UI никогда не останавливает Docker; смешанный host+Docker — только через общий PostgreSQL lease, иначе deployment guard запрещает. | Да |
| D4 | Legacy rollout | До enrolment всех launch-каналов STOPPED по lease запрещён; любые legacy-следы → UNKNOWN/STALE (`legacy_no_lease`), Start запрещён, UI не убивает. STOPPED впервые достоверен после полного enrolment и подтверждённой очистки legacy. | Да |
| D5 | API contract | Аддитивные поля `state/local/external/owner/process_state/heartbeat_state/heartbeat_age_seconds/reason_code/can_start/can_stop_*`; существующие ключи сохраняются; `running` означает подтверждённый RUNNING в обоих endpoint; старые поля-алиасы документируются и не удаляются. | Нет (S4), но контракт фиксируется сейчас |
| D6 | Трёхзначная проверка процесса | `ProcessProbeResult = ALIVE / DEAD / UNKNOWN`; ошибка, timeout, permission denied, недоступность системного средства и невозможность подтвердить identity → UNKNOWN, никогда не DEAD. | Да |

Ниже — обоснование, альтернативы, ограничения, риски, тесты S3 и открытые условия.

---

## 1. D1 — Shared lifetime-lease

### 1.1. Требования (из S1)

- Lease удерживается от старта scheduler до завершения процесса и освобождается автоматически при аварии.
- Один и тот же lease-механизм должен покрывать все разрешённые launch-каналы: local in-process loop, UI `spawn_worker`, `scripts/start_dev.ps1`, ручной `manage.py run_scheduler`, Docker scheduler.
- Захват lease и проверка effective state атомарны в одном критическом сечении.
- Нельзя освобождать lease только по TTL heartbeat, пока старый процесс может быть жив.
- Fail-closed: при недоступности проверки lease новый запуск запрещён.

### 1.2. Варианты

#### A. PostgreSQL session advisory lock

**Механизм:** выделенное долгоживущее соединение psycopg3; `pg_try_advisory_lock(namespace_key)` в начале жизни scheduler; лок удерживается сессией, а не транзакцией; снимается только `pg_advisory_unlock` или закрытием/смертью сессии (включая network break, определяемый PostgreSQL).

**Атомарность:** атомарно на стороне PostgreSQL; один серверный вызов, гонка двух `pg_try_advisory_lock` невозможна — второй получает `false`. Ключ должен быть namespaced (например, derived from `nautilus:market_data_scheduler:<db_oid>`), чтобы не конфликтовать с другими приложениями в общей БД.

**Crash:** при падении процесса TCP-соединение закрывается, PostgreSQL автоматически освобождает session lock. **Плюс:** не нужен TTL heartbeat для освобождения.

**Потеря соединения:** при обрыве соединения PostgreSQL освобождает lock; старый процесс теряет право быть владельцем. Он обязан обнаружить потерю (renewal/keepalive/watchdog-поток) и прекратить запуск новых циклов/побочные действия. Если процесс не заметил разрыв сразу, он не сможет писать в БД после потери соединения; но non-DB side effects (например, Telegram) должны быть запрещены при неуверенности в lease.

**Сетевой partition:** PostgreSQL держит сессию до серверного TCP timeout/keepalive; новый процесс не получит session lock до освобождения сессии. Это сильнее TTL-lease: нет окна «TTL истёк, старый ещё жив». Но после освобождения сессии старый процесс может быть ещё жив локально без БД; требуется fail-stop watchdog и fencing token на записи/побочные действия. Нужно настроить TCP keepalive/timeout и контролировать потерю соединения.

**Несколько web-процессов:** работает, если каждый scheduler-экземпляр держит собственное долгоживущее соединение; соединение запроса Django с `CONN_MAX_AGE=60` не подходит — нужно выделенное соединение и запрет его закрытия/передачи пулу. Gunicorn workers (3 в docker-compose) конкурируют корректно.

**Windows/Linux:** psycopg3 уже есть в зависимостях, работает в обеих ОС. Нет зависимости от файловой системы и PID namespace. Требует PostgreSQL; для текущего локального SQLite-режима неприменимо.

**Ограничения/риски:**
- PgBouncer в transaction-pooling рвёт session advisory lock между транзакциями — запрещено использовать такой pool для scheduler-соединения.
- При потере соединения lock освобождается; без fencing/fail-stop старый процесс может продолжить non-DB действия → нужен fencing token и проверка lease.
- Не покрывает SQLite dev и сценарий независимых БД (два разных deployment не знают друг о друге).
- Нужен контроль «соединение ещё держит lock»: периодический `pg_try_advisory_lock` не должен использоваться; проверка через `pg_locks`/успешный `SELECT` и отдельный keepalive; ошибка → fail-closed.

**Вердикт:** основной рекомендуемый механизм для PostgreSQL и Docker.

#### B. Transactional lease с fencing token

**Механизм:** строка единого lease в БД (`scheduler_lease`, singleton key): `owner_instance_id`, `fencing_token` (монотонно растущий), `acquired_at`, `expires_at`, `heartbeat_at`, `owner_pid`, `process_started_at`, `source`. Захват — транзакционный CAS (PostgreSQL `INSERT ... ON CONFLICT ... WHERE expires_at < now() OR owner... RETURNING`; SQLite `BEGIN IMMEDIATE` + UPDATE с проверкой). Продление — отдельный watchdog/lease-keeper поток. Каждая критическая операция/цикл проверяет/передаёт fencing token; запись с устаревшим token отвергается.

**Атомарность:** обеспечивается транзакцией и unique/row lock; SQLite сериализует writer-транзакции. Возможна корректная гонка при условии `BEGIN IMMEDIATE`/`SELECT FOR UPDATE`/conditional UPDATE и проверки `RETURNING`.

**Crash:** lease не освобождается мгновенно; после истечения `expires_at`/TTL другой процесс может захватить. До истечения новый старт запрещён (это безопасно, но восстановление задерживается на TTL). TTL должен быть больше интервала продления и учитывать длительность цикла (наблюдался цикл ~498с), а продление должно идти отдельным потоком.

**Потеря соединения / network partition:** старый процесс не может продлевать; после TTL новый процесс может приобрести lease, хотя старый может быть жив без БД. Защита только при обязательном fencing каждой записи: старый token отвергается БД; старый процесс должен fail-stop при ошибке продления/потере lease. Non-DB side effects (Telegram/внешние вызовы) не защищаются БД-fencing — требуют проверки lease непосредственно перед вызовом и запрета при неуверенности. Это окно split-brain при network partition — главный риск standalone transactional lease.

**Несколько web-процессов:** корректно при транзакционном CAS; SQLite multi-process блокируется через busy_timeout/сериализацию; PostgreSQL — row-level lock.

**Windows/Linux:** переносимо, работает и на SQLite, и на PostgreSQL. Требует миграции/таблицы (в S2 только после согласования; в S1/S2-decisions миграции не создаются).

**Ограничения/риски:**
- TTL/продление и long-running циклы; риск split-brain при network partition; fencing нужно встроить во все записи, иначе защита фиктивна.
- Дополнительная сложность cleanup/истории; нельзя полагаться только на heartbeat TTL без fencing.
- Для SQLite single-file БД и распределённых процессов не заменяет OS lock от двух процессов на разных файлах/БД.

**Вердикт:** использовать как **fencing/наблюдаемую lease-строку** вместе с session advisory lock (PostgreSQL) и как lease-строку для identity/наблюдаемости в SQLite; standalone transactional lease не выбирать основным для multi-env из-за TTL/partition риска.

#### C. OS lock на общем хранилище

**Механизм:** открытый файл-лок (Windows `CreateFile` + `LockFileEx`/`msvcrt`, POSIX `flock`/`fcntl`), удерживаемый открытым всё время жизни процесса; лок ядра ОС.

**Атомарность:** атомарный захват на уровне ядра в пределах одного файла/ФС. **Crash:** ОС автоматически снимает лок при закрытии дескриптора/смерти процесса. **Соединение/сеть:** нет зависимости от БД/сети; идеально для одного host/kernel. **Windows/Linux:** работает раздельно; **кросс-ОС/контейнеры** (Windows host + Linux Docker) не гарантирует общую блокировку: bind mount/9p/SMB/NTFS, разные механизмы msvcrt/flock, разные mount namespace. Shared network FS lock semantics ненадёжны.

**Несколько web-процессов:** работает на одном host/kernel при одном и том же inode; для local loop в одном процессе нужен дополнительный in-process mutex, т.к. POSIX fcntl locks per-process/потоки и повторное открытие может не блокировать самого себя.

**Вердикт:** **не использовать как единственный общий lease** для всех сред. Допустим только как основной механизм для SQLite/single-host/kernel deployment при явном запрете Docker/NFS/shared-storage смешивания; в остальных случаях запрещён.

#### D. Запрет смешанной Docker-топологии (deployment guard)

**Вариант:** не пытаться делать один lock между Windows-host и Docker; явно разрешить только два deployment-профиля:
- **Local single-host**: SQLite + один host/kernel, OS lock + SQLite lease-строка; Docker scheduler запрещён.
- **PostgreSQL/Docker**: все scheduler-процессы (web local loop, worker host, Docker scheduler) подключаются к одной canonical PostgreSQL БД и используют session advisory lock + lease-строку. Хост-Windows, подключающийся к тому же PostgreSQL, безопасен; хост с отдельной SQLite БД не является частью того же lease-домена и не должен запускать scheduler одновременно.

**Плюсы:** простое доказательство безопасности для одиночного deployment; устраняет неопределённость файловых lock между ОС.
**Минусы:** нельзя жёстко автоматически помешать независимому отдельному deployment с другой БД; это требует operational guard и явного `SCHEDULER_DEPLOYMENT_MODE`/проверки при старте (изменение конфигурации и кода — только S2). При неправильной настройке состояние должно быть UNKNOWN/отказ запуска, а не тихий второй scheduler.

**Вердикт:** обязательный **deployment guard** как дополнение к выбранному shared lease; для SQLite-топологии смешанный Docker запрещён; для PostgreSQL топологии разрешён только общий PostgreSQL lease.

### 1.3. Рекомендуемая модель D1

**D1 recommendation (гибрид):**

1. **PostgreSQL-режим (Docker и multi-process):**
   - Основной mutual exclusion — **PostgreSQL session advisory lock** на выделенном долгоживущем соединении scheduler-экземпляра.
   - Рядом ведётся `scheduler_lease`-строка с `instance_id`, `source`, `owner`, `pid`, `process_started_at`, `fencing_token` (монотонный), `acquired_at`, `heartbeat_at`/`expires_at` только для наблюдаемости/восстановления; **fencing token** обязателен для защиты от stale writes после потери соединения/partition.
   - При потере connection/разрыве/неуспешном keepalive: scheduler немедленно переходит в fail-stop (не начинает новые циклы, не делает side effects, не пишет с устаревшим fencing token), состояние наружу — `UNKNOWN`/`STALE` в зависимости от heartbeat/процесса; новый старт возможен только после освобождения session lock и успешного recheck.
   - Перед каждой записью/критической секцией, меняющей состояние scheduler/сигналов, — проверка актуальности fencing token (в идеале в той же БД-транзакции, что и запись). Реализация конкретного способа проверки — S2.
2. **SQLite-режим (local dev, один host/kernel):**
   - Основной mutual exclusion — **OS lifetime file lock** на локальном файле в `memory/` (открыт и удерживается процессом, ОС освобождает при crash).
   - Дополнительно in-process singleton mutex (для local loop) + SQLite `scheduler_lease`-строка для identity/fencing/наблюдаемости.
   - Явный deployment guard: SQLite-режим разрешён только single-host/single-kernel; Docker scheduler с SQLite запрещён; NFS/shared volume не поддерживается.
3. **Docker:**
   - Только PostgreSQL-режим; `NAUTILUS_SCHEDULER_SOURCE=docker`; собственный SQLite/Docker-cross-OS lock не используется.
   - Docker и host-Windows могут работать одновременно только против одной canonical PostgreSQL БД и при поддержке session advisory lock; иначе deployment guard запрещает запуск.
4. **Если ни один из режимов не подтверждён (неизвестен backend/lease probe error/несоответствие deployment mode):** старт запрещён, state `UNKNOWN`.

**Почему не один файловый lock:** Windows host + Linux Docker + несколько web-процессов + CLI — разные пространства имён/ФС; один файл не даёт взаимного исключения между всеми. **Почему не standalone TTL lease:** при network partition истечение TTL допускает второго владельца, пока старый может быть жив; session advisory lock + fencing закрывает этот случай.

**Риски/ограничения D1:**
- PostgreSQL session lock требует dedicated connection, не пул запросов и не PgBouncer transaction mode; утечка/закрытие соединения = потеря lease; нужен watchdog.
- Fencing token необходимо применять во всех критических записях/побочных действиях; иначе остаётся окно.
- SQLite OS lock не межмашинный и не для Docker; ограничение deployment должно быть явно задокументировано и проверяться.
- Нужны изменения миграционной схемы/конфигурации в S2 — только после отдельного согласования.
- При разных независимых БД (host SQLite + Docker Postgres) техническая блокировка невозможна; считается нарушением deployment policy, не обнаруживаемым автоматически из одного процесса.

### 1.4. Тесты S3 для D1

- Два параллельных acquire на PostgreSQL (threads/processes) → ровно один session lock; проигравший получает отказ, не стартует.
- Убийство процесса/закрытие соединения → PostgreSQL освобождает lock; повторный acquire возможен; stale fencing token отвергается при записи.
- `pg_terminate_backend`/network drop/недоступность БД во время работы → старый владелец переходит в fail-stop, не начинает новый цикл; новый старт не создаёт два активных цикла.
- Захват session lock двумя соединениями из разных ОС/процессов (Windows host + PostgreSQL + Docker-подобный клиент) → один владелец.
- SQLite: два процесса на одном host и локальном ФС → один держит OS lock; crash-освобождение; имитация NFS/shared storage → documented unsupported/guard.
- Проверка deployment guard: SQLite+Docker mode → отказ/UNKNOWN; Postgres + host+Docker → только один lease-владелец.
- Проверка, что обычные Django request-соединения не используются для lifetime lock.
- Проверка, что fencing token не позволяет старому владельцу записывать/продолжать side effects после потери lease.

---

## 2. D2 — Process identity (защита от PID reuse)

### 2.1. Рекомендуемая identity

Каждый scheduler-экземпляр (local thread/process, worker, docker) имеет составную identity:

| Поле | Назначение | Источник |
|---|---|---|
| `instance_id` | Уникальный идентификатор конкретного запуска; не переиспользуется | UUID, генерируется launcher/процессом при старте; для managed worker передаётся через env/launch-файл, чтобы родитель и потомок знали один токен |
| `source` | `local` / `worker` / `docker` | env/launcher |
| `owner` | `local` / `managed_worker` / `external_worker` / `docker` | lease/launch registration |
| `pid` | OS PID для диагностики/проверки | процесс |
| `process_started_at` | OS creation time процесса (UTC, с точностью ОС), **не** Python wall-clock `started_at` | процесс при старте читает creation time своего PID; для probe — OS creation time проверяемого PID |
| `host_id` / `boot_id` | Идентификатор host/kernel для исключения совпадений PID между машинами/загрузками | опционально (hostname/boot id); для одного host — обязательно при сравнении |
| `fencing_token` | Монотонный номер владения lease | БД lease/D1 |

`memory/scheduler_worker.json` и heartbeat details дополняются `instance_id`, `process_started_at`, `source`, `owner`, `lease/fencing` ссылкой. Для Docker `process_started_at`/PID хоста могут быть `N/A` по policy D3.

### 2.2. Алгоритм проверки identity

1. Прочитать identity из доверенной записи (lease-строка + heartbeat + launch-файл для managed).
2. Проверить OS-процесс по `pid` и получить его creation time/identity (D6).
3. `ALIVE` только если:
   - PID существует; **и**
   - `process_started_at` из OS совпадает с записанным в пределах допустимого допуска (например, ≤1–2 сек; точное значение — S2 с учётом разрешения ОС); **и**
   - для managed/local `instance_id` совпадает в lease/heartbeat/launch.
4. Если PID существует, но creation time/instance_id не совпадает → старый процесс исчез, PID переиспользован **другим** процессом: старый экземпляр считается `DEAD`/identity mismatch; новый процесс никогда не классифицируется как наш и не убивается.
5. Если creation time недоступно/не читается/не сравнимо → `UNKNOWN` (не `ALIVE`, не `DEAD`; kill запрещён; старт при необходимости fail-closed).
6. `stop_worker`/kill разрешён только при `ALIVE` + полном совпадении identity и ownership; иначе отказ.

### 2.3. Защита от PID reuse

- Никогда не использовать один PID для kill, ownership или ALIVE.
- `instance_id` отличает повторный запуск даже на том же PID и служит ключом lease/heartbeat/launch.
- `process_started_at`/OS creation time ловит переиспользование PID чужим процессом.
- `fencing_token` в БД дополнительно не даёт старому экземпляру писать после потери lease.
- После старта нового экземпляра токен/instance_id всегда новые; старые heartbeat/launch записи не могут «подтвердить» новый процесс.

### 2.4. Ограничения и риски D2

- Разрешение времени создания процесса: Windows FILETIME (100ns) / Linux `/proc/<pid>/stat` starttime; сравнение должно иметь допуск и учитывать округление/часовой пояс; не использовать время из heartbeat как замену OS creation time.
- `process_started_at` дочернего процесса на Windows может отличаться от времени `Popen`; поэтому фиксирует сам процесс при старте и пишет в lease/heartbeat/launch (handshake), а не только родитель.
- Для Docker PID/creation time хоста недоступны — policy D3: `process_state=N/A`, опора на lease + heartbeat.
- `instance_id` — не криптографический секрет и не защита от злонамеренного доступа к БД; он защищает от гонок/PID reuse в пределах доверенного приложения. Для защиты ownership в БД достаточно прав доступа.
- Legacy-процессы без identity не могут быть подтверждены → legacy gate §D4; never kill.
- Нужен startup handshake: launcher/worker должны записать identity в lease/launch до первого heartbeat; ошибки handshake → STARTING/UNKNOWN, cleanup по lease TTL/guard.

### 2.5. Тесты S3 для D2

- Новый запуск получает новый `instance_id` и увеличенный `fencing_token`; старый heartbeat/launch не совпадает.
- PID reuse: mock OS probe возвращает тот же PID с другим creation time → `DEAD/identity_mismatch`, не ALIVE, kill/stop отклонён.
- `process_started_at` недоступен/permission denied → process `UNKNOWN`, не DEAD, старт fail-closed.
- `stop_worker` при несовпадении `instance_id`, PID, source или creation time → отказ 409, `taskkill`/SIGTERM не вызывается.
- Managed worker handshake: родительский launch-token совпадает с heartbeat/lease после `register_worker_pid`; обрыв до handshake → STARTING/UNKNOWN и корректный cleanup.
- Local loop identity vs второй web-процесс: разные instance_id, один lease-владелец.

---

## 3. D3 — Docker policy

### 3.1. Рекомендуемая политика

1. **Docker scheduler поддерживается только в PostgreSQL-режиме** с той же canonical БД, что web (и при необходимости host-worker): D1 PostgreSQL session advisory lock + lease-строка + fencing.
2. `NAUTILUS_SCHEDULER_SOURCE=docker`; `source=docker`; `process_state=N/A` (хост не может достоверно проверить PID в другом namespace); `owner=docker`; `can_stop` через локальный UI = false.
3. **RUNNING для Docker** допустим только при одновременном выполнении:
   - heartbeat `FRESH` (age ≤15m, состояние валидно);
   - active lease в canonical PostgreSQL принадлежит текущему `instance_id`/source=docker и session advisory lock удерживается;
   - owner/identity согласованы; нет второго владельца;
   - `process_state=N/A` трактуется policy как «не наблюдается с хоста», а не как DEAD.
4. Если heartbeat `STALE`/`MISSING` или lease отсутствует/не подтверждён/недоступен → `STALE`/`UNKNOWN`, не `STOPPED` и не `RUNNING`; Start запрещён. `STOPPED` для Docker возможен только после освобождения/подтверждения отсутствия lease и отсутствия legacy/docker-владельца (например, штатная остановка контейнера/очистка по S2); без подтверждения — `UNKNOWN`.
5. **Stop:** локальный UI/POST `stop_worker`/`stop` не должен посылать `taskkill`/SIGTERM Docker-процессу; Docker останавливается только `docker stop`/оркестратором. API должен возвращать отказ/not supported для local stop; UI не показывает кнопку.
6. **Mixed host + Docker:** если host-Windows и Docker подключаются к одному PostgreSQL, их mutual exclusion обеспечивается PostgreSQL session advisory lock + lease; если host использует SQLite/другую БД, это отдельный lease-домен — запуск scheduler одновременно запрещён deployment guard/environment configuration. До внедрения guard состояние таких конфигураций — `UNKNOWN`/отказ старта, не тихий RUNNING.
7. Docker SQLite scheduler не поддерживается (нет общего lock/БД между контейнером и host; deployment guard должен отклонять).

### 3.2. Риски и ограничения D3

- Host не может проверить живость Docker-процесса; доверие строится на PostgreSQL session lock (живая сессия = живой держатель; при crash lock освобождается) + FRESH heartbeat. Если контейнер жив, но потерял соединение с PG — lock освобождён; scheduler обязан fail-stop; состояние STALE/UNKNOWN до нового heartbeat/lease.
- Нельзя останавливать/рестартить Docker-контейнер из приложения; оператор/оркестратор.
- Shared PostgreSQL обязателен; две разные БД (SQLite host + PG Docker) не координируются — deployment policy.
- `restart: unless-stopped` Docker может автоматически перезапустить контейнер после crash; правило «никакого авто-рестарта приложением» не отменяет оркестраторный restart; при перезапуске новый instance_id и lease-acquire; старый lease должен быть освобождён (session close) — тестировать.
- Docker healthcheck/readiness должен проверять lease/effective state, иначе оркестратор может считать контейнер живым без scheduler.

### 3.3. Тесты S3 для D3

- Docker heartbeat FRESH + active lease + owner -> state RUNNING, process_state=N/A, external=true; start blocked.
- Docker heartbeat STALE/MISSING -> STALE/UNKNOWN; не RUNNING/STOPPED; start blocked.
- Host и Docker к одному PostgreSQL одновременно стартуют -> только один получает session lock; второй 409/UNKNOWN; local UI не может остановить Docker.
- Docker + SQLite deployment guard -> отказ запуска/UNKNOWN.
- Контейнер kill/crash -> PostgreSQL session закрыта, lock освобождён; состояние/новый старт без второго одновременно живого scheduler; авто-рестарт оркестратора создаёт новый instance_id.
- Docker stop_worker/stop API -> отказ, `taskkill` не вызывается.

---

## 4. D4 — Legacy rollout и условия достоверного STOPPED

### 4.1. Условия, при которых STOPPED впервые считается достоверным

STOPPED от absence-of-lease допускается только при выполнении **всех** условий:

1. Во всех поддерживаемых launch-каналах развёрнут lease-aware launcher/startup guard: local in-process, UI `spawn_worker`, `scripts/start_dev.ps1`, ручной CLI `manage.py run_scheduler`, Docker scheduler.
2. Все эти каналы используют один и тот же lease backend (D1) и не могут запустить scheduler без захвата lease.
3. Shared lease probe успешен и показывает отсутствие владельца; нет local/external active instance.
4. Нет legacy-следов: heartbeat `market_data_scheduler` отсутствует либо достоверно остановлен (stopped marker/очистка), `memory/scheduler_worker.json` отсутствует/очищен, известный legacy PID подтверждённо `DEAD` и не является scheduler.
5. Нет CONFLICT/UNKNOWN-признаков (ошибки probe/identity/clock skew/неполного enrolment).
6. Deployment guard подтверждает, что все разрешённые каналы включены в этот lease-домен.

До выполнения всех условий состояние при отсутствии подтверждённого процесса — `UNKNOWN`, при наличии legacy-следов — `UNKNOWN`/`STALE` (`legacy_no_lease`), но **не** `STOPPED`.

### 4.2. Legacy rollout procedure

1. **До включения нового guard:** оператор останавливает все legacy scheduler-процессы (включая Docker/manual/start_dev/UI worker) штатным способом вне приложения; фиксирует/очищает heartbeat/launch; проверяет отсутствие процессов.
2. **Развёртывание lease-aware кода** во всех каналах (web/local loop, worker, start_dev, Docker) с D1/D2/D6; startup guard при наличии любого legacy-следа отказывает в старте и выдаёт `UNKNOWN/legacy_no_lease`. Автоматического kill/restart нет.
3. **Проверка enrolment:** тест/диагностика подтверждает, что каждый канал вызывает общий acquisition guard; старые версии скриптов/команд удалены/заменены; Docker image обновлён.
4. **Только после этого** разрешается трактовать свободный shared lease как доказательство отсутствия scheduler (STOPPED) и разрешать явный Start.
5. **Rollback:** при откате на legacy-код оператор снова обязан вручную убедиться в отсутствии scheduler; новый lease-aware экземпляр при наличии legacy-следов не стартует; старые lease-записи/reaper должны быть очищены/помечены.

### 4.3. Явная граница legacy

- Старый процесс без lease, даже с устаревшим heartbeat или без него, при наличии любого evidence (heartbeat row любого возраста, launch-файл, подтверждённый PID из них) не объявляется отсутствующим; state `UNKNOWN`/`STALE`, Start заблокирован.
- UI не убивает legacy-процесс (нет identity/lease для anti-PID-reuse); остановка — только оператором вне UI.
- Нельзя начинать миграцию с одновременным запуском нового и старого scheduler; порядок только «остановить legacy → enrol все каналы → разрешить STOPPED».

### 4.4. Тесты S3 для D4

- Любой не-enroll канал/флаг неполного enrolment → STOPPED запрещён, state UNKNOWN, Start 409.
- Legacy heartbeat stale + живой legacy PID → STALE/UNKNOWN `legacy_no_lease`, не STOPPED/не RUNNING, Start запрещён, UI stop отсутствует/отклонён.
- Legacy heartbeat missing + launch-файл существует/legacy PID жив → UNKNOWN, не STOPPED.
- Legacy worker убит/остановлен оператором, heartbeat/launch очищены, все каналы enrol, lease free → STOPPED; явный Start работает.
- Старый скрипт/CLI/контейнер без lease пытается стартовать параллельно → учитывается guard/не создаёт второй (в рамках rollout-теста; старый код сам не знает lease — процедурный guard).
- После появления нового lease-aware worker старые legacy heartbeat/launch не подменяют его identity; `legacy_no_lease` не исчезает до очистки/подтверждённой остановки.
- Docker legacy (source docker без lease) → UNKNOWN/legacy_no_lease, не STOPPED.

---

## 5. D5 — API contract с обратной совместимостью

### 5.1. Общая модель

Оба endpoint (`GET /api/system/services/` и `GET /api/signals/live/`) получают единый блок `scheduler` с одинаковой семантикой полей; конкретные дополнительные поля — аддитивные, существующие ключи не удаляются.

Новые канонические поля:

| Поле | Тип | Семантика |
|---|---|---|
| `state` | string | `RUNNING` / `STOPPED` / `STALE` / `UNKNOWN` / `CONFLICT` |
| `running` | bool | `true` только если `state == "RUNNING"` (подтверждённая работа) |
| `active` | bool | `true` если `state` ∈ {`RUNNING`, `STALE`, `CONFLICT`}; `false` для `STOPPED`/`UNKNOWN` |
| `local` | bool | обнаружен/активен локальный scheduler-владелец |
| `external` | bool | обнаружен/активен внешний worker/docker-владелец |
| `owner` | string \\| null | `local` / `managed_worker` / `external_worker` / `docker` / `none` |
| `process_state` | string | `ALIVE` / `DEAD` / `UNKNOWN` / `N/A` |
| `heartbeat_state` | string | `FRESH` / `STALE` / `MISSING` |
| `heartbeat_age_seconds` | number \\| null | возраст heartbeat в секундах |
| `reason_code` | string \\| null | например `no_lease`, `legacy_no_lease`, `pid_unknown`, `heartbeat_stale`, `conflict_local_external`, `lease_probe_failed`, `docker_unobservable` |
| `can_start` | bool | `true` только при `state == STOPPED` и полном enrolment/успешном lease probe |
| `can_stop_local` | bool | разрешён ли local stop (только локальный владелец) |
| `can_stop_managed` | bool | разрешён ли ручной managed stop (ownership/identity/ALIVE; для STALE+ALIVE managed — true только как manual) |

Для `/api/system/services/` дополнительно сохраняются `scheduler_heartbeat` и существующие `interval_min`, `last_run`, `last_status`, `last_error`; в `scheduler_heartbeat` — `last_seen`, `age_minutes`, `source`, `snapshots_age_minutes`, `snapshots_stale`; новые поля `heartbeat_state`, `process_state`, `state` дублируются/согласуются с `scheduler`.

Для `/api/signals/live/` в `scheduler` добавляются `state`, `active`, `local`, `external`, `owner`, `process_state`, `heartbeat_state`, `heartbeat_age_seconds`, `reason_code`, `can_start`, `can_stop_local`, `can_stop_managed`; сохраняются `running`, `external`, `interval_min`, `last_heartbeat_display`, `snapshots_age_minutes`, `snapshots_stale`.

### 5.2. Совместимость существующих полей

- **`scheduler.running`:**
  - В `/api/signals/live/` исторически `local OR external_active`; новый смысл — `state == RUNNING` (подтверждённая работа). В `/api/system/services/` исторически — только локальный флаг; новый смысл — тот же `state == RUNNING`. Это осознанное согласование семантики (иначе противоречие сохраняется). В S4/S5 все in-repo клиенты обновляются одновременно; для клиентов, которым нужен именно локальный флаг, добавляется `local` (и/или `local_running`).
- **`scheduler.active`:** сохраняется; новый смысл — `state in (RUNNING, STALE, CONFLICT)` (наличие активного/неразрешённого scheduler-присутствия); для `UNKNOWN` — false, но `state`/`reason_code` указывают неопределённость.
- **`scheduler_heartbeat.authoritative`:** сохраняется как deprecated alias (`state == RUNNING and external` или эквивалент; точное mapping фиксирует S4); новым клиентам использовать `state`/`external`/`owner`.
- **`heartbeat_fresh` / `heartbeat.fresh` / `process_alive`:** сохраняются для существующих клиентов, но помечаются deprecated:
  - `heartbeat.fresh`/`heartbeat_fresh` — предпочтительно `heartbeat_state == FRESH`; при этом старые клиенты, использовавшие `fresh` как «scheduler активен», должны перейти на `state` (S5).
  - `process_alive` — bool-алиас `process_state == ALIVE`; **не использовать** для различения DEAD/UNKNOWN; для этого есть `process_state`.
- **HTTP status/POST:** контракт POST `/api/system/services/` не удаляет поля и не меняет коды (`200/400/403/409`); добавлять в GET новые поля можно безопасно; новые `can_*` только для чтения. Изменения поведения POST-запуска/остановки (guard 409 и т.д.) выполняются в S2/S4 по согласованной матрице.
- **Версионирование:** если S4 решит изменить смысл legacy `running`, это фиксируется в changelog/контракте с явным deprecation period; поля не удаляются.

### 5.3. Примеры (схема, не реализация)

`GET /api/system/services/` (фрагмент):

```json
{
  "ok": true,
  "services": {
    "scheduler": {
      "running": true,
      "active": true,
      "local": false,
      "external": true,
      "owner": "external_worker",
      "state": "RUNNING",
      "process_state": "ALIVE",
      "heartbeat_state": "FRESH",
      "heartbeat_age_seconds": 42,
      "reason_code": null,
      "can_start": false,
      "can_stop_local": false,
      "can_stop_managed": false,
      "interval_min": 5,
      "last_run": "2026-12-25T...",
      "last_status": "Работает (подтверждено heartbeat)",
      "last_error": null
    },
    "scheduler_heartbeat": {
      "last_seen": "2026-12-25T...",
      "age_minutes": 0.7,
      "source": "worker",
      "heartbeat_state": "FRESH",
      "process_state": "ALIVE",
      "fresh": true,
      "process_alive": true
    }
  }
}
```

`GET /api/signals/live/` (фрагмент):

```json
{
  "scheduler": {
    "running": true,
    "active": true,
    "external": true,
    "local": false,
    "owner": "external_worker",
    "state": "RUNNING",
    "process_state": "ALIVE",
    "heartbeat_state": "FRESH",
    "heartbeat_age_seconds": 42,
    "reason_code": null,
    "can_start": false,
    "can_stop_local": false,
    "can_stop_managed": false,
    "interval_min": 5,
    "last_heartbeat_display": "25.12 01:58"
  }
}
```

### 5.4. Риски и ограничения D5

- Изменение смысла legacy `running` в `/api/system/services/` (было local-only) может затронуть внешних потребителей; требуется S4/S5 одновременное обновление клиентов и явная документация.
- `can_stop_managed` для STALE+ALIVE должен вычисляться backend по ownership/identity, а не UI; при UNKNOWN/ошибке probe — false.
- Нельзя отдавать `can_start=true` при неполном enrolment/legacy/lease probe fail.
- Нужны contract-тесты на все поля/алиасы, сохранение старых ключей и согласованность двух endpoint.

---

## 6. D6 — Трёхзначная проверка процесса (Windows/Linux)

### 6.1. Контракт

`probe_process(pid, expected_identity=None) -> ProcessProbe`:

- `state`: `ALIVE` / `DEAD` / `UNKNOWN` / `N/A` (N/A для docker policy);
- `reason_code`: `alive_verified`, `no_such_process`, `identity_mismatch`, `permission_denied`, `timeout`, `tool_unavailable`, `os_error`, `not_observable`;
- `observed_pid`, `observed_start_time` (если доступно), `probe_ms`.

Правила:
- **ALIVE** — OS-проверка успешна, процесс с `pid` существует, и identity подтверждена (`process_started_at`/instance token совпали); для local/worker.
- **DEAD** — OS-проверка успешна и подтверждает отсутствие процесса **или** подтверждает, что на PID находится другой процесс (identity mismatch / PID reuse); kill не выполняется для чужого процесса.
- **UNKNOWN** — любой отказ/неопределённость: timeout, OSError, permission denied, недоступность системного инструмента, невозможность прочитать creation time/identity, невалидный/отсутствующий PID при недостатке доверия, нечитаемые/противоречивые данные.
- **N/A** — Docker/контейнер, где PID/процесс на хосте не наблюдаем; policy D3.

Таймаут пробы должен быть ограничен (рекомендация S2: ≤2 с на вызов, без бесконечного ожидания; конкретное значение фиксируется в S2); ошибка/таймаут никогда не трактуется как DEAD.

### 6.2. Windows

Рекомендация: использовать нативные WinAPI через stdlib/ctypes (или согласованную зависимость), а не парсить локализованный вывод `tasklist`:

- `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)`:
  - успех → получить `GetProcessTimes` creation FILETIME и `GetExitCodeProcess` (STILL_ACTIVE); сравнить creation time с expected; при совпадении и активном процессе — ALIVE;
  - `ERROR_INVALID_PARAMETER`/процесс отсутствует (или `GetExitCodeProcess` не STILL_ACTIVE/zombie semantics) — DEAD;
  - `ERROR_ACCESS_DENIED` — **UNKNOWN** (процесс может существовать, нет прав), не DEAD;
  - любой другой OS error/timeout — UNKNOWN.
- `tasklist` fallback не должен возвращать DEAD при `returncode != 0`/пустом выводе/ошибке; пустой вывод без проверки кода возврата → UNKNOWN; локализованный заголовок/ошибка парсинга → UNKNOWN; timeout/OSError → UNKNOWN.
- **PID reuse:** сравнение creation time обязательно; при другом creation time старый экземпляр DEAD/identity mismatch, новый процесс не наш, kill запрещён.

### 6.3. Linux

- `os.kill(pid, 0)` / чтение `/proc/<pid>`:
  - `ProcessLookupError`/`ENOENT` → DEAD (если проверка выполнена);
  - `PermissionError`/`EACCES` при чтении `/proc/<pid>/stat` → **UNKNOWN** (процесс может быть жив, но недоступен);
  - успешное чтение `/proc/<pid>/stat`: состояние `Z`/zombie — не активный scheduler (DEAD для scheduler liveness; не убивать без ownership), иначе ALIVE при совпадении starttime/identity;
  - `/proc/sys/kernel/random/boot_id` + поле starttime (`/proc/<pid>/stat`, field 22) или `process_started_at` как identity; сравнение с записанным; при отсутствии/ошибке → UNKNOWN;
  - timeout/OS error → UNKNOWN.
- В контейнере с другим PID namespace хост-проверка недоступна → N/A по D3; внутри контейнера проверять собственный PID namespace, но host UI всё равно не управляет процессом.

### 6.4. Permission denied, timeout, недоступность системных средств

| Ситуация | Результат | Действие |
|---|---|---|
| Permission denied (EPERM/EACCES/OpenProcess ERROR_ACCESS_DENIED) | `UNKNOWN` | Не DEAD; старт/stop в зависимости от состояния fail-closed; сообщить оператору |
| Timeout/WinAPI/подпроцесс > лимита | `UNKNOWN` | Не DEAD; не kill; не авто-старт |
| `tasklist`/системное средство отсутствует или ошибка запуска | `UNKNOWN` | Не DEAD; ошибка в reason; S2 предпочитает нативный API без внешнего tool |
| Пустой/нечитаемый вывод / localized parse error | `UNKNOWN` | Не DEAD |
| PID отсутствует, но identity/time не проверить | `UNKNOWN` | Не DEAD без успешной OS-проверки отсутствия |
| Docker/PID namespace | `N/A` | policy D3 |

### 6.5. Риски и тесты D6

Риски: различия ОС/прав; ложный DEAD при ошибке tool; точность creation time; зомби-процессы; PID reuse; необходимость ограничения времени пробы, чтобы HTTP-запрос не зависал.

Тесты S3:
- Моки OS API: ALIVE+совпадение identity; DEAD/no such process; PID exists with different creation time (reuse) → DEAD/identity mismatch, not ALIVE; EACCES/ERROR_ACCESS_DENIED → UNKNOWN; timeout → UNKNOWN; tool unavailable/nonzero return/empty output/localized garbage → UNKNOWN; zombie; invalid PID; Docker N/A.
- Проверка, что `stop`/kill не вызывается для UNKNOWN/DEAD/other identity.
- Проверка, что ни один error/timeout не возвращает DEAD и не разрешает Start.
- Windows/Linux тесты через mocks в CI без запуска реального scheduler; возможен отдельный изолированный smoke на реальных ОС без активного scheduler по согласованию.

---

## 7. Противоречие §4.3 и §4.4 Safety Design: разрешение

Исходный Safety Design не изменяется; настоящий раздел фиксирует **приоритет правил** для S2/S3/S4:

- **§4.4 — migration/enrolment gate имеет приоритет над §4.3.** Переход `STALE + DEAD + lease free → STOPPED` из таблицы §4.3 применим только в **steady state после полного enrolment всех launch-каналов и отсутствия legacy-следов**.
- **Во время legacy rollout или при наличии хотя бы одного не-enroll канала:** даже если heartbeat stale и процесс DEAD и файловый/lease признак свободен, состояние = `UNKNOWN` (или `STALE` при ALIVE), не `STOPPED`; Start запрещён до подтверждённой очистки legacy и выполнения enrolment gate (§4.4).
- **В полностью enrol-нутом steady state после crash lease-aware worker:**
  - lease автоматически освобождён (OS/PG session);
  - heartbeat `STALE` (или `MISSING`), процесс `DEAD`;
  - нет второго владельца, нет legacy-следов, lease probe успешен;
  - → допустим `STOPPED` по §4.3, но только без автоматического restart; явный Start разрешён после state STOPPED.
- **Если heartbeat FRESH + процесс DEAD:** это противоречие → `UNKNOWN` (оба правила согласованы; не STOPPED).
- **Если процесс UNKNOWN/ошибка probe:** `UNKNOWN` (никогда STOPPED).
- **Если lease probe недоступен/не удался:** `UNKNOWN`.
- **Если есть legacy-следы:** `UNKNOWN`/`STALE` с `legacy_no_lease`, не STOPPED, даже при DEAD/lease free.
- **При CONFLICT:** CONFLICT, никаких STOPPED/Start.

Таким образом, противоречие устраняется матрицей приоритета: §4.4 (gate) применяется раньше §4.3 (steady-state crash transition); §4.3 — частный случай §4.4 при выполненных условиях. Ожидаемые результаты для S3 приведены в §4.4 и §9 исходного S1; дополнительно тесты S3 должны явно проверять оба режима: (a) steady-state enrolled crash → STOPPED; (b) legacy/неполный enrolment + stale/dead → UNKNOWN; (c) FRESH+DEAD → UNKNOWN.

---

## 8. Сводные тесты S3 по решениям

| ID | Обязательные проверки S3 |
|---|---|
| D1 | Атомарный acquire PostgreSQL/SQLite; crash release; connection loss и `pg_terminate_backend`; network partition/fail-stop; fencing rejection старого token; многопроцессные гонки (PostgreSQL multi-process + Windows); SQLite OS lock same-host; shared/NFS/Docker unsupported guard; отсутствие использования request-пула; deployment guard mixed topology |
| D2 | Новый instance_id/token на запуск; PID reuse/creation mismatch → DEAD; permission/timeout → UNKNOWN; stop ownership mismatch → отказ без kill; managed handshake launch↔heartbeat; local loop vs multi-web |
| D3 | Docker RUNNING только FRESH+lease; stale/missing → STALE/UNKNOWN; stop недоступен; host+Docker same PG one winner; Docker SQLite guard; container crash/recreate/restart |
| D4 | Неполный enrolment → нет STOPPED; legacy heartbeat/launch/PID → UNKNOWN/STALE legacy_no_lease, Start запрещён; UI не убивает legacy; после очистки/enrol → STOPPED; старые скрипты/CLI/Docker не обходят guard |
| D5 | Все старые ключи сохранены; новые поля и capabilities; `running` = state RUNNING в обоих endpoint; `state/active/local/external/process_state/heartbeat_state/heartbeat_age_seconds` согласованы; примеры всех 5 состояний; POST-контракты/коды сохранены; клиенты S5 обновлены |
| D6 | Windows/Linux mock matrix: ALIVE/DEAD/UNKNOWN/N/A; EACCES, ERROR_ACCESS_DENIED, timeout, tool missing, non-zero return, empty/localized output, zombie, invalid PID, identity mismatch; никакие ошибки не превращаются в DEAD/Start/Stop |
| Общие | Все состояния S1 таблицы §4.1/§4.2; D1–D6 закрыты; heartbeat-константы 15м, расписания, бизнес-цикл и торговая логика не изменены |

---

## 9. Оставшиеся риски и ограничения (для обсуждения S2)

1. **D1:** PostgreSQL session lock требует выделенного соединения и запрета transaction-pooling; при network partition нужен fail-stop + fencing на всех записях/side effects. SQLite OS lock не межмашинный/не Docker; deployment guard не может помешать независимому отдельному deployment с другой БД.
2. **D1:** решение требует обсуждения схемы lease-строки/миграции (только S2 после отдельного разрешения) и точного набора записей, защищаемых fencing token.
3. **D2:** OS API для process creation time и handshake дочернего процесса; разрешение/допуск сравнения; необходимость не использовать `started_at` из Python как единственный identity.
4. **D3:** доверие heartbeat+session lease при недоступном PID в контейнере; Docker `restart: unless-stopped` может перезапустить контейнер — это оркестраторный авто-рестарт, который нужно учесть в policy; healthcheck должен отражать lease/state.
5. **D4:** enrolment не может быть доказан только кодом, если в эксплуатации остались старые скрипты/образы; rollback и операторская проверка обязательны.
6. **D5:** изменение смысла legacy `running` в `/api/system/services/` требует одновременного обновления клиентов S5 и внешней документации; старые поля-алиасы могут вводить в заблуждение без deprecation-нот.
7. **D6:** на Windows без прав/нативных API `tasklist`-fallback может дать UNKNOWN; это безопасно (fail-closed), но ухудшает диагностику; нужны тесты производительности/таймаутов.

---

## 10. Что не изменено и не начато

- Исходный Safety Design `docs/superpowers/specs/2026-12-25-scheduler-safety-design.md` не изменялся.
- Создан только настоящий документ решений S2.
- Python-код, шаблоны, API, БД, миграции, конфигурация, зависимости и существующие незакоммиченные изменения не изменялись.
- Scheduler и другие процессы не запускались/не останавливались; миграции и тесты не выполнялись; коммит не создавался.
- S2 implementation, S3–S5, Task 10.1, задачи 11–12, Carry-оптимизация, LIQUIDITY_HUNTER и Capacity Hardening не начинались.
