# NAUTILUS — PHASE B / B1: Миграции, совместимость БД и план отката
## Дата: 2026-12-26

---

## 1. Обзор миграций

Все миграции B1 **строго аддитивные**: не содержат `DropField`, `DropTable`, `AlterField` существующих полей, массовых `UPDATE` исторических данных или блокирующих операций на больших таблицах.

| Миграция | Операции | Влияние на существующие данные |
|---|---|---|
| `0017_b1_strategy_versions.py` | `CreateModel Strategy`, `CreateModel StrategyVersion` | Нет — две новые таблицы |
| `0018_b1_backtest_version_traceability.py` | `AddField BacktestResult.version` (FK → `StrategyVersion`, `null=True`, `SET_NULL`), `AddField validation_status` (`default='PASSED'`, `db_index=True`), `AddField validation_evidence` (`JSONField`, `default=dict`) | Нет — все существующие строки получают `version=NULL`, `validation_status='PASSED'`, `validation_evidence={}` |
| `0019_b1_lifecycle_audit.py` | `CreateModel StrategyLifecycleEvent` | Нет — новая таблица |
| `0020_b1_audit_append_only_triggers.py` | `RunPython`: `CREATE TRIGGER b1_audit_no_update`, `b1_audit_no_delete` (SQLite) или функция `b1_audit_append_only()` + триггер (PostgreSQL) | Нет — только защита новой таблицы аудита |

### SQL (SQLite, по `python manage.py sqlmigrate strategies 0017`)

```sql
CREATE TABLE "strategies_strategy" (
  "id" integer NOT NULL PRIMARY KEY AUTOINCREMENT,
  "key" varchar(64) NOT NULL UNIQUE,
  "name" varchar(128) NOT NULL,
  "description" text NOT NULL,
  "created_at" datetime NOT NULL,
  "updated_at" datetime NOT NULL
);
CREATE TABLE "strategies_strategyversion" (
  "id" char(32) NOT NULL PRIMARY KEY,
  "version_number" integer unsigned NOT NULL CHECK ("version_number" >= 0),
  "config_snapshot" text NOT NULL CHECK ((JSON_VALID("config_snapshot") OR "config_snapshot" IS NULL)),
  "config_hash" varchar(64) NOT NULL,
  "description" varchar(255) NOT NULL,
  "status" varchar(16) NOT NULL,
  "dsr_score" decimal NULL,
  "dsr_trials" integer unsigned NULL CHECK ("dsr_trials" >= 0),
  "published_at" datetime NULL,
  "archived_at" datetime NULL,
  "created_at" datetime NOT NULL,
  "updated_at" datetime NOT NULL,
  "approved_by_id" integer NULL REFERENCES "auth_user" ("id") DEFERRABLE INITIALLY DEFERRED,
  "created_by_id" integer NULL REFERENCES "auth_user" ("id") DEFERRABLE INITIALLY DEFERRED,
  "strategy_id" bigint NOT NULL REFERENCES "strategies_strategy" ("id") DEFERRABLE INITIALLY DEFERRED
);
CREATE UNIQUE INDEX "strategies_strategyversion_strategy_id_version_number_1d74a6d5_uniq"
  ON "strategies_strategyversion" ("strategy_id", "version_number");
```

## 2. Оценка совместимости БД

- **Исторические `BacktestResult` (1839 записей по P13):** не изменяются. `version=None` явно означает «исторический результат без привязки к версии»; `validation_status='PASSED'` сохраняет прежнюю семантику допуска; `validation_evidence={}` не ломает сериализацию.
- **ResearchGate и `effective_dsr()`:** не зависят от новых полей, их поведение не изменилось (13/13 `tests_dsr.py`, 12/12 math audit).
- **Ограничения целостности:** `(strategy, version_number)` UNIQUE; `StrategyVersion.strategy` → `PROTECT`; `StrategyLifecycleEvent.version` → `PROTECT`; `BacktestResult.version` → `SET_NULL` (удаление версии не уничтожает исторический бэктест).
- **Индексы:** `config_hash`, `status`, `approved_by_id`, `created_by_id`, `strategy_id`, `(strategy, status)`, `validation_status`, `(version, created_at)`, `created_at` аудита.
- **Append-only:** ORM-защита + триггеры БД на UPDATE/DELETE аудита.

## 3. Проверка на одноразовой БД (фактически выполнено)

Использована одноразовая БД `C:\Users\user\AppData\Local\Temp\opencode\b1_disposable.sqlite3` через `DATABASE_PATH`. Production `db.sqlite3` **не затрагивался**.

| Команда | Результат |
|---|---|
| `python manage.py check` | System check identified no issues |
| `python manage.py makemigrations --check --dry-run` | No changes detected |
| `python manage.py migrate --noinput` | `strategies.0017…0020` — OK |
| `python manage.py migrate strategies 0016 --noinput` | `Unapplying 0020, 0019, 0018, 0017` — OK |
| `python manage.py migrate strategies 0020 --noinput` | `Applying 0017…0020` — OK |
| `python -m pytest apps/strategies/tests_b1_lifecycle.py -q` | 31 passed (включая `test_db_triggers_enforce_append_only`) |

## 4. План применения на production (НЕ ВЫПОЛНЯТЬ без отдельного разрешения)

1. Получить отдельное письменное разрешение оператора на production-миграцию.
2. Сделать резервную копию production БД и проверить целостность (вне рамок B1).
3. Проверить `python manage.py showmigrations strategies` — ожидается до `0016` включительно.
4. Выполнить `python manage.py migrate strategies 0017 --plan`, затем `0020 --plan` и сверить SQL с разделом 1.
5. Применить: `python manage.py migrate strategies 0020`.
6. Проверить `python manage.py check`, `python manage.py makemigrations --check --dry-run`.
7. Проверить на выборке: `BacktestResult.objects.filter(version__isnull=True).count()` совпадает с числом до миграции; `validation_status='PASSED'` у всех исторических строк.
8. Ни в коем случае не запускать массовую привязку версий к историческим бэктестам и не активировать стратегии/планировщик.

Оценка риска: **низкий** (только `CREATE TABLE`, `CREATE INDEX`, три `ADD COLUMN` с NULL/default; без перестройки существующих таблиц и без записи в исторические строки).

## 5. План отката (без потери исторических данных)

Откат возможен двумя способами; оба сохраняют все существующие `BacktestResult` и их P13-поля.

**Способ A — штатный откат миграций (рекомендуемый):**
```
python manage.py migrate strategies 0016
```
Действия Django: удаляет триггеры (`0020`), удаляет таблицу `strategies_strategylifecycleevent` (`0019`), удаляет поля `version`, `validation_status`, `validation_evidence` из `strategies_backtestresult` (`0018`), удаляет таблицы `strategies_strategyversion` и `strategies_strategy` (`0017`). Проверено на одноразовой БД. **Все 1839 исторических `BacktestResult` остаются нетронутыми** (удаляются только добавленные B1-колонки).

**Способ B — откат кода без отката БД (самый безопасный при необходимости быстрого восстановления):**
- Удалить из `apps/strategies/models.py` добавления B1, `apps/strategies/lifecycle.py`, `apps/strategies/tests_b1_lifecycle.py`.
- Оставить таблицы/колонки в БД (они не влияют на работу существующего кода: `version=NULL` не используется, `validation_status` и `validation_evidence` игнорируются).
- При последующем возврате B1 повторно применить миграции не требуется.

**Предупреждение:** после начала реального использования в B1-таблицах (если такое разрешение будет выдано отдельно) откат до `0016` удалит накопленные версии и журнал аудита. До отдельного разрешения на production-использование B1-таблицы пусты, поэтому риск потери данных равен нулю.

---

## 6. Статус

**Production-миграция НЕ выполнялась. Production-данные НЕ изменялись.**
