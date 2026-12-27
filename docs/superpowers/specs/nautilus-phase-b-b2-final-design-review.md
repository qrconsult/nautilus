# NAUTILUS — PHASE B / B2: Финальная READ-ONLY проверка дизайна
## Дата: 2026-12-26 | Режим: READ-ONLY | Итоговый вердикт: NOT READY

Проверены документы:
- `docs/superpowers/specs/nautilus-phase-b-b2-implementation-proposal.md`
- `docs/superpowers/specs/nautilus-phase-b-b2-operator-decision-sheet.md`

и фактический код B1/P13/Risk/Backtest. Код, тесты, миграции, БД, `.env`, конфигурация, Git, scheduler, LIVE и ордера **не изменялись**; B2 не реализовывался; decision sheet не подписывался.

---

## Сводная таблица

| # | Проверка | Вердикт | Ключевая причина |
|---|---|---|---|
| 1 | Однозначность B2-OD-2, B2-OD-3, B2-OD-4 и источника корреляции | **PASS** | Все четыре решения отражены в обоих документах |
| 2 | Исключение переопределения P13 DSR через Portfolio/API/service/model | **CONDITIONAL** | Поля нет, но дизайн не фиксирует запрет caller-supplied `settings` и `expected_trials` |
| 3 | Соответствие `StrategyVersion` фактической модели B1 | **PASS** | Все ссылки совпадают с `apps/strategies/models.py` |
| 4 | Min-variance без `scipy` и новых зависимостей | **CONDITIONAL** | По библиотекам реализуемо, но источник ковариации не определён |
| 5 | Пригодность `RiskManager._return_correlation()` для portfolio allocation | **FAIL** | Тип (`TradingPair`, не `StrategyVersion`), горизонт 5 дней, семантика пар, а не стратегий; `corr=1.0` для одной пары |
| 6 | Формальные определения 5 методов, ограничения, некорректные входы, детерминированные тесты | **FAIL** | risk-parity формула не ERC; min-variance/max-div без источника данных; тест-векторов нет |
| 7 | Отсутствие неоднозначных/дублирующих связей `PortfolioMembership` | **CONDITIONAL** | Дубль точной версии запрещён, но две версии одной `Strategy` не запрещены; cross-table CheckConstraint в БД невозможен |
| 8 | Измеримость критериев G2 | **CONDITIONAL** | Большинство измеримы; G2.3/G2.4 требуют конкретных тест-векторов |
| 9 | План миграций и rollback без потери данных | **CONDITIONAL** | Аддитивно, но нет явного reverse-плана и ORM-защиты `CASCADE` для ARCHIVED |
| 10 | Отсутствие скрытых зависимостей от B3/B4/B5 и изменений P13/DSR | **CONDITIONAL** | Composition-ограничения заимствованы из B3 Level 2; данные для ковариации зависят от `store_curves`/B4 |

---

## 1. Однозначность решений B2 — **PASS**

| Решение | Proposal | Decision sheet | Оценка |
|---|---|---|---|
| **B2-OD-2** (отдельная `StrategyVersion`) | §4.1: факт B1 (`0017`, `0018`), рекомендация подтвердить отдельную модель, требуется формальное подтверждение оператора | §2.1: Вариант A / B, рекомендация A, «требует явного решения оператора» | Однозначно; агент не закрывает решение за оператора |
| **B2-OD-3** (`dsr_gate_threshold`) | §4.2: конфликт с DM-03/B3-OD-3, рекомендация не добавлять поле | §2.2: A (убрать) / B (read-only 0.9500) / C (override — нарушает P13) | Однозначно;_option C помечен как недопустимый без пересмотра G0 |
| **B2-OD-4** (min-variance / зависимости) | §4.4: `scipy` отсутствует, `numpy` не объявлен; рекомендация без новых зависимостей | §2.3: A / B / C (C запрещён) | Однозначно |
| **Источник корреляции** | §4.4: `RiskManager._return_correlation()` (A) vs `fold_results` (B) | §2.4: A / B | Формулировки совпадают, **но рекомендация A ошибочна** — см. п. 5 |

---

## 2. Исключение переопределения P13 DSR — **CONDITIONAL**

**Что подтверждено:** дизайн B2 не добавляет `Portfolio.dsr_gate_threshold` (proposal §5.1 явно: «НЕ добавляется»; §10 criterion 6; decision sheet §2.2). Поля в модели нет → через `Portfolio` переопределить порог нельзя.

**Что НЕ гарантировано дизайном:**
- `apps/strategies/gate.py:128` — `ResearchGate.evaluate_evidence(result, settings)` принимает `settings` как аргумент и читает `settings.min_deflated_sharpe` (`gate.py:175`). Передача подменённого объекта настроек (не из БД) позволяет обойти 0.9500 без изменения БД.
- `apps/strategies/dsr.py:133` — `effective_dsr(result, expected_trials=TRIALS_MULTIPLICITY)` принимает `expected_trials` параметром; передача отличного от 776 значения ломает fail-closed.
- Proposal §7 и §8 ссылаются на `ResearchGate.evaluate_evidence()` / `effective_dsr()` / `_evaluate_linked_evidence()`, но **не фиксируют явный инвариант**: вызывать только с `SystemGlobalSettings.get_settings()` и `effective_dsr(result)` без аргумента `expected_trials`, не принимая `settings`/`threshold` от вызывающего кода.

**Требуемое уточнение до реализации:** записать в proposal и decision sheet явный запрет на любые параметры порога/multiplicity в `PortfolioService` и привязку к `SystemGlobalSettings.get_settings()` + `effective_dsr(result)` по умолчанию.

---

## 3. Соответствие `StrategyVersion` фактической модели B1 — **PASS**

| Утверждение proposal | Фактический код |
|---|---|
| Отдельная модель `StrategyVersion`, миграция `0017` | `apps/strategies/models.py:629+`; `apps/strategies/migrations/0017_b1_strategy_versions.py` |
| FK `BacktestResult.version` (`SET_NULL`, `null=True`), миграция `0018` | `apps/strategies/models.py:125-139`; `0018_b1_backtest_version_traceability.py` |
| `STATUS_PASSED` / `STATUS_ACTIVE` | `StrategyVersion.STATUS_PASSED = 'PASSED'`, `STATUS_ACTIVE = 'ACTIVE'` (`models.py:623-632`) |
| `config_hash` / `canonical_config_hash` | `models.py:654`, `canonical_config_hash` (`models.py:31-33`) |
| `PROTECT` при связи с версией | `StrategyVersion.strategy` → `PROTECT`; `StrategyLifecycleEvent.version` → `PROTECT` |
| Проверка доказательств через связанные BacktestResult | `apps/strategies/lifecycle.py:62-108` `_evaluate_linked_evidence()`, `225-249` submit, `252-276` activate |

**Нюанс (не дефект):** первичный ключ `StrategyVersion.id` — `UUIDField`, а не AutoField; FK `PortfolioMembership.strategy_version` подхватывает тип автоматически. Состояние `ACTIVE` в B1 — lifecycle-состояние в тестовой БД, не production-активация; proposal корректно указывает «не торговля».

---

## 4. Min-variance без `scipy` и новых зависимостей — **CONDITIONAL**

- **Библиотечная реализуемость:** `scipy` отсутствует и не объявлен в `pyproject.toml`; `numpy` установлен транзитивно, но не объявлен. Регуляризованную минимизацию `wᵀΣw` при `Σw=1`, `w∈[min,max]` можно реализовать на стандартной библиотеке (проекционный градиент / решающая система с регуляризацией λI) без новых зависимостей → **CONDITIONAL, не блок по библиотекам**.
- **Не решён источник ковариации `Σ`:** `apps/strategies/backtest.py:408-461` `_metrics()` возвращает только агрегаты (`sharpe`, `sortino`, `max_drawdown_pct`, `profit_factor`, …), без рядов доходностей. `apps/strategies/backtest.py:475-487` `_compact_folds()` **удаляет `oos_curve` и `oos_trade_list`** при `store_curves=False`; это подтверждено тестом `apps/strategies/tests_compact_folds.py:20-50`. Следовательно, персистентный `BacktestResult.fold_results` **не гарантирует** наличие рядов доходностей для расчёта ковариации стратегий.
- Proposal §6 не определяет, откуда берётся `Σ` и `σ_i`, и не задаёт fail-closed при отсутствии рядов.

---

## 5. Пригодность `RiskManager._return_correlation()` — **FAIL**

Фактический код: `apps/risk/services.py:53-86`:

| Критерий проверки | Факт | Оценка |
|---|---|---|
| **Тип данных** | `_return_correlation(cls, pair_a, pair_b, lookback=120, min_points=30)` принимает объекты `TradingPair`; `PortfolioMembership` хранит `StrategyVersion`, у которого **нет** поля `pair` (стратегия работает на множестве пар) | **FAIL** — прямой вызов из B2 невозможен без неопределённого отображения `StrategyVersion → TradingPair` |
| **Временная выборка** | `_return_series()` берёт последние `120` 1h-свечей (`≈5 суток`), `min_points=30` при пересечении timestamps | **FAIL для alloc.** — горизонт 5 дней не соответствует исследовательскому горизонту P13 (`research_max_age_days=180`) и не даёт стабильной оценки корреляции стратегий |
| **Обработка пропусков** | Возвращает `None` при <30 общих точек или нулевой дисперсии; в `validate_new_position` (`apps/risk/services.py:159-165`) `None` трактуется консервативно (`1.0` для позиций в ту же сторону) | **CONDITIONAL** — fail-closed есть, но политика для B2 не определена |
| **Семантика** | Это корреляция **доходностей пары** (close-to-close 1h), а не доходностей **стратегии**; при `pair_a.pk == pair_b.pk` безусловно возвращает `1.0` (`services.py:70-71`) | **FAIL** — при `correlation_threshold=0.70` любая пара стратегий на одной паре автоматически отклоняется; это не корреляция стратегий, а прокси с неверной семантикой |

Дополнительно: метод приватный (`_return_correlation`, префикс `_`), единственный вызывающий код — `RiskManager.validate_new_position` (`apps/risk/services.py:159`); прямых юнит-тестов на хелпер нет (покрытие через `apps/execution/tests.py:349` «test_correlation_limit_blocks_correlated_same_side_position»).

**Вывод:** рекомендованный в proposal §4.4 и decision sheet §2.4 «Вариант A» **недопустим как есть**. Оператору нельзя предлагать его к принятию без пересмотра: нужен либо корректный источник стратегических рядов доходностей, либо явное операторское решение о консервативном pair-level прокси с осознанным последствием (отказ всех мульти-стратегий на одной паре).

---

## 6. Формальные определения 5 методов и детерминированные тесты — **FAIL**

| Метод | Что есть в proposal §6 | Дефект |
|---|---|---|
| Equal weight | `w_i = 1/N` | Приёмлемо; не описана обработка `N < min_strategies` и округление Decimal |
| Volatility weighting | `w_i ∝ 1/vol_i`, сумма = 1 | Не определён источник `vol_i` (в `metrics` нет volatility; `sortino`/`sharpe` — не волатильность), нет правила при `vol_i <= 0` / NaN / отсутствии данных |
| Risk parity | `w_i ∝ 1/Risk_i` — «equal risk contribution» | **Математически неверно:** обратная риск-мера не даёт равного вклада в риск; ERC требует решения `w_i (Σw)_i = const`. Источник `Risk_i` и `Σ` не определены |
| Minimum variance | `min wᵀΣw` при `Σw=1`, `w∈[min,max]` | Нет определения `Σ`, регуляризации, алгоритма, критерия вырожденности и детерминизма при нескольких решениях |
| Maximum diversification | `max σ_p / Σ(w_i σ_i)` | Расходится с формулировкой roadmap B2.7 (`DI = σ_p / σ_i`); нет источника `σ_i`, корреляций, обработки нулевой дисперсии |

**Тесты:** proposal §9 задаёт только категории без единого конкретного тест-вектора, ожидаемых весов, допусков округления и правил детерминизма (tie-breaking, порядок участников). Критерий «детерминированные тесты» **не выполнен**.

---

## 7. Неоднозначность и дублирование `PortfolioMembership` — **CONDITIONAL**

- **Выполнено:** `UniqueConstraint(fields=['portfolio', 'strategy_version'])` (proposal §5.2) запрещает повторную связь той же версии с тем же портфелем; FK `strategy_version → PROTECT` не позволяет удалить версию, входящую в портфель.
- **Не закрыто:**
  1. Нет ограничения «одна логическая `Strategy` на портфель»: две разные `StrategyVersion` одной и той же стратегии могут одновременно войти в портфель. Если это недопустимо — нужен отдельный механизм (например, уникальный `Strategy` через denormalized FK + constraint или сервисная проверка).
  2. Proposal §5.2 утверждает «`CheckConstraint` на вес и границы `const_weight_min/max`». **Границы хранятся в другой таблице (`Portfolio`)**, поэтому `CheckConstraint` на `PortfolioMembership` не может ссылаться на них на уровне БД — проверка возможна только в сервисе (или триггером). Формулировка требует исправления.
  3. Сумма весов = 1 проверяется только в сервисе, не в БД (приёмлемо, но должно быть явно указано).

---

## 8. Измеримость критериев G2 — **CONDITIONAL**

Proposal §10:
- **Измеримы напрямую:** G2.1 (2 новые таблицы), G2.5 (значения 0.40/0.05/0.70/2/6 и отсутствие `dsr_gate_threshold`), G2.6 (git diff `dsr.py`/`gate.py` пуст, scheduler/LIVE неактивны), G2.7 (forward/reverse на одноразовой БД), G2.8 (34 B1 + 77 combined), G2.9 (наличие подписи оператора), G2.10.
- **Требуют уточнения метрик:** G2.2 (какой именно набор тестов доказывает P13-пригодность участника), G2.3 («fail-closed на неполных данных» — нужен перечень некорректных входов для каждого из 5 методов), G2.4 (какие ограничения и с какими допусками проверяются). После уточнения п. 6 станут полностью измеримыми.

---

## 9. Миграции и rollback без потери данных — **CONDITIONAL**

- **Подтверждено:** proposal §5.3 и §12 — только новые таблицы `Portfolio`, `PortfolioMembership`; исторические 1839 `BacktestResult` не обновляются; backfill не требуется; `BacktestResult.version` остаётся `SET_NULL`; `StrategyVersion` не удаляется (`PROTECT`).
- **Не закрыто:**
  1. Нет отдельного документа «B2 migration and rollback» (в отличие от B1) с явным порядком отката `0022 → 0021` и перечнем операций `DropTable` только для новых таблиц.
  2. `PortfolioMembership.portfolio` → `CASCADE` (proposal §5.3). Защита от удаления ACTIVE/ARCHIVED описана только на уровне сервиса; без ORM-защиты прямое удаление `Portfolio` уничтожит историю memberships. Для B1 аналогичная проблема решена `ImmutableQuerySet` (`apps/strategies/models.py`).
  3. Decision sheet §5 (G2.7) требует проверки отката на одноразовой БД, но не задаёт запрет на каскадное удаление истории.

---

## 10. Скрытые зависимости от B3/B4/B5 и P13/DSR — **CONDITIONAL**

| Аспект | Факт |
|---|---|
| P13/DSR | Proposal §1, §4.2, §10, §12; decision sheet §4 — изменения `dsr.py`, `gate.py`, `min_deflated_sharpe`, `TRIALS_MULTIPLICITY`, `effective_dsr()` прямо исключены. **PASS** |
| B3 | Proposal §7 явно заимствует «HHI ≤ 0.25» и «|Σw−1| ≤ 0.01» из **roadmap B3 Level 2**; это скрытая зависимость от спецификации B3 (не от кода), причём B3-OD-3 ещё не решён → **CONDITIONAL** |
| B4 | Источник рядов доходностей для ковариации/волатильности может зависеть от `store_curves=True` и walk-forward истории B4 (`apps/strategies/backtest.py:475-487`, `tests_compact_folds.py`) → **CONDITIONAL** |
| B5 | Proposal §12 корректно исключает `_b1_internal()` и БД-триггеры `StrategyVersion` (зафиксировано как ограничение B5 по оговорке оператора G1) → **PASS** |
| Торговля | `Portfolio.status='ACTIVE'` объявлен не торговым; LIVE/ордера/scheduler исключены → **PASS** |

---

## Список решений, которые оператор может принять

1. **B2-OD-2:** подтвердить отдельную модель `StrategyVersion` (Вариант A; соответствует факту B1) — *можно принимать*.
2. **B2-OD-3:** убрать `Portfolio.dsr_gate_threshold` (Вариант A) — *можно принимать при условии добавления явного запрета caller-supplied `settings`/`expected_trials` в дизайн*.
3. **B2-OD-4:** реализовать min-variance без новых зависимостей (Вариант A) — *можно принимать только после определения источника ковариации*.
4. **Источник корреляции:** текущий Вариант A (`RiskManager._return_correlation()`) **рекомендовать к принятию нельзя**; требуется новый вариант на основе стратегических рядов доходностей либо явное решение о pair-level прокси с зафиксированным последствием `corr=1.0` для одной пары.
5. **Одна `Strategy` на портфель:** разрешить две версии одной стратегии в одном портфеле или запретить (для устранения неоднозначности связей).

---

## Оставшиеся блокирующие вопросы

| # | Блокер | Что требуется |
|---|---|---|
| **BL-1** | Корреляционный хелпер несовместим с `StrategyVersion` и семантикой стратегий (п. 5, FAIL) | Пересмотреть источник корреляции и переписать §4.4 proposal + §2.4 decision sheet до вынесения на оператора |
| **BL-2** | Нет формальных определений риск-паритета, min-variance, max-diversification, волатильности и детерминированных тест-векторов (п. 6, FAIL) | Дописать математические Specification, правила для некорректных входов и конкретные тест-кейсы |
| **BL-3** | Нет гарантированного источника рядов доходностей для ковариации/волатильности (`_compact_folds` удаляет кривые; п. 4) | Определить источник данных или сузить набор методов до тех, что реализуемы на `metrics` |
| **BL-4** | Не зафиксирован запрет caller-supplied `settings` / `expected_trials` (п. 2) | Явно записать инвариант в proposal и decision sheet |
| **BL-5** | Cross-table границы весов и `CASCADE` удаления ACTIVE/ARCHIVED (п. 7, 9) | Уточнить сервисный/ORM уровень защиты и добавить reverse-план миграций |

---

## Итоговый вердикт

**NOT READY**

Дизайн B2 содержит два подтверждённых CODE-уровневых дефекта (FAIL по п. 5 и п. 6): рекомендованный источник корреляции семантически и по типу данных не подходит для `StrategyVersion`, а пять методов распределения не имеют формальных определений и детерминированных тестов. Дополнительно не закрыты BL-3…BL-5. Пока эти пункты не исправлены в документах, выносить B2 decision sheet на операторское принятие **нельзя** — оператору предложат технически несостоятельный Вариант A по корреляции.

После исправления BL-1…BL-5 в `nautilus-phase-b-b2-implementation-proposal.md` и `nautilus-phase-b-b2-operator-decision-sheet.md` потребуется повторная READ-ONLY проверка. B2 не реализовывался; decision sheet не подписан; G1 остаётся ACCEPTED, B1 закрыт.

---
*Проверка выполнена READ-ONLY: ни один файл кода, тестов, миграций, `.env`, конфигурации или Git-состояния не изменён.*
