# Scheduler Safety — Safety Design (S1)

**Дата:** 2026-12-25  
**Статус:** S1 — проектирование. Код, API, БД, процессы и настройки не изменяются.  
**Основание:** read-only диагностика Task 10.0 от 2026-12-25.  
**Область:** scheduler (`market_data_scheduler`), механизмы определения состояния и защиты от второго процесса. Без изменения расписаний, бизнес-задач scheduler, heartbeat-интервалов, торговой логики и стратегий.

---

## 1. Цель S1

Зафиксировать до реализации:

- единый автомат состояний scheduler;
- семантику heartbeat и проверки процесса;
- инварианты запуска/остановки, исключающие второй scheduler при stale/unknown heartbeat;
- правила ownership и безопасной остановки;
- критерии и сценарии проверки для S3.

S1 не утверждает конкретный код и не меняет текущие API-контракты. Механизм реализации (файловые lock-механизмы, БД-lease или их комбинация) выбирается в S2 после отдельного согласования.

---

## 2. Инвентаризация текущих путей (S0)

### 2.1. Экземпляры scheduler

| Тип | Как создаётся | Где живёт | Источник heartbeat |
|---|---|---|---|
| Local in-process | `RuntimeServiceManager.start_loop('scheduler')` (POST API `action='start'`, legacy `ensure_scheduler_running`, тесты) | Поток внутри веб-процесса | `scheduler_source()` → `in_app` по умолчанию; если процесс запущен `run_scheduler` — `worker` |
| External managed worker | `spawn_worker()` (POST API `action='start_worker'`) → `Popen(manage.py run_scheduler)` detached | Отдельный OS-процесс; launch-файл `memory/scheduler_worker.json`; lock только на время spawn | `worker` (`NAUTILUS_SCHEDULER_SOURCE=worker`) |
| External manual/script | `scripts/start_dev.ps1` или ручной `manage.py run_scheduler` | Отдельный OS-процесс, обычно без launch-файла UI | `worker` (скрипт устанавливает average default при отсутствии env) |
| Docker scheduler | `docker-compose.yml`, сервис `scheduler` | Контейнер | `docker`; PID может отсутствовать/не иметь смысла на хосте |

### 2.2. Текущие пути запуска/остановки

| Путь | Запуск | Остановка | Защита сейчас |
|---|---|---|---|
| `/api/system/services/` `action=start/stop` | локальный in-process loop | только локальный in-process loop | `start` блокируется `external_scheduler_active()` (409); `stop` внешний процесс не трогает; сам локальный флаг хранится в памяти веб-процесса |
| `/api/system/services/` `action=start_worker/stop_worker` | detached `run_scheduler` | `taskkill`/SIGTERM для launch-PID | `_launch_lock` на время spawn; launch <60с; `external_scheduler_active() && external_scheduler_alive()`; свежий `_heartbeat_pid()`; `stop_worker` требует launch-файл, совпадение PID launch/heartbeat, `source='worker'` и свежесть heartbeat |
| `ensure_scheduler_running()` | локальный loop с задержкой | нет прямого stop | не имеет активных production-caller'ов в репозитории; проверяет только `external_scheduler_active()`, не PID и не shared lease |
| `scripts/start_dev.ps1` | `Start-Process manage.py run_scheduler` | `finally` завершает дочерний процесс | не использует UI launch-файл; не имеет общей защиты от второго запуска |
| Docker Compose | контейнер `scheduler` | `docker stop` | нет общей с web-процессами блокировки |
| Ручной OS kill | — | — | вне приложения; state не обновляется до heartbeat/TTL |

### 2.3. Текущие механизмы идентичности и наблюдаемости

- Heartbeat: `SystemHeartbeat(name='market_data_scheduler')`, поля `last_seen`, `details` (`source`, `pid`, `state`, `interval_min`, `git_commit`, `workdir`, метрики цикла).
- Порог свежести heartbeat: 15 минут в `RuntimeServiceManager.HEARTBEAT_FRESH_MINUTES`, `scheduler_worker.HEARTBEAT_MAX_AGE_MIN`, `build_info._heartbeat_is_fresh`.
- `pid_alive(pid)`: bool; Windows — `tasklist`, POSIX — `os.kill(pid, 0)`; ошибка/таймаут возвращают `False` неотличимо от отсутствия процесса.
- `external_scheduler_active()`: смотрит только `source in ('docker','worker')` и возраст `<= 15 мин`, PID не проверяет.
- `scheduler_activity()['heartbeat_fresh']`: фактически `age <= 15 AND process_alive`, то есть смешивает два независимых измерения. При отсутствии heartbeat `process_alive` остаётся `True` по умолчанию.
- `scheduler_worker._launch_lock`: межпроцессная блокировка только на время выполнения `spawn_worker()`; после возврата spawn lock отпускается, lifetime-lock у scheduler отсутствует.
- `memory/scheduler_worker.json`: хранит `pid`, `started_at`, иногда `launcher_pid`; не содержит уникального instance token/времени создания процесса; PID может быть переиспользован ОС.
- `RuntimeServiceManager._state` — in-memory словарь одного веб-процесса; не разделяется между несколькими веб-процессами и может расходиться с внешним worker.

### 2.4. Текущие клиенты полей статуса

| Клиент | Поля | Использование |
|---|---|---|
| `templates/dashboard.html` | `scheduler_external`, `scheduler_heartbeat_age`, `services.scheduler.running/active/last_status`, `scheduler_heartbeat.authoritative/fresh/age_minutes` | кнопка `btnSvcScheduler`: disabled/«Внешний» или «Включить»/«Остановить»; подписи; обновление раз в 10 с |
| `templates/signals_desk.html` | `scheduler_external`, `scheduler_status.active`, `worker_active`, `worker_managed`, `worker_pid`, `heartbeat.last_seen` | бейдж авто-сканера, кнопки `start_worker`/`stop_worker`, disabled `btnRefreshNow` |
| `/api/signals/live/` | `scheduler.running`, `scheduler.external`, `last_heartbeat_display` | используется Signals Desk для обновления/ротации; scheduler-блок не содержит `heartbeat_fresh/process_alive` |
| Прочие backend callers | `external_scheduler_active()` | `apps/strategies/lab_api.py`, `apps/strategies/lab_jobs.py`, `start_loop`, `start_worker`, dashboard context |
| Тесты | `RuntimeServiceManager`, `scheduler_worker` | `apps/core/tests_heartbeat.py`, `apps/core/tests_scheduler_worker.py`, `apps/execution/tests_mvp.py`, `apps/market_data/tests_scheduler.py` |

### 2.5. Точки риска, выявленные S0

1. **Stale heartbeat + живой старый процесс → ложный STOPPED/доступный Start.** `external_scheduler_active()` становится `False`; `start_loop`/`start_worker`/legacy guard не проверяют старый PID; возможен второй scheduler.
2. **PID проверка не трёхзначна.** `pid_alive()` возвращает `False` и для отсутствующего PID, и для ошибки `tasklist`/таймаута; нельзя отличить DEAD от UNKNOWN.
3. **Heartbeat freshness ≠ процесс жив.** `external_scheduler_active()` может дать `True` при свежей метке мёртвого процесса; `/api/signals/live/` отдаст `running=true`, `/api/system/services/` — `active=false/process_alive=false`.
4. **Нет lifetime-lock.** `_launch_lock` защищает только гонку двух одновременных `spawn_worker()`, но не защищает от запуска вторым путём (`start_loop`, `start_dev.ps1`, Docker, ручной CLI) и не держится при живом worker.
5. **PID reuse.** `pid_alive(pid)` только проверяет существование PID, не сверяет identity процесса; `stop_worker` может послать kill на переиспользованный PID при совпадении launch/ heartbeat полей (если старые файлы остались).
6. **Разные механизмы запуска.** `/overview` UI использует локальный `start`/`stop`, `/signals` — `start_worker`/`stop_worker`, плюс внешние скрипты/Docker; единой точки принятия решения нет.
7. **Локальный `_state` не межпроцессный.** Несколько web-процессов имеют независимые `running`; возможен запуск local loop в нескольких web-процессах (каждый осознанно считает себя STOPPED).
8. **`ensure_scheduler_running`** при вызове проверяет только `external_scheduler_active()`, не `scheduler_activity`/PID/lease; при stale heartbeat может запустить локальный loop.

---

## 3. Независимые характеристики состояния (S1)

Состояние не должно вычисляться из одного булевого поля. Вводятся три независимых измерения.

### 3.1. Heartbeat

| Код | Условие |
|---|---|
| `FRESH` | heartbeat существует, `last_seen` валиден и `0 <= age <= HEARTBEAT_FRESH_MINUTES` (15 мин; значение порога не меняется) |
| `STALE` | heartbeat существует, `last_seen` валиден и `age > HEARTBEAT_FRESH_MINUTES` |
| `MISSING` | heartbeat отсутствует, нет `last_seen` или метка невалидна/нечитаема |
| `INVALID` (подсостояние) | будущая метка за пределами допуска (clock skew) или нечитаемые поля; для расчёта состояния трактуется как `MISSING`/`UNKNOWN`, никогда как FRESH |

Правило: FRESH подтверждает только актуальность отчёта, а не существование процесса и не ownership.

### 3.2. Процесс

| Код | Условие |
|---|---|
| `ALIVE` | OS-проверка успешна и подтверждает существование именно этого экземпляра: PID + подтверждённая identity (instance token и/или время старта процесса), а не просто любой процесс с тем же PID |
| `DEAD` | OS-проверка успешна и подтверждает отсутствие процесса/identity (или подтверждён другой процесс на том же PID при наличии identity-сверки) |
| `UNKNOWN` | проверка не дала достоверного результата: OSError/таймаут/permission denied, PID отсутствует при невозможности доверять heartbeat, identity не сравнима, source=docker без доступного PID-наблюдателя |
| `N/A` | процесс заведомо не наблюдается на хосте (docker/контейнер) и policy для этого source явно определяет состояние по lease + heartbeat; не превращается в DEAD |

Требование S2: проверка PID должна быть трёхзначной на уровне API/внутренней функции. Ошибка проверки не должна возвращаться как DEAD.

### 3.3. Владение (ownership)

| Тип | Признаки | Кто может остановить |
|---|---|---|
| `local` | локальный in-process loop, shared lease + instance token | только локальный процесс-владелец через явный local stop |
| `managed_worker` | launch-файл UI + heartbeat `source='worker'` + совпадающие `instance_id` (а также pid/start identity) | только UI `stop_worker` при подтверждённом ownership |
| `external_worker` | heartbeat `source='worker'`, нет совпадающего UI launch-файла | только оператор вне UI; UI не предлагает kill |
| `docker` | `source='docker'`, heartbeat/lease без хостового PID | только оператор/Docker; UI не предлагает kill |
| `none` | ни local, ни external evidence | — |

---

## 4. Автомат состояний Scheduler

### 4.1. Пять внешних состояний

| Состояние | Смысл | Обязательные условия |
|---|---|---|
| `RUNNING` | Подтверждённая работа scheduler | Есть ровно один владелец; его heartbeat `FRESH`; процесс `ALIVE` (для local/worker) либо для `docker` — `FRESH` heartbeat + действующий lease (docker policy явно допускает heartbeat как подтверждение); нет второго владельца. Для local также подтверждён живой локальный instance (shared lease/instance token). |
| `STOPPED` | Подтверждённое отсутствие active scheduler | Только если **все поддерживаемые каналы запуска enroll-нуты в lease** (§4.4, §5.1) и проверка lease успешна (свободен); нет local/external владельцев; heartbeat либо `MISSING`, либо `STALE` при подтверждённо `DEAD` процессе; lease probe вернул «свободен/не удерживается»; нет legacy-следов без подтверждённой остановки; нет CONFLICT/UNKNOWN. Если хотя бы один канал не покрыт lease или probe не удался — `UNKNOWN`, не `STOPPED`. Явный stopped-marker — дополнительное подтверждение, не замена проверки lease. |
| `STALE` | Heartbeat устарел, но процесс существует | Heartbeat `STALE`; процесс `ALIVE`; ровно один владелец; отсутствие свежего подтверждения работы. Не означает остановку; Start запрещён. |
| `UNKNOWN` | Недостаточно достоверных данных | Любая неопределённость: heartbeat FRESH + процесс DEAD/UNKNOWN (противоречие), heartbeat STALE + процесс UNKNOWN/DEAD-неподтверждённый, heartbeat MISSING + процесс ALIVE/UNKNOWN, ошибка проверки PID, отсутствие identity/lease, неподтверждённый ownership, clock skew. Start запрещён; Stop чужого/неподтверждённого запрещён. |
| `CONFLICT` | Обнаружены два и более активных scheduler | Одновременно есть local-владелец и external-владелец, либо два разных instance_id/lease-владельца, либо legacy-процесс без lease рядом с новым active. Автоматического разрешения нет. Start и Stop (автоматический/одиночный UI) запрещены; только ручное вмешательство оператора. |

**Главное правило:** `STALE` и `UNKNOWN` никогда не превращаются в `STOPPED` автоматически. `STOPPED` требует достоверного подтверждения отсутствия scheduler, а не просто отсутствия свежего heartbeat.

### 4.2. Таблица решений (heartbeat × процесс × владение/lease)

| Heartbeat | Процесс | Lease/владелец | Состояние | Start разрешён? | Stop через локальный UI? |
|---|---|---|---|---|---|
| FRESH | ALIVE | один подтверждённый local/worker | `RUNNING` | Нет | Только own local / managed owner |
| FRESH | ALIVE | external/docker (unmanaged) | `RUNNING` (external) | Нет | Нет |
| FRESH | ALIVE | lease отсутствует/не совпадает (legacy) | `UNKNOWN` (legacy_no_lease; не STOPPED; CONFLICT при наличии второго) | Нет | Нет (fail closed; legacy не убивается через UI) |
| FRESH | N/A (docker) | lease активен, owner подтверждён | `RUNNING` (external/docker) | Нет | Нет (UI никогда не останавливает docker) |
| FRESH | N/A (docker) | lease отсутствует/не подтверждён | `UNKNOWN` (legacy_no_lease/docker_no_lease) | Нет | Нет |
| FRESH | DEAD | — | `UNKNOWN` (свежая метка противоречит мёртвому процессу; не RUNNING) | Нет до проверки/истечения/очистки по правилам S2 | Нет kill; только cleanup при доказанном отсутствии |
| FRESH | UNKNOWN | — | `UNKNOWN` | Нет | Нет |
| STALE | ALIVE | один подтверждённый владелец (local/managed) | `STALE` | **Нет** | Managed owner — только явное ручное подтверждение по §6.2; local — только local; unmanaged — нет |
| STALE | ALIVE | legacy без lease (worker/in_app) | `STALE` (legacy_no_lease) | **Нет** | Нет через UI (нет instance identity); только оператор вне UI |
| STALE | DEAD | lease свободен **и все каналы enroll-нуты**, owner отсутствует | `STOPPED` | Да, только через явный Start | cleanup, без kill |
| STALE | DEAD | lease удерживается/неизвестен, probe неуспешен или есть не-enroll канал | `UNKNOWN` | Нет | Нет |
| STALE | UNKNOWN | — | `UNKNOWN` | **Нет** | Нет |
| MISSING | ALIVE | подтверждённый владелец/lease | `UNKNOWN` (нет свежести; процесс есть) | Нет | **Нет** (UNKNOWN → stop запрещён; только ручное решение оператора) |
| MISSING | ALIVE | legacy/нет lease | `UNKNOWN` (возможен legacy-процесс; не STOPPED) | Нет | Нет |
| MISSING | DEAD/N/A | lease свободен, все каналы enroll-нуты, нет владельцев | `STOPPED` | Да, через явный Start | cleanup |
| MISSING | UNKNOWN | — | `UNKNOWN` | Нет | Нет |
| Любой | Любой | >1 активных владельца (local+external или 2 instance) | `CONFLICT` | **Нет** | Нет авто-остановки |
| Некорректная метка/будущее время | Любой | — | `UNKNOWN` | Нет | Нет |

Примечание для `docker`: если policy S2 утверждает, что heartbeat из контейнера является self-report и хост не может проверить PID, то `FRESH + источник docker + lease active + owner подтверждён` может давать `RUNNING` при `process_state=N/A`; при `STALE`/`MISSING` — `STALE`/`UNKNOWN`, но не `STOPPED` без подтверждения контейнера/lease. Это отдельное правило должно быть явно закреплено в S2 и покрыто тестами.

### 4.3. Переходы состояний

| Из | Событие | В | Условие/примечание |
|---|---|---|---|
| STOPPED | Start (local или spawned worker) | STARTING (внешне UNKNOWN) | Атомарно под shared lease; lease захвачен, launch записан; первый heartbeat ещё не пришёл |
| STARTING | Первый валидный heartbeat + identity/lease совпали | RUNNING | Для local — подтверждён живой thread/instance; для worker/docker — FRESH + identity/lease |
| STARTING | Ошибка/выход до heartbeat | STOPPED или UNKNOWN | Если процесс подтверждённо завершился и lease освобождён — STOPPED; если статус неизвестен — UNKNOWN |
| RUNNING | Age heartbeat > 15 мин, процесс ALIVE | STALE | Автоматический переход; Start запрещён |
| RUNNING | Процесс DEAD + lease освобождён/остановлен | STOPPED | Только при достоверном подтверждении отсутствия второго scheduler |
| RUNNING | Ошибка проверки PID | UNKNOWN | Не DEAD и не STOPPED |
| RUNNING | Обнаружен второй local/external | CONFLICT | Без автоматической остановки |
| STALE | Heartbeat снова FRESH, процесс/identity ALIVE | RUNNING | Автоматическое восстановление наблюдения |
| STALE | Процесс DEAD, lease свободен | STOPPED | Подтверждённое отсутствие; без авто-рестарта |
| STALE | Ошибка проверки | UNKNOWN | — |
| UNKNOWN | Появилось достоверное подтверждение RUNNING | RUNNING | Свежий heartbeat + identity + lease |
| UNKNOWN | Подтверждено отсутствие всех владельцев и lease | STOPPED | Только после явной проверки; не по таймауту |
| CONFLICT | Оператор/внешнее вмешательство устранило лишний процесс | RUNNING/STOPPED/UNKNOWN | Приложение не выбирает и не убивает само |
| Любое | Start | запрещён | Если текущее состояние не STOPPED |

**STARTING** не является отдельным публичным состоянием в API S4 (если не согласовано отдельно); до первого heartbeat это `UNKNOWN` с причиной `starting`. В UI может отображаться как «Запускается… UNKNOWN».

### 4.4. Доказательство отсутствия (STOPPED) и legacy migration gate

**STOPPED нельзя доказать отсутствием lease, если часть каналов запуска ещё не участвует в lease.** Поэтому:

1. **Полнота покрытия.** `STOPPED` допустим только после того, как все поддерживаемые launch-каналы (local in-process, UI `spawn_worker`, `start_dev.ps1`, ручной CLI `run_scheduler`, Docker scheduler) **enroll-нуты в один и тот же shared lease** и startup guard каждого канала проверяет/захватывает его. До этого любой не-enroll канал считается возможным активным кандидатом → состояние `UNKNOWN`, Start запрещён.
2. **Probe lease обязателен.** Если проверка shared lease недоступна/таймаут/ошибка → `UNKNOWN`, не `STOPPED`; отсутствие данных о lease не доказывает отсутствие процесса.
3. **Legacy-следы.** Пока действует legacy-процесс без lease, доказательством его присутствия являются: строка heartbeat `market_data_scheduler` любого возраста (в т.ч. STALE), существующий `memory/scheduler_worker.json`, либо PID из heartbeat/launch, который OS-проверка подтверждает как относящийся к scheduler/worker. Любой такой признак **запрещает** объявлять `STOPPED` и разрешать Start; legacy-процесс не считается отсутствующим только потому, что нет lease/новой записи.
4. **Правило для legacy:** FRESH/STALE/любой heartbeat без lease → `UNKNOWN`/`STALE` (с `reason_code=legacy_no_lease`), Start запрещён; legacy worker не останавливается через новый UI (нет instance identity для защиты от PID reuse) — только оператор вне UI. `STOPPED` возможен только после подтверждённой остановки legacy-процесса (heartbeat/launch очищены/переведены в stopped, PID подтверждённо DEAD) и успешной проверки shared lease.
5. **Порядок миграции (обязательное условие S2/S5):** нельзя включать новый lease-aware launcher/guard в эксплуатацию, пока рабочие legacy-каналы могут продолжать работать без lease. Допустимый rollout: (a) остановить/перевести legacy worker оператором, (b) выпустить lease-aware код и startup guard во всех каналах, (c) проверить, что старые CLI/скрипты/Docker используют тот же launcher/lease, (d) только после этого разрешить `STOPPED` от shared lease. Во время окна миграции любые legacy-следы → `UNKNOWN`, автоматического kill/restart нет.
6. **Docker + host.** Если в Docker нельзя гарантировать тот же shared lease, что и на Windows-хосте, топология «host scheduler + Docker scheduler одновременно» должна быть запрещена на уровне развёртывания (deployment guard/конфигурация), а до этого эффективное состояние — `UNKNOWN`, а не `STOPPED`/`RUNNING` по одному heartbeat.

---

## 5. Правила запуска (Safety Rules)

1. **Единый lifetime-lease.** Любой scheduler — local in-process, UI-запущенный worker, `start_dev.ps1`, ручной `manage.py run_scheduler`, Docker — перед выполнением цикла обязан захватить один общий межпроцессный lease (с уникальным `instance_id`, `source`, `owner`, `pid`/идентификатор процесса). Lease удерживается всё время жизни процесса и автоматически освобождается ОС при аварии. Это основной механизм взаимного исключения, а heartbeat — только наблюдаемость.
   - **Один локальный lock-файл недостаточен.** Файл `memory/scheduler_worker.lock`/`msvcrt`/`flock` не разделяется между Windows-хостом и Linux-контейнером Docker и не гарантирует взаимное исключение между разными способами запуска. S2 обязан выбрать shared lease, видимый всем задействованным средам (Windows-процессы, web-процессы, CLI, Docker), либо явно запретить несовместимую топологию. Это открытое блокирующее решение **D1** (§5.1).
2. **Start только из STOPPED.** Перед созданием процесса/потока все пути (`start_loop`, `spawn_worker`, legacy `ensure_scheduler_running`, CLI/startup Docker, `start_dev.ps1`) вызывают единый effective-state и пытаются атомарно захватить lease. Если state ∈ {RUNNING, STALE, UNKNOWN, CONFLICT}, запуск запрещается (API 409/ошибка старта), процесс не создаётся.
3. **Повторная проверка под lock.** Проверка состояния и захват lease должны быть атомарны в одном критическом сечении. Два одновременных Start не могут оба увидеть STOPPED и запуститься; проигравший получает отказ и не спавнит процесс.
4. **Fail closed при неопределённости.** STALE, UNKNOWN, ошибка PID, отсутствие identity, будущая/нечитаемая метка, неизвестный owner — всегда запрет запуска. Таймаут сам по себе не является подтверждением остановки.
5. **Никакого авто-рестарта.** Приложение не перезапускает scheduler автоматически ни при stale, ни при dead, ни при рестарте web-процесса. Восстановление — только явный Start после перехода state в STOPPED.
6. **Никаких kill/stop для запуска.** Старый процесс не завершается ради запуска нового; при сомнении — CONFLICT/UNKNOWN и ручное решение оператора.
7. **Ownership обязателен.** StartWorker создаёт launch-запись с `instance_id` и передаёт его worker; heartbeat worker содержит тот же `instance_id`. Запуск без соответствующего lease/identity не считается подтверждённым.
8. **Все точки входа равноправны.** Скрипт, CLI и Docker не обходят lease; если они не умеют его удерживать, они должны получать отказ или работать только через новый единый launcher (решение по миграции — S2). До enrolment всех каналов действует legacy gate §4.4.
9. **Не менять heartbeat-интервал/порог 15 минут, расписание и бизнес-цикл scheduler** без отдельного согласования.

### 5.1. Требования к shared lease и открытое решение D1

**D1 (блокирующее решение для S2): конкретная реализация shared lease не выбрана в S1.** Требования к любому варианту:

- **Область видимости:** lease должен быть общим и атомарным для всех сред, где может работать scheduler: несколько web-процессов Windows, in-process thread, UI-detached worker, `scripts/start_dev.ps1`, ручной CLI на хосте и Docker-контейнер (если Docker-топология поддерживается). Локальный файл на хосте не удовлетворяет требованию для Docker.
- **Lifetime:** удерживается от до запуска первого цикла до завершения процесса; освобождается автоматически при падении/убийстве процесса (OS-owned lock или эквивалентный механизм с подтверждаемой смертью владельца).
- **Безопасность при таймауте:** нельзя освобождать lease просто по истечении TTL heartbeat, пока процесс может быть жив (иначе возвращается исходный баг stale→второй scheduler). Допустим только OS-managed lock, либо DB-lease с fencing/identity и правилом fail-closed, не позволяющим второму владельцу стартовать при неуверенности.
- **Atomic acquire + recheck:** захват lease и финальная проверка effective state — в одном критическом сечении; после захвата записывается запись владельца (`instance_id`, `source`, `owner`, `pid`, start identity), которую видит effective state.
- **Docker:** либо shared lease в общей БД/хранилище с поддержкой обеих сред, либо явный deployment guard, запрещающий одновременный host + Docker scheduler. Вариант «один файл на Windows + отдельный контейнер без общей блокировки» запрещён.
- **Допустимые варианты для обсуждения в S2:** (A) OS file lock на общем volume при доказанной поддержке всеми средами; (B) PostgreSQL advisory/session lock или transactional lease row в общей canonical БД с fencing (только если все среды используют одну БД); (C) ограничение поддерживаемых топологий и запрет смешанного развёртывания. Выбор + доказательство атомарности/освобождения при crash — отдельный артефакт S2 до кода.

---

## 6. Правила остановки и ownership

1. **Local stop** останавливает только локальный in-process loop текущего web-процесса/владельца; external worker не затрагивается. Если effective state = CONFLICT/UNKNOWN, local stop не должен маскировать второй процесс.
2. **Managed worker stop** (`stop_worker`):
   - разрешён только если launch-файл, shared lease и heartbeat указывают на одного и того же владельца: совпадают `instance_id`, `source='worker'`, `pid`, и проверка identity процесса (instance token и/или process start time) подтверждает `ALIVE` именно этого экземпляра;
   - PID reuse проверяется по identity (instance token и/или время старта); несовпадение identity → процесс не убивается;
   - при `UNKNOWN` проверке PID — остановка запрещена (fail closed);
   - при `DEAD` — процесс не убивается, допускается только очистка устаревших записей после подтверждения, что нет другого владельца и lease свободен;
   - **Правило STALE + ALIVE (зафиксировано):** для managed worker при `STALE` heartbeat, подтверждённом `ALIVE` процессе и полном совпадении ownership/identity (`instance_id`, pid, start identity, launch+lease) остановка **разрешена только как явное ручное действие оператора** (кнопка с подтверждением, не автоматически). Свежесть heartbeat не требуется для остановки, потому что она подтверждает активность, а не ownership; для kill достаточно доказанного ownership/identity и живого процесса. При этом Start остаётся запрещён, state остаётся `STALE`; после kill обязательно проверить `DEAD` и освобождение lease; если проверка/остановка не подтвердились — state `UNKNOWN`/`CONFLICT`, без автоматического повтора kill;
   - для `MISSING heartbeat + ALIVE`: состояние `UNKNOWN`, UI-остановка запрещена (требуется ручное внешнее решение оператора); 
   - legacy worker без `instance_id`/lease через UI не останавливается никогда (нельзя доказать защиту от PID reuse);
   - external worker без launch-файла и docker не останавливаются через UI никогда.
3. **Запрет kill по одному PID.** `taskkill`/SIGTERM выполняется только после проверки identity и ownership; при сомнении — отказ и сообщение оператору.
4. **Остановка не удаляет доказательства.** После остановки фиксируется stopped-маркер/lease cleanup; heartbeat не должен выглядеть FRESH для нового запуска без нового instance.
5. **UI**: для unmanaged external/docker кнопка остановки отсутствует; для local — только локальная остановка; для managed worker — только при подтверждённом ownership; при `STALE + ALIVE managed` допустима отдельная кнопка ручной остановки с confirm-диалогом; при `UNKNOWN`/`CONFLICT` UI показывает причину и не предлагает опасных действий.

---

## 7. Инварианты

- **I1 (Single scheduler):** в любой момент времени не более одного live scheduler-владельца (local или external) удерживает scheduler lease; lease обязателен для всех поддерживаемых launch-каналов и видим во всех средах (D1).
- **I2 (No start without proof):** переход в STARTING/RUNNING возможен только из STOPPED при атомарно захваченном lease; из STALE/UNKNOWN/CONFLICT старт невозможен.
- **I3 (No false stop):** STALE/UNKNOWN/ошибка PID/отсутствие heartbeat никогда не отображаются и не интерпретируются как STOPPED без независимого подтверждения (lease probe успешен и свободен, все launch-каналы enroll-нуты, отсутствие подтверждённого процесса/владельца и legacy-следов).
- **I4 (No pid-only identity):** PID сам по себе не является доказательством ownership/liveness; обязательна identity-сверка (instance token и/или process start time), чтобы исключить PID reuse.
- **I5 (No foreign kill):** локальный UI никогда не завершает чужой, manual-external или docker scheduler; managed stop — только с доказанным совпадением ownership.
- **I6 (Tri-state process):** результат проверки процесса — ALIVE / DEAD / UNKNOWN; ошибка проверки не сворачивается в DEAD.
- **I7 (Single effective state):** все API/UI используют одну функцию effective state (или один согласованный источник); `running` не может означать одновременно локальный флаг и «внешний активен» в разных endpoint без явной семантики.
- **I8 (Heartbeat observability only):** heartbeat freshness сообщает о свежести отчёта, но не заменяет lease и не подтверждает процесс при worker; взаимное исключение обеспечивает lease.
- **I9 (No auto recovery):** нет автоматического restart/stop при stale/unknown/crash; CONFLICT и UNKNOWN требуют явного решения.
- **I10 (No business changes):** не меняются расписания, интервалы heartbeat, бизнес-задачи scheduler, сигнальная/торговая логика, стратегии, scoring, БД-модели без отдельного согласования.
- **I11 (Crash safety):** аварийное завершение worker/local автоматически освобождает lease ОС; оставшиеся heartbeat/launch-файлы не блокируют навсегда, но и не позволяют старт, пока не подтверждено отсутствие живого владельца.
- **I12 (Multi-process consistency):** состояние shared lease/heartbeat/identity читается из общего хранилища; in-memory `_state` одного web-процесса не является источником истины для effective state.
- **I13 (Legacy safety during rollout):** старые heartbeat/launch-файлы читаемы; любой legacy-след (heartbeat любого возраста, launch-файл или подтверждённый PID) без lease запрещает STOPPED и Start (UNKNOWN/STALE, `legacy_no_lease`), не объявляет старый процесс отсутствующим и не убивается через новый UI; переход к STOPPED по lease возможен только после enrolment всех каналов и подтверждённой остановки legacy-процесса.

---

## 8. Целевая семантика полей API (для S4, не реализуется в S1)

Целевые поля для обоих endpoint после согласования (конкретные имена и совместимость — S4):

| Поле | Значение |
|---|---|
| `state` | `RUNNING` / `STOPPED` / `STALE` / `UNKNOWN` / `CONFLICT` — единое effective state |
| `running` | `true` только при `state == RUNNING` (подтверждённая работа), обратная совместимость по смыслу |
| `active` | `true` при наличии активного scheduler (как минимум `RUNNING`/`STALE`/`CONFLICT`; точная матрица согласуется в S4) |
| `local` | `true` если обнаружен/активен локальный in-process scheduler |
| `external` | `true` если обнаружен/активен внешний scheduler (worker/docker) |
| `owner` | `local` / `managed_worker` / `external_worker` / `docker` / `none` (если согласовано) |
| `process_state` | `ALIVE` / `DEAD` / `UNKNOWN` / `N/A` |
| `heartbeat_state` | `FRESH` / `STALE` / `MISSING` |
| `heartbeat_age_seconds` | возраст heartbeat (секунды) или `null` |
| `reason` / `reason_code` | машиночитаемая причина UNKNOWN/STALE/CONFLICT для UI и логов |
| `can_start` / `can_stop` | вычисляемые backend capabilities для UI (если согласовано в S4; UI не должен сам угадывать) |

До S4 существующие поля не переименовываются и не удаляются; изменение контракта — только по отдельному согласованию.

---

## 9. Тестовые сценарии (для S3)

Тестирование только в изолированном окружении/с mocked PID/lease; рабочие scheduler-процессы и рабочая БД не используются для опасных проверок.

| # | Сценарий | Ожидаемое поведение |
|---|---|---|
| 1 | Local scheduler работает | state RUNNING, local=true, external=false, start запрещён, local stop доступен владельцу |
| 2 | External worker: FRESH heartbeat + ALIVE PID + lease | state RUNNING (external), start запрещён, UI не предлагает local stop |
| 3 | External worker: STALE heartbeat + ALIVE PID | state STALE, start запрещён (409), нет автоматического kill/restart |
| 4 | STALE heartbeat + process UNKNOWN (ошибка PID/tasklist timeout) | state UNKNOWN, start запрещён, не STOPPED |
| 5 | FRESH heartbeat + PID DEAD | не RUNNING (UNKNOWN по матрице); нет ложного RUNNING; start запрещён до разрешения |
| 6 | Нет heartbeat + process UNKNOWN | state UNKNOWN, start запрещён |
| 7 | Heartbeat FRESH + process DEAD + lease свободен + нет др. владельцев | `UNKNOWN` (противоречие heartbeat/процесс), не RUNNING; Start запрещён; cleanup только после подтверждения отсутствия владельца |
| 8 | Heartbeat MISSING + lease свободен + все launch-каналы enroll-нуты + подтверждено отсутствие процессов | STOPPED, явный Start разрешён |
| 9 | Два одновременных Start (threads/processes, PostgreSQL + Windows) | не более одного worker; один success, второй 409/отказ; lease один |
| 10 | Local + external одновременно | CONFLICT, без автоматического stop/kill; Start/Stop запрещены до ручного решения |
| 11 | Ошибка проверки PID (OSError/timeout/пустой вывод) | process_state UNKNOWN, state UNKNOWN, start запрещён; никогда не DEAD/STOPPED |
| 12 | PID reuse: старый heartbeat PID совпал с новым чужим процессом | identity mismatch; чужой процесс не убивается; не RUNNING; state UNKNOWN/CONFLICT по правилам S2; start fail-closed |
| 13 | Аварийное завершение worker (kill -9/crash) | lease автоматически освобождается ОС; heartbeat stale; новый Start разрешён только после подтверждения отсутствия владельца и без автоматического restart |
| 14 | Устаревший/битый lock-файл после crash | не считается live lease; не блокирует навсегда; старый heartbeat сам по себе не разрешает Start при неопределённости |
| 15 | stop_worker с несовпадающим launch PID/instance_id/source | 409/отказ; процесс не убивается |
| 16 | stop unmanaged external/docker/local чужого web-процесса | запрещено/недоступно в UI; процесс не затрагивается |
| 17 | Stop при process UNKNOWN | запрещён, сообщение оператору |
| 18 | Start после stale heartbeat, старый процесс действительно жив | запрещён по lease/PID/identity; второй процесс не создаётся |
| 19 | Будущая/нечитаемая timestamp heartbeat | не FRESH; state UNKNOWN; Start запрещён |
| 20 | Несколько web-процессов: local loop в первом, второй видит RUNNING | второй Start запрещён; общий lease/state согласован |
| 21 | Legacy worker без lease (переходный период): старый heartbeat, launch или живой PID | `UNKNOWN`/`STALE` с `legacy_no_lease`, никогда не STOPPED и не RUNNING; Start заблокирован; UI не убивает legacy-процесс |
| 22 | Heartbeat-константы/расписание/бизнес-цикл | diff отсутствует; существующие scheduler-задачи и интервалы не изменены |
| 23 | Хотя бы один launch-канал не enroll-нут в lease | STOPPED от absence-of-lease запрещён → `UNKNOWN`; Start заблокирован даже при пустом heartbeat |
| 24 | Windows host scheduler + Docker scheduler / общий lease недоступен | если lease не виден обеим средам и нет deployment guard — `UNKNOWN`, второй запуск запрещён; при общем lease — второй старт отклонён lease-механизмом |
| 25 | `STALE` heartbeat + `ALIVE` managed worker + полный ownership/identity | state `STALE`, Start запрещён; ручной Stop с confirm разрешён по §6.2; без confirm/identity mismatch/UNKNOWN PID — отказ; после stop проверить DEAD+lease release |
| 26 | Lease holder аварийно упал (crash/kill -9) | lease освобождён ОС; не считается удерживаемым; Start только после подтверждения отсутствия legacy/старого процесса, без авто-рестарта |
| 27 | Lease механизм и identity token: D1/D2 проверка | S2 не начинается без утверждённого shared lease, покрывающего все среды; file-only lock отклонён |

---

## 10. Открытые решения для S2

1. **D1 (блокирующее, §5.1):** выбор механизма shared lifetime-lease, покрывающего Windows web-процессы, local loop, CLI/`start_dev.ps1`, UI-spawn worker и Docker; без него безопасная реализация не начинается. Локальный file-lock как единственный механизм отклонён.
2. **D2 (блокирующее):** формат process identity против PID reuse (instance token, process start time или комбинация) и способ его записи в heartbeat/launch/lease без новых зависимостей или с согласованными зависимостями.
3. **D3:** политика Docker-источника (RUNNING по FRESH heartbeat + shared lease при process_state=N/A, либо Docker вне поддерживаемой одновременной топологии).
4. **D4:** процедура rollout legacy-воркера без остановки рабочих процессов (enrolment gate §4.4); до неё любые legacy-следы fail-closed.
5. **D5:** точные имена/состав новых полей API и обратная совместимость (S4), включая `can_start`/`can_stop`.
6. **D6:** технический выбор способа проверки процесса с трёхзначным результатом (ALIVE/DEAD/UNKNOWN) на Windows/Linux и обработка permission denied/timeout.

---

## 11. Этапы после S1 (не начаты)

- **S2 — Isolated implementation:** реализация трёхзначной проверки PID, identity/instance token, lifetime lease, единого effective-state, атомарного start guard, ownership stop — только в отдельной ветке и изолированном окружении, после утверждения S1 и закрытия D1–D6.
- **S3 — Concurrency & failure testing:** сценарии таблицы §9, включая PostgreSQL multi-process и Windows PID/timeout/PID reuse.
- **S4 — API consistency:** согласование полей `state/running/active/local/external/process_state/heartbeat_age_seconds` в `/api/system/services/` и `/api/signals/live/` с обратной совместимостью.
- **S5 — UI integration & controlled verification:** `/overview/`, `/signals/` показывают согласованные состояния и capabilities; рабочие процессы не трогаются без отдельного разрешения.

## 12. Явно вне S1

- никаких изменений кода, шаблонов, API, БД, миграций, scheduler-циклов, расписаний, heartbeat-интервалов, порогов 15 минут;
- никаких запусков/остановок процессов scheduler;
- никакой реализации Task 10.1, задач 11/12, Carry-оптимизации, LIQUIDITY_HUNTER, Capacity Hardening, торговой логики.
