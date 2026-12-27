# PAPER — процедура запуска и остановки (PHASE B, этап F)

**Статус компонента:** PAPER-1 (`apps/strategies/portfolio_paper.py`) — compute-on-read,
read-only. Отдельного демона, scheduler'а и процесса у PAPER **нет**: PAPER считается
в момент запроса к странице или API и ничего не пишет в БД.

**Границы:** ни одна команда ниже не запускает LIVE, Advisor, execution, scheduler,
не меняет `.env`, не выполняет production-миграции и не пишет в production-БД,
если явно не выбран production `DATABASE_PATH`.

---

## 1. Необходимые настройки

PAPER читает настройки из окружения (или `.env`, который в этой фазе **не изменяется**):

| Переменная | Назначение | Значение по умолчанию |
|---|---|---|
| `DB_ENGINE` | `sqlite` \| `postgres` | `sqlite` |
| `DATABASE_PATH` | файл SQLite (относительно корня репозитория) | `db.sqlite3` (production) |
| `POSTGRES_DB/USER/PASSWORD/HOST/PG_PORT` | подключение к PostgreSQL | `crypto_combine` / … / `127.0.0.1:5432` |

**Правило fail-closed для PAPER-запуска:** для любого демонстрационного или
проверочного запуска `DATABASE_PATH` обязан указывать на **disposable**-файл
(например `paper_disposable.sqlite3`) либо на отдельную тестовую БД PostgreSQL.

---

## 2. Команды запуска (PowerShell, из корня репозитория)

### 2.1 Проверка готовности кода

```powershell
.venv\Scripts\python.exe manage.py check
.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.venv\Scripts\python.exe manage.py showmigrations strategies --skip-checks
```

Ожидается: `System check identified no issues (0 silenced)`,
`No changes detected`, цепочка `0017 … 0029` без файла `0022`.

### 2.2 Проверка подключения к БД (read-only)

```powershell
.venv\Scripts\python.exe manage.py shell -c `
  "from django.db import connection; connection.ensure_connection(); \
   print('DB OK ->', connection.settings_dict['NAME'])"
```

Для disposable-окружения сначала задать переменные:

```powershell
$env:DATABASE_PATH = "paper_disposable.sqlite3"     # disposable SQLite
# либо PostgreSQL:
$env:DB_ENGINE = "postgres"; $env:POSTGRES_HOST = "127.0.0.1"
$env:POSTGRES_PORT = "5433"; $env:POSTGRES_USER = "nautilus_e2e"
$env:POSTGRES_PASSWORD = "nautilus_e2e"; $env:POSTGRES_DB = "nautilus_e2e"
```

### 2.3 Подготовка БД (только disposable / только с отдельного разрешения)

```powershell
.venv\Scripts\python.exe manage.py migrate --noinput
```

> Production-миграции и восстановление `db.sqlite3` в этой фазе **запрещены**
> и требуют отдельного решения оператора.

### 2.4 Запуск PAPER (веб-контур)

```powershell
.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000 --skip-checks
```

Открыть в браузере:

- `/portfolios/` — read-only страница портфелей с PAPER-снапшотами;
- `/api/portfolios/<id>/paper/` — JSON: positions, trades, equity_curve, metrics;
- `/api/portfolios/allocate/` — POST-распределение (нужен вход +
  право `strategies.add_portfolio` + `confirm=true`).

### 2.5 Сквозной self-test PAPER (без браузера)

```powershell
$env:DATABASE_PATH = "paper_e2e_disposable.sqlite3"
.venv\Scripts\python.exe manage.py migrate --noinput
.venv\Scripts\python.exe scripts\paper_e2e_demo.py
```

Ожидается: `RESULT: 22/22 checks passed`, код возврата `0`.

---

## 3. Проверка состояния после запуска

1. `GET /portfolios/` → HTTP 200, разделы портфелей, у каждого — equity curve.
2. `GET /api/portfolios/<id>/paper/` → HTTP 200, `metrics.periods > 0`,
   `equity_curve` непустой; для портфеля без данных — HTTP 400 c текстом
   fail-closed («PAPER data unavailable» / «only N common observations < 30»).
3. KPI обзора (`portfolio_kpis`) — `paper_errors` отражает число портфелей
   с непригодными данными, страница при этом не падает.
4. Количество строк в таблицах приложения `execution` **не изменилось**.

---

## 4. Остановка

1. Остановить `runserver` (Ctrl+C в терминале) либо завершить процесс Python
   по PID слушателя `127.0.0.1:8000`.
2. Убедиться, что других процессов PAPER/Django не осталось:
   `Get-Process python* | Format-Table Id, ProcessName, StartTime`.
3. Остановка scheduler'а и прочих фоновых служб в рамках PAPER не требуется —
   они PAPER'у не принадлежат и этой фазой не запускаются.

---

## 5. Проверка отсутствия реального execution

Выполняется после любого запуска:

```powershell
.venv\Scripts\python.exe manage.py shell -c `
  "from django.apps import apps; \
   print({m._meta.label: m.objects.count() \
           for m in apps.get_app_config('execution').get_models()})"
```

Ожидается, что счётчики равны значениям **до** запуска PAPER. PAPER-снапшот
физически не содержит вызовов order/execution/scheduler — это подтверждено
тестами `tests_paper_1`, `tests_portfolios`, `tests_b2_6` и сценарием
`scripts/paper_e2e_demo.py` (check «execution tables unchanged»).

---

## 6. Действия при ошибках

| Симптом | Причина | Действие |
|---|---|---|
| `malformed database schema … invalid rootpage` | production `db.sqlite3` повреждена | **не восстанавливать самостоятельно**; решение по восстановлению принимает оператор (см. решение по SQLite) |
| `Refused: DATABASE_PATH … production database` | self-test направлен на production-БД | задать disposable `DATABASE_PATH` |
| `PAPER data unavailable (fail-closed)` | нет наблюдений / <30 общих баров / NaN | проверить наличие `StrategyReturnObservation` за 720 баров; не «чинить» подгонкой данных |
| `InsufficientOverlapError: only N common observations < 30` | окна стратегий не пересекаются | выровнять окна наблюдений или исключить стратегию |
| `QuantitativeGateError` (DSR/ResearchGate) | участник не проходит P13 | не обходить gate: заменить стратегию или пересмотреть исследование отдельным решением |
| `ConstraintViolationError … infeasible (C-04)` | N × max_weight < 1 | подобрать допустимые min/max_strategies и const_weight_max |
| HTTP 400 на `/api/portfolios/<id>/paper/` | доменное ограничение | это штатный fail-closed, портфель не трогать |
| `TemplateResponse`/страница пустая в `/signals/?fragment=moves` | account.pk ≠ 1 (`panel()` требует primary bybit-счёт) | известная особенность PG-прогона тестов, к PAPER отношения не имеет |

---

## 7. Что запрещено без отдельного разрешения оператора

LIVE-торговля, реальные ордера, Advisor, production execution, production
миграции, восстановление/замена `db.sqlite3`, изменение `.env`, запуск
scheduler'а, изменение heartbeat/lease, P13/DSR-порогов, математических
спецификаций, B1, Git-операций.

**Разрешение на PAPER не является разрешением на LIVE.**
