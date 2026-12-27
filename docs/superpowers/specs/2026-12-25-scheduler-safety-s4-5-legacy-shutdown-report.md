# Scheduler Safety S4.5 — Legacy Scheduler Trees Controlled Shutdown Report

**Дата:** 2026-12-25  
**Статус:** **PASS — BOTH TREES STOPPED**  
**Scope:** только остановка двух согласованных legacy process trees + read-only проверки. Других production-действий не выполнялось.

---

## A. Итог

**PASS — BOTH TREES STOPPED**

- Tree A (`26784` worker, `29300` wrapper) остановлен и подтверждён.
- Tree B (`24736` worker, `22620` wrapper) остановлен и подтверждён.
- Оставшихся процессов `manage.py run_scheduler` — **0**.
- Replacement/новые scheduler processes не обнаружены.
- Production DB целая (`integrity_check=ok`, `foreign_key_check=0`, schema без изменений).
- Backup доступен, SHA256 совпадает.
- `.env`, memory-файлы, heartbeat, launch metadata и lock-файлы не изменялись/не очищались.
- Миграции, enrollment, запуск scheduler, restore/cleanup не выполнялись.

---

## B. Таблица процессов

| PID | Role | Identity verified | Termination method | Exit confirmed |
|---:|---|---|---|---|
| 26784 | Tree A worker (`uv python manage.py run_scheduler`) | Да: CIM metadata + `probe_process` ALIVE, `win:filetime:134426277335421108`, created `2026-12-24T23:15:33.542110Z` (local `02:15:33 MSK`), parent 29300 | Graceful `taskkill /PID 26784` rc=1 (процесс требует `/f`); после повторной identity-проверки targeted `taskkill /PID 26784 /F` rc=0 в `13:42:46.245070Z` | Да: probe `DEAD/exited` `13:42:48.746598Z`, финально `DEAD/exited` |
| 29300 | Tree A wrapper (`.venv\Scripts\python.exe manage.py run_scheduler`) | Да: `win:filetime:134426277333877302`, created `2026-12-24T23:15:33.387730Z`, parent 26532 (dead) | Не отправлялась: wrapper завершился естественно после завершения worker; PID отсутствовал в проверке `13:42:48.746598Z` | Да: probe `DEAD/exited`, отсутствует |
| 24736 | Tree B worker (`uv python manage.py run_scheduler`) | Да: `win:filetime:134426634940478662`, created `2026-12-25T09:11:34.047866Z` (local `12:11:34 MSK`), parent 22620 | Graceful `taskkill /PID 24736` rc=1 (требуется `/f`); после повторной identity-проверки targeted `taskkill /PID 24736 /F` rc=0 в `13:44:57.882659Z` | Да: probe `DEAD/exited` `13:45:00.331024Z`, финально `DEAD/exited` |
| 22620 | Tree B wrapper (`.venv\Scripts\python.exe manage.py run_scheduler`) | Да: `win:filetime:134426634940098223`, created `2026-12-25T09:11:34.009822Z`, parent 26532 (dead) | Не отправлялась: wrapper завершился естественно после завершения worker; PID отсутствовал в проверке `13:45:00.331024Z` | Да: probe `DEAD/exited`, отсутствует |

Identity проверялась через Win32 CIM (PID/PPID/executable/cmdline/creation/owner) + `scheduler_safety.process.probe_process(expected_identity, host_id)`. PID не использовался как единственный идентификатор. Все четыре процесса были живы на preflight, owner `WIN-GV5029AIISU\user`, command `manage.py run_scheduler`, ожидаемые parent-child связи подтверждены.

---

## C. Хронология (UTC)

| Событие | UTC timestamp |
|---|---|
| Начало S4.5.0/preflight read-only | `2026-12-25T13:39:46.554268Z` (Python check `13:39:46.802570Z`) |
| Preflight decision: PASS (4 PID live, identity OK, extra scheduler processes = 0) | `~13:39:47Z` |
| Tree A: последняя проверка identity worker 26784 + graceful attempt | `2026-12-25T13:42:16.974635Z` |
| Tree A: повторная проверка identity 26784 + targeted forced stop worker | `2026-12-25T13:42:46.245070Z` |
| Tree A: worker 26784 подтверждён `DEAD/exited`; wrapper 29300 отсутствует | `2026-12-25T13:42:48.746598Z` |
| Tree A: финальная проверка завершения (после 5s ожидания, replacement check) | `2026-12-25T13:43:28.689673Z` |
| Tree B: последняя CIM-проверка 24736/22620 | `2026-12-25T13:44:01.960182Z` |
| Tree B: последняя probe-проверка identity worker 24736 + graceful attempt | `2026-12-25T13:44:28.917224Z` |
| Tree B: повторная probe-проверка identity 24736 + targeted forced stop worker | `2026-12-25T13:44:57.882659Z` |
| Tree B: worker 24736 подтверждён `DEAD/exited`; wrapper 22620 отсутствует | `2026-12-25T13:45:00.331024Z` |
| Финальная read-only проверка (процессы, heartbeat 10s стабильность, DB, hashes, backup) | начало `2026-12-25T13:45:27.979737Z`, конец `2026-12-25T13:45:38.040208Z` |

---

## D. Финальное состояние

- **Scheduler processes:** `remaining_run_scheduler_count=0`; все 4 исходных PID probe `DEAD/exited`; дополнительных/новых `manage.py run_scheduler` процессов нет.
- **Heartbeat:** запись не очищалась и не переписывалась. Последняя legacy запись: `last_seen=2026-12-25 13:41:42.793851 UTC`, `source=worker`, `pid=24736`, `state=running`; lease-поля `instance_id=null`, `fencing_token=null`, `lease_domain_id=null`, `enrollment_version=null`. За 10 секунд наблюдения heartbeat не изменился (`unchanged=True`). `heartbeat_count=1`.
- **Launch metadata:** `memory/scheduler_worker.json` не изменялся: `{"pid": 29704, "started_at": "2026-12-25T09:11:34.007708+00:00"}`, SHA256 `6f6ac3a81b86bc45621c57da3f26375e56e3177d8c282498c545e53ea73a1ae1`, mtime `2026-12-25T14:12:38.295918`.
- **Lock files:** `memory/scheduler_worker.lock` не изменялся, SHA256 `5feceb66ffc86f38d952786c6d696c79c2dbc239dd4e91b46729d73a27fb57e9`, size 1, mtime `2026-12-22T13:36:00.344519`; `memory/scheduler_lease.lock` отсутствует.
- **Production DB (read-only):** `PRAGMA integrity_check = ok`; `PRAGMA foreign_key_check = 0 нарушений`; `schema_version = 115`; `core_schedulerlease` отсутствует; `core` migrations = `['0001_initial']`; `heartbeat_count=1`; `table_count=68`. Schema изменений нет; допустимые writes live legacy workers до остановки не влияли на схему.
- **`.env`:** SHA256 `0c8cd5a39b1626f875d563bbe6fdccfd04558009d7c990a9891d65e8a5630097` — совпадает с baseline; scheduler/lease/enrollment/allow-ключей нет.
- **Memory:** SHA256 `memory/scheduler_worker.json` и `memory/scheduler_worker.lock` совпадают с baseline; не изменялись.
- **Backup:** `D:\qrconsult_backup\nautilus_scheduler_backups\scheduler_safety_backup_20261225T125648Z_eea56cd8\db.sqlite3` существует, размер `1,570,471,936` байт, SHA256 `2aef36a4a9ce0c90a6afd6c60dc95f2952d19552ab3eb181182f091413cdb949` — совпадает; manifest `status=verified`; backup не изменялся/не удалялся.

---

## E. Побочные эффекты

Не затрагивались и не изменялись:

- другие Python/Django процессы: web `runserver` (29288/23316, 3304/29424), `nautilus_mcp.py` (31804/21404), PowerPoint MCP процессы (17324/9208/12184/19188/19312);
- Windows Services, Task Scheduler, WSL/Docker, PostgreSQL/SQLite-related сервисы, другие приложения;
- `.env`, memory-файлы, heartbeat, launch metadata, lock-файлы;
- production DB схема/миграции/lease-таблица;
- backup-файл и manifest;
- никакие новые scheduler/worker/`--once` процессы не запускались.

---

## F. Отклонения / наблюдения

1. Graceful `taskkill /PID` для обоих worker'ов вернул `rc=1` с сообщением, что процесс может быть завершён только с параметром `/f`; после повторной identity-проверки выполнен только targeted `taskkill /PID <pid> /F` для PID 26784 и 24736. Массовых/shutdown по имени команд не использовалось.
2. Оба wrapper-процесса (29300 и 22620) завершились естественно после остановки worker'ов; отдельные команды завершения к ним не применялись, PID отсутствовали при проверках.
3. Heartbeat остался в последнем legacy-состоянии (`pid=24736`, `state=running`, lease fields отсутствуют) — ожидаемо, очистка/архивация не выполнялись; после остановки процессов heartbeat не обновляется.
4. Launch metadata осталась stale (PID 29704 dead) — архив/очистка не выполнялись по условиям задачи.
5. Ошибок чтения/завершения/проверки DB не обнаружено; replacement/новых scheduler процессов не появилось.

---

## G. Следующие действия (НЕ выполнены)

- архивирование stale launch metadata `memory/scheduler_worker.json`;
- архивирование/очистка legacy heartbeat row `core_systemheartbeat` (`market_data_scheduler`);
- migration `core 0002_schedulerlease`;
- staged `.env` configuration (`NAUTILUS_SCHEDULER_LEASE_MODE=sqlite_single_host`, `NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=false`, `NAUTILUS_SCHEDULER_ALLOW_UNGUARDED=0`);
- enrollment (`NAUTILUS_SCHEDULER_ENROLLMENT_COMPLETE=true`);
- controlled `run_scheduler --once`;
- запуск единственного постоянного scheduler owner;
- restore/cleanup backup (не требуется).

**Работа остановлена после создания отчёта. S4.5 продолжение требует отдельного разрешения.**
