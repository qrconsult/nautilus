# NAUTILUS — PHASE B / B1: Отчёт о реализации
## Strategy Versioning & Lifecycle | 2026-12-26

---

## 1. Выполненные работы

Реализованы инкременты **B1-1 … B1-5**, выполнены проверки **B1-7**. B1-OD-1 (`const_weight_max = 0.40`) оператором разрешена Без изменения кода: модель `Portfolio` относится к B2.

| Инкремент | Результат | Компоненты |
|---|---|---|
| B1-1 | Готово | Модели `Strategy`, `StrategyVersion`, `ImmutableQuerySet`, `canonical_config_hash`, исключения; миграция `0017` |
| B1-2 | Готово | `ALLOWED_TRANSITIONS`, `can_transition_to()`, `validate_transition()`, защита `save()`/`delete()` |
| B1-3 | Готово | `BacktestResult.version` (FK, `null=True`, `SET_NULL`), `validation_status` (default `'PASSED'`), `validation_evidence` (JSON); миграция `0018`; `link_backtest_to_version()` |
| B1-4 | Готово | `apps/strategies/lifecycle.py`: `StrategyLifecycleService` (8 операций, CAS-переходы, авторизация, DSR-гейт) |
| B1-5 | Готово | `StrategyLifecycleEvent` (append-only), миграция `0019`, БД-триггеры UPDATE/DELETE (SQLite/PostgreSQL), миграция `0020` |
| B1-6 | Разрешено оператором | `const_weight_max = 0.40` (без изменений в B1) |
| B1-7 | Готово | 34 теста B1, регрессионные прогоны, `manage.py check`, `makemigrations --check`, forward/reverse миграции на одноразовой БД, независимый аудит diff |
| Фикс безопасности (по итогам final safety check) | Готово | Полностью устранён приём произвольного `dsr_evidence`; gating только через персистентные связанные `BacktestResult`; повторная проверка в `activate_version`; `link_backtest_to_version` требует полный P13-гейт |

---

## 2. Архитектурные решения, которым последовали

- **DM-01** — `BacktestResult.version` FK, `null=True`, исторические строки получают `version=None`.
- **DM-02** — `BacktestResult.validation_status`, default `'PASSED'` (обратная совместимость всех 1839 исторических результатов).
- **DM-03 / DM-04 / DM-16** — `min_deflated_sharpe = 0.9500`, `TRIALS_MULTIPLICITY = 776`, `effective_dsr()` fail-closed не изменены.
- **DM-05 / DM-06** — новые таблицы (`Strategy`, `StrategyVersion`, `StrategyLifecycleEvent`) не затрагивают существующие данные; `PROTECT`/`SET_NULL` сохраняют историю.
- **DM-07** — `validation_evidence` JSONField на `BacktestResult`.
- **DM-14 / DM-15** — планировщик неактивен, LIVE запрещён, состояние `ACTIVE` реализовано и проверено только в тестовой БД.
- **DM-17** — append-only аудит на каждом переходе (ORM + триггеры БД).
- **DM-18** — версии не влияют на проверку `effective_dsr()` (проверяется только `trials == 776`).

---

## 3. Инвентарь изменений

### Изменённые существующие файлы (B1)

| Файл | Характер изменений |
|---|---|
| `apps/strategies/models.py` | **Только добавления** (`git diff --unified=0` не содержит удалённых строк): исключения, `canonical_config_hash`, `ImmutableQuerySet`, `Strategy`, `StrategyVersion`, `StrategyLifecycleEvent`, 3 аддитивных поля на `BacktestResult` |

### Новые файлы (B1)

| Файл | Назначение |
|---|---|
| `apps/strategies/lifecycle.py` | Доменный сервис `StrategyLifecycleService` (без адаптера произвольных доказательств) |
| `apps/strategies/tests_b1_lifecycle.py` | 34 теста B1 (включая негативные сценарии обхода) |
| `apps/strategies/migrations/0017_b1_strategy_versions.py` | `Strategy`, `StrategyVersion` |
| `apps/strategies/migrations/0018_b1_backtest_version_traceability.py` | 3 поля на `BacktestResult` |
| `apps/strategies/migrations/0019_b1_lifecycle_audit.py` | `StrategyLifecycleEvent` |
| `apps/strategies/migrations/0020_b1_audit_append_only_triggers.py` | Триггеры append-only |

### Состояние Git

- **До начала B1:** ветка `master`, `25` коммитов ahead of `origin/master`, грязное рабочее дерево (много изменённых и untracked файлов).
- **После B1:** ветка `master`, `25` коммитов ahead of `origin/master`, `159` записей в `git status --porcelain`. Нет коммитов, пушей, reset/clean/checkout. Все чужие незакоммиченные изменения сохранены.
- **Проверка изоляции:** `git diff --unified=0 apps/strategies/models.py` не содержит строк удаления; ни один файл вне B1 не изменён.

---

## 4. Ключевые решения реализации

1. **Логическая идентичность** — отдельная модель `Strategy` с уникальным неизменяемым `key` (например, `trend_breakout`). Связь с существующим `BacktestResult.strategy` (CharField) проверяется при привязке бэктеста к версии.
2. **Воспроизводимость версии** — `config_snapshot` (JSON) + `config_hash` (SHA-256 канонического JSON, совпадает с формулой `apps.strategies.studio._canonical_config_hash`), `version_number` уникален в паре `(strategy, version_number)`, `created_by`, `created_at`.
3. **Неизменяемость** — `save()` блокирует любые изменения без явного флага сервиса; после `PASSED` конфигурация неизменяема; `QuerySet.update()`/`delete()` и `instance.delete()` заблокированы.
4. **Машина состояний** — `DRAFT → PASSED → ACTIVE → ARCHIVED`; дополнительно разрешено `DRAFT → ARCHIVED` (отброс черновика) и `PASSED → ARCHIVED`. Запрещены `DRAFT → ACTIVE`, `ACTIVE → PASSED/DRAFT`, исходы из `ARCHIVED`. Переходы выполняются через CAS `UPDATE ... WHERE status=expected`, что защищает от параллельных изменений.
5. **Количественный гейт** — только персистентные `BacktestResult`, реляционно связанные с `StrategyVersion` (`version.backtest_results.all()`); для каждого вызываются `ResearchGate.evaluate_evidence()` (OOS, сделки, просадка, свежесть, движок, DSR) и `effective_dsr()` + `quantize_dsr(settings.min_deflated_sharpe)`. Произвольный `dsr_evidence` от вызывающего кода **отвергается**; `activate_version` повторно проверяет связанные результаты, не доверяя сохранённому `dsr_score`. `link_backtest_to_version` выставляет `validation_status='PASSED'` только после полного прохода P13-гейта. Параллельной математики DSR нет.
6. **Аудит** — `StrategyLifecycleEvent` с `action`, `from_status`, `to_status`, `actor`, `actor_username` (снимок на случай удаления пользователя), `reason`, `evidence`, `created_at`. Запись создаётся в той же транзакции, что и смена статуса; UPDATE/DELETE запрещены ORM и триггерами БД.

---

## 5. Проверки и фактические результаты

| Команда | Результат |
|---|---|
| `python -m pytest apps/strategies/tests_b1_lifecycle.py -q` | **34 passed** |
| `python -m pytest apps/strategies/tests_b1_lifecycle.py apps/strategies/tests_dsr.py apps/strategies/tests_math_audit.py -q` | **77 passed, 17 subtests passed** |
| `python -m pytest apps/strategies apps/accounts apps/execution -q --tb=no` | **725 passed, 1 skipped, 74 subtests passed, 6 failed** (все 6 — предсуществующие UI-тесты; см. ниже) |
| `python -m pytest apps/core apps/market_data apps/risk apps/decision apps/exchanges scheduler_safety/tests -q --tb=no` | **742 passed, 18 skipped, 14 deselected, 33 subtests passed** |
| `python manage.py check` | **System check identified no issues (0 silenced)** |
| `python manage.py makemigrations --check --dry-run` | **No changes detected** |
| `python manage.py migrate --noinput` (одноразовая БД `b1_disposable.sqlite3`) | 0017 → 0018 → 0019 → 0020 **OK** |
| `python manage.py migrate strategies 0016` (откат на одноразовой БД) | 0020 → 0019 → 0018 → 0017 **Unapplying OK** |
| `python manage.py migrate strategies 0020` (повторный применение) | **OK** |

### Доказательство предсуществования 6 падений

Те же 6 тестов (`tests_cross_page_qa.py`: 3; `tests_signals.py`: 3) запущены на копии рабочего дерева **с удалёнными изменениями B1** (`apps/strategies/models.py` восстановлен из `HEAD`, новые файлы B1 удалены): **6 failed** — идентичный набор. Причины лежат в незакоммиченных шаблонах/JS (`STALE` вместо `'устарело'`, скрытые кнопки воркера) и не связаны с B1. B1 не внёс ни одной регрессии.

Дополнительно: голый запуск `python -m pytest -q` падает при сборе на предсуществующем файле `test_counts.txt` (`UnicodeDecodeError`, UTF-16); тесты не изменялись и не удалялись.

---

## 6. Проверка инвариантов P13

| Инвариант | Статус | Доказательство |
|---|---|---|
| `TRIALS_MULTIPLICITY = 776` | СОХРАНЁН | `apps/strategies/dsr.py` не изменён; `test_p13_invariants_unchanged` PASS |
| `min_deflated_sharpe = 0.9500` | СОХРАНЁН | `SystemGlobalSettings` не изменён; тест PASS |
| `effective_dsr()` fail-closed | СОХРАНЁН | `dsr.py` не изменён; 13/13 `tests_dsr.py` PASS |
| LIVE / реальные ордера | ЗАПРЕЩЕНО | Сервис не вызывает исполнение; `approved_for_live` не изменяется |
| Планировщик | НЕАКТИВЕН | Не запускался; инкременты B1 не затрагивают `apps/core` |
| Нулевая потеря данных | СОХРАНЕНО | Все новые поля `null=True`/default; миграции аддитивные; откат проверен |

---

## 7. Безопасность и аудит жизненного цикла

- Авторизация через 9 явных Django-разрешений `strategies.*`; без разрешения — `PermissionDenied`, записи аудита не создаются.
- Прямое изменение статуса через ORM, `QuerySet.update()` или удаление версии/аудита заблокированы.
- CAS-переход предотвращает двойной переход при параллельных вызовах (`test_concurrent_transition_only_one_wins`).
- Откат транзакции при сбое аудита не оставляет частично изменённого статуса (`test_transaction_rollback_on_audit_failure`).
- Триггеры БД защищают журнал даже при прямом SQL (`test_db_triggers_enforce_append_only`).
- Привязка бэктеста проверяет совпадение ключа стратегии и `config_hash`, не изменяя `approved_for_live` и DSR-поля; `validation_status='PASSED'` ставится только при полном проходе P13-гейта.
- Повторный зонд сценариев A–H: все обходы (`dsr_evidence`, исторические строки без привязки, неполные/поддельные доказательства) заблокированы; легитимный путь G (связанный персистентный `BacktestResult`) работает: `DRAFT → PASSED → ACTIVE`.

---

## 8. Известные ограничения

1. **Приватный `_b1_internal()`** у `ImmutableQuerySet` остаётся внутренним CAS-механизмом сервиса: прямой вызов из Python-кода с правами на импорт может обойти проверку статуса (не доступен через views/API/admin). Рекомендация для B5: добавить проверку допустимого перехода внутри CAS.
2. **БД-триггеры неизменяемости полей `StrategyVersion`** не добавлены (защита на уровне ORM + CAS). Рекомендация для B5: добавить триггеры по образцу `0020`.
3. **6 предсуществующих UI-падений** и ошибка сбора `test_counts.txt` относятся к грязному рабочему дереву, не к B1; исправление требует отдельного разрешения.
4. `const_weight_max = 0.40` оператором подтверждена, но реализуется в B2 (модель `Portfolio`), поэтому в B1 кода не требует.

---

## 9. Итоговая рекомендация

**G1 ACCEPTED — B1 ЗАКРЫТ (решение оператора 2026-12-26).** Реализация B1 завершена в неопасных границах: все инварианты P13 сохранены, production БД и Git-состояние не изменялись, B2 не начат и требует отдельного разрешения на реализацию.
