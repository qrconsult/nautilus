# NAUTILUS — PHASE B / B1: Матрица приёмки G1
## Дата: 2026-12-26 | Статус: ОПЕРАТОРСКИ ACCEPTED (B1 ЗАКРЫТ)

G1 принят оператором на основании представленных implementation и acceptance reports. Ниже приведены фактические доказательства по каждому из 10 обязательных критериев из `nautilus-phase-b-b1-operator-decision-sheet.md`.

**Операторское решение (2026-12-26):** ACCEPTED. Основания: 10/10 PASS; повторный probe A–H — все обходы заблокированы, легитимный путь G работает; инварианты P13 сохранены (`TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` без изменений); 34/34 B1, 77/77 B1+DSR+math audit; production DB, `.env`, scheduler, LIVE, ордера и Git-состояние не затронуты.

**Оговорки оператора:**
1. Шесть известных UI test failures остаются отдельным техническим долгом.
2. `_b1_internal()` и усиление защиты ORM/внутренних путей фиксируются как ограничение B5.

**Разрешено:** зафиксировать G1 ACCEPTED, закрыть B1, подготовить B2 implementation proposal и отдельный operator decision sheet.
**Не разрешено:** начинать реализацию B2; менять P13/DSR; активировать scheduler; выполнять production migrations или менять production DB; включать LIVE/ордера; менять `.env`/инфраструктуру; destructive Git operations. Для B2 требуется отдельное проектирование и отдельное разрешение на реализацию.

---

## 1. Матрица обязательных критериев G1

| # | Критерий | Статус | Фактическое доказательство |
|---|---|---|---|
| **G1.1** | Стратегия может иметь несколько неизменяемых версий | **PASS** | `test_create_strategy_and_sequential_versions` (номера 1,2,3, уникальный `(strategy, version_number)`, разные `config_hash`); `test_version_direct_mutation_blocked`; `test_version_direct_status_change_blocked`; `test_version_queryset_update_and_delete_blocked`; `test_published_immutable` внутри `test_draft_config_update_allowed_and_published_immutable` |
| **G1.2** | История версий воспроизводима | **PASS** | `StrategyLifecycleService.retrieve_version_history()` возвращает версии с конфигурацией, `config_hash`, DSR, участниками и полным списком аудит-событий; `test_history_reproducible` |
| **G1.3** | Переходы жизненного цикла явно валидируются | **PASS** | `ALLOWED_TRANSITIONS` + `validate_transition()` + CAS в `_atomic_transition`; `test_full_happy_path_transitions` (DRAFT→PASSED→ACTIVE→ARCHIVED), `test_draft_to_archived_discard_path`, `test_model_transition_validation_allows_only_declared_edges` |
| **G1.4** | Количественное одобрение интегрировано с существующими гейтами P13 | **PASS** | Только персистентные связанные `BacktestResult`: `ResearchGate.evaluate_evidence()` + `effective_dsr()` + `quantize_dsr(0.9500)`; произвольный `dsr_evidence` отвергается; `activate_version` повторно проверяет связанные результаты; `test_missing_evidence_fails_closed`, `test_wrong_trials_fails_closed`, `test_low_dsr_rejected`, `test_arbitrary_dsr_evidence_rejected`, `test_historical_rows_cannot_authorize_version`, `test_activation_rechecks_linked_results`, `test_linked_backtest_requires_full_research_gate`, `test_p13_invariants_unchanged`; зонд A–H: все обходы закрыты, путь G работает |
| **G1.5** | Бэктесты трассируются до точной версии | **PASS** | `BacktestResult.version` FK (`SET_NULL`, `null=True`), `validation_status`, `validation_evidence` с `config_hash`/`dsr`/`trials`; `test_link_backtest_records_config_and_dsr_evidence`, `test_link_rejects_strategy_or_config_mismatch`, `test_link_backtest_without_dsr_marks_failed` |
| **G1.6** | Недопустимые переходы fail-closed | **PASS** | `test_invalid_transitions_fail_closed` (все запрещённые ребра: DRAFT→ACTIVE, повтор PASSED, повтор ACTIVE, выходы из ARCHIVED), `test_internal_transition_flag_still_rejects_invalid_edges`, `test_concurrent_transition_only_one_wins` |
| **G1.7** | Существующие гарантии P13 неизменны | **PASS** | `git diff apps/strategies/dsr.py` — пуст; `git diff apps/strategies/gate.py` — пуст; `apps/accounts/models.py` не изменялся в B1; `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` fail-closed; `tests_dsr.py` 13/13, `tests_math_audit.py` PASS |
| **G1.8** | Тесты покрывают критические пути жизненного цикла и количественного гейта | **PASS** | `apps/strategies/tests_b1_lifecycle.py` — **34 теста** (модели, нумерация, неизменяемость, переходы, DSR, трассировка, аудит, откат транзакции, параллельность, права, триггеры БД, негативные сценарии обхода); `pytest` — 77 passed / 17 subtests на B1+DSR+math_audit |
| **G1.9** | Не требуется LIVE и активация планировщика | **PASS** | Ни один тест и ни один сервис не запускает LIVE/ордера/планировщик; состояние `ACTIVE` проверено только в изолированной тестовой БД; `approved_for_live` не изменяется (`test_link_backtest_records_config_and_dsr_evidence`) |
| **G1.10** | Нет неодобренных производственных операций | **PASS** | Миграции применялись только к одноразовой БД `C:\Users\user\AppData\Local\Temp\opencode\b1_disposable.sqlite3`; production `db.sqlite3` не изменялся; `.env`, настройки, инфраструктура, Git-состояние не изменялись; нет коммитов/пушей |

**Итого по матрице: 10 / 10 PASS (доказательства выполнены), ожидает решения оператора.**

---

## 2. Дополнительные проверки качества

| Проверка | Результат |
|---|---|
| `python manage.py check` | 0 ошибок |
| `python manage.py makemigrations --check --dry-run` | No changes detected |
| Применение миграций 0017–0020 на одноразовой БД | OK |
| Откат 0020 → 0016 и повторное применение на одноразовой БД | OK |
| Регрессия `apps/strategies apps/accounts apps/execution` | 725 passed, 1 skipped, 74 subtests, 6 failed (предсуществующие UI-тесты) |
| Регрессия `apps/core apps/market_data apps/risk apps/decision apps/exchanges scheduler_safety/tests` | 742 passed, 18 skipped, 14 deselected, 33 subtests |
| Доказательство предсуществования 6 UI-падений | Те же 6 failed на копии дерева без B1 |
| Независимый аудит diff | Исправлены: обёртка `update_draft_config` в `transaction.atomic()`, `actor_username` в истории версий; повторный прогон 77 passed |
| Final safety check (исторические записи и происхождение DSR) | Обнаружен и устранён обход через произвольный `dsr_evidence`; повторный зонд A–H: все обходы BLOCKED, легитимный путь G ALLOWED; 34/34 B1 passed |

---

## 3. Ограничения и outstanding issues

| # | Проблема | Влияние на G1 | Рекомендация |
|---|---|---|---|
| 1 | 6 предсуществующих UI-падений в грязном рабочем дереве (`tests_cross_page_qa.py`, `tests_signals.py`) | Не блокирует B1 (доказано на pre-B1 baseline) | Отдельная задача по синхронизации шаблонов и тестов |
| 2 | `test_counts.txt` (UTF-16) вызывает `UnicodeDecodeError` при голом `pytest -q` | Не блокирует B1 | Перекодировать или исключить из сбора отдельным решением |
| 3 | Приватный `_b1_internal()` у `ImmutableQuerySet` может быть вызван напрямую из Python-кода (не доступен через views/API/admin) | Не блокирует B1 | В B5 добавить проверку допустимого перехода внутри CAS |
| 4 | Нет БД-триггеров неизменяемости полей `StrategyVersion` (только ORM + CAS) | Не блокирует B1 | Добавить в B5 при hardening |
| 5 | `const_weight_max = 0.40` подтверждена, но реализуется в B2 | Не блокирует B1 | Учесть при реализации `Portfolio` в B2 |

---

## 4. Рекомендация

**G1 ACCEPTED — B1 ЗАКРЫТ.** Все 10 обязательных критериев имеют фактическое подтверждение и приняты оператором. B2 и production-развёртывание не начинались; требуется отдельное разрешение на реализацию B2.
