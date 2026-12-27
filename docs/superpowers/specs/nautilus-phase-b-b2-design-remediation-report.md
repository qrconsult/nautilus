# NAUTILUS — PHASE B / B2: Отчёт об устранении BL-1…BL-5
## Дата: 2026-12-26 | Режим: DESIGN ONLY | Финальный статус: READY FOR INDEPENDENT REVIEW

Обновлены только Markdown-документы:
- `docs/superpowers/specs/nautilus-phase-b-b2-implementation-proposal.md` (v2.0)
- `docs/superpowers/specs/nautilus-phase-b-b2-operator-decision-sheet.md` (v2.0)

Код, тесты, миграции, БД, `.env`, конфигурация, инфраструктура и Git-состояние **не изменялись**. B2 не реализовывался, decision sheet не подписан.

---

## BL-1 + BL-3. Источник strategy-level доходностей и корреляции

| Аспект | Содержание |
|---|---|
| **Исходная проблема** | proposal v1 рекомендовал `RiskManager._return_correlation()` как источник корреляции стратегий и не определял источник ковариации/волатильности; review выдал FAIL (п. 5) и CONDITIONAL (п. 4) |
| **Фактические доказательства из кода** | `apps/risk/services.py:53-86` — `_return_correlation(pair_a, pair_b, lookback=120, min_points=30)` принимает `TradingPair`, возвращает `1.0` при `pair_a.pk == pair_b.pk`, коррелирует 1h close-to-close доходности **пары**, `None` при <30 общих точек. `apps/strategies/backtest.py:1531-1734` — `store_curves=True` (1546) сохраняет `oos_curve`/`oos_trade_list` в `fold_results` (1639-1640), но `store_curves=False` вызывает `_compact_folds` (1702; `backtest.py:475-487`, тест `tests_compact_folds.py:20-50`), удаляющий кривые. `scripts/run_full_walkforward.py:5,104` использует `store_curves=False` для массовой кампании. `backtest.py:408-461` `_metrics()` возвращает только агрегаты. `config/settings.py:136-138` — `USE_TZ=True`, `TIME_ZONE='Europe/Moscow'`. Отдельной таблицы observation нет |
| **Принятое проектное решение** | `RiskManager._return_correlation()` **запрещён**. Признано: надёжного persisted strategy-level return series нет → определён **prerequisite B2-0**: новая append-only таблица `StrategyReturnObservation` (`strategy_version`, `backtest_result`, `pair`, UTC `timestamp`, `period='1h'`, `net_return`, `equity_before/after`, `source_hash`, уникальность по `(strategy_version, pair, timestamp, period)`). Контракт (proposal v2 §4.3): 1h закрытые бары, UTC, inner-join по точному timestamp, `LOOKBACK_BARS=720` (30 дн.), `MIN_COMMON_OBSERVATIONS=30`, без forward/zero-fill, `net_return=0` допустим, нулевая дисперсия → `ZeroVarianceError`, NaN/inf → `InvalidObservationError`, недостаточное пересечение → `InsufficientOverlapError` (не «независимость»). Исторические 1839 строк не бэкфилятся |
| **Оставшиеся ограничения** | Пока B2-0 не заполнен, методы M2–M5 заблокированы; требуется явное признание prerequisite оператором (раздел 2.5 decision sheet). `oos_curve` при `store_curves=True` содержит пересекающиеся OOS-фолды в абсолютном капитале и не является готовым выровненным рядом |
| **Тест-векторы** | C-07: `<30` общих наблюдений → `InsufficientOverlapError`; M2-ZERO: `σ=0` → `ZeroVarianceError`; тест NaN/inf → `InvalidObservationError`; тест пустого хранилища (G2.6) → M2–M5 fail-closed |
| **Статус** | **RESOLVED** (дизайн); выполнение зависит от prerequisite B2-0 |

---

## BL-2. Пять методов распределения

| Аспект | Содержание |
|---|---|
| **Исходная проблема** | Не было формальных определений, единиц, правил для NaN/inf/нулевой волатильности, детерминированных тестов; «risk parity» было `w_i ∝ 1/Risk_i`, что не ERC; min-variance/max-diversification без источника `Σ` |
| **Фактические доказательства** | `_metrics` (`backtest.py:408-461`) не хранит `volatility`; `_compact_folds` удаляет кривые; `RiskSettings.correlation_threshold=0.70`; `SystemGlobalSettings.min_deflated_sharpe=0.9500` |
| **Принятое проектное решение** | proposal v2 §6.3–6.4: единые единицы (безразмерная доля на 1h-бар), `Σ_reg = Σ + 1e-8·I`, largest-remainder округление до 4dp с `Σw=1.0000`, фиксированный порядок участников и tie-break, **запрет клиппинга** (нарушение bounds → `ConstraintViolationError`), fail-closed на NaN/inf/нулевой дисперсии/недостатке данных. M3 переименован в **ERC** с-convex формулой `min ½wᵀΣw − Σ b_i ln w_i`, детерминированным координатным спуском; явно указано, что `1/σ` ≠ ERC при ненулевых ковариациях. M4 — проекционный градиент с `Σ_reg`; M5 — координатный подъём DR с шагом `0.0001` и lexicographic tie-break |
| **Оставшиеся ограничения** | Численная сходимость ERC/проекционного градиента не доказана аналитически для всех PSD-матриц; требуется подтверждение на тест-векторах при реализации. M2–M5 требуют заполненного B2-0 |
| **Тест-векторы (точные расчёты)** | **M1-PASS:** N=3 → `(0.3334, 0.3333, 0.3333)`, `Σw=1.0000`; **M1-FAIL:** N=2, max=0.40 → `ConstraintViolationError`. **M2-PASS:** `σ=(0.025, 0.02857143, 0.040)` → `(0.4000, 0.3500, 0.2500)`; **M2-FAIL:** `σ=(0.010,0.020,0.040)` → `w₁=0.5714>0.40` → reject. **M3-PASS (ERC≠inverse-vol):** `σ=(0.022,0.024,0.028)`, `R=[[1,0.1,-0.05],[0.1,1,0.2],[-0.05,0.2,1]]` → ERC неокруглённый `(0.390010,0.316246,0.293743)`, ris.k-vклады `7.6604e-05` (допуск `1e-8`); после largest-remainder до 4dp → `w = (0.3900, 0.3163, 0.2937)`, `Σw=1.0000`; inverse-vol `(0.3700,0.3392,0.2908)`; **M3-FAIL:** `σ=(0.02,0.03,0.04)`, `ρ=0.5` → `w₁≈0.4615>0.40` → reject. **M4-PASS:** `Σ=diag(0.026²,0.028²,0.032²)` → `(0.3965,0.3418,0.2617)`; **M4-PASS (активная граница):** `Σ=diag(0.02²,0.03²,0.04²)` → при enforce `w₁≤0.40` с переносом: `w = (0.4000, 0.3840, 0.2160)`, `Σw=1.0000` → `ConstraintViolationError` (клиппинг/проекция не применяются автоматически); **M4-FAIL:** `Σ=diag(0.02²,0.03²,0.04²)` → reject. **M5-PASS (алгоритм):** `σ=(0.02,0.03,0.04)`, `ρ=0.5` → после 200 проходов координатного подъёма: `w = (0.2001, 0.3999, 0.3999)`, `Σw=1.0000`, `DR=0.838508` (equal `DR=0.824022`); **M5-PASS (сетка):** `w=(0.2000,0.4000,0.4000)`, `DR=0.838525`; **M5-FAIL:** `σ₂=0` → reject |
| **Статус** | **RESOLVED** (спецификация и тест-векторы); исполнение M2–M5 — после B2-0 |

---

## BL-4. Защита P13

| Аспект | Содержание |
|---|---|
| **Исходная проблема** | proposal v1 не запрещал caller-supplied `settings`/`expected_trials`; `Portfolio.dsr_gate_threshold` конфликтовал с DM-03 |
| **Фактические доказательства** | `apps/strategies/gate.py:128,175` — `evaluate_evidence(result, settings)` читает `settings.min_deflated_sharpe` от аргумента; `apps/strategies/dsr.py:133-135` — `effective_dsr(result, expected_trials=TRIALS_MULTIPLICITY)` принимает переопределение; `apps/strategies/lifecycle.py:62-108` — `_evaluate_linked_evidence()` уже вызывает `SystemGlobalSettings.get_settings()` и `effective_dsr(result)` без аргумента |
| **Принятое проектное решение** | proposal v2 §5: `Portfolio` не содержит `dsr_gate_threshold`; `PortfolioService` не принимает `settings` и не вызывает `effective_dsr` напрямую — **переиспользует только `_evaluate_linked_evidence(version)`**; `TRIALS_MULTIPLICITY=776`, `min_deflated_sharpe=0.9500`, `effective_dsr()` не изменяются; любое изменение P13 — отдельный проект и разрешение |
| **Оставшиеся ограничения** | Сами `gate.py`/`dsr.py` сохраняют caller-supplied параметры (P13 не трогается в B2). Точка будущего исправления — отдельный P13-проект; в B2 риск закрыт сервисным контрактом |
| **Тест-векторы** | BL-4 signature check (нет `settings` в API сервиса); подмена `min_deflated_sharpe=0.50` в БД не пропускает DSR<0.9500; C-08 (`trials=384`, `multiplicity=0.9999` → `QuantitativeGateError`); C-09 (`0.9499 → reject`, `0.9500 → pass`); `TRIALS_MULTIPLICITY == 776`; `git diff` для `dsr.py`, `gate.py`, `accounts/models.py` пуст |
| **Статус** | **RESOLVED** |

---

## BL-5. Целостность, уникальность и миграции

| Аспект | Содержание |
|---|---|
| **Исходная проблема** | не определены две версии одной стратегии, защита от `CASCADE`-удаления истории, reverse-план, ограничения вне DB constraints |
| **Фактические доказательства** | `apps/strategies/models.py:34-51` `ImmutableQuerySet` блокирует `update()`/`delete()`; `StrategyVersion` использует `PROTECT`/UUID PK; `apps/strategies/migrations/0020_b1_audit_append_only_triggers.py` — паттерн append-only триггеров |
| **Принятое проектное решение** | proposal v2 §6.1–6.2, §9: две версии одной `Strategy` в портфеле **запрещены** через денормализованный `strategy` FK + `uq_portfolio_strategy` и `uq_portfolio_strategy_version`; `strategy_version`/`strategy` → `PROTECT`; `Portfolio` и `PortfolioMembership` используют `ImmutableQuerySet` + service-level запрет удаления ACTIVE/ARCHIVED (DRAFT удаляется только сервисом); новые таблицы `0021–0024` (`StrategyReturnObservation`, `Portfolio`, `PortfolioMembership`, `PortfolioEvent`), откат `0024→0023→0022→0021` с удалением только B2-таблиц, без изменений `0017–0020` и 1839 исторических строк; ограничения `Σw=1`, cross-table bounds, correlation, P13 evidence, count ↔ `N×max≥1` гарантируются `PortfolioService` в `transaction.atomic()` + append-only `PortfolioEvent` |
| **Оставшиеся ограничения** | Прямой SQL DELETE в обход ORM не блокируется для `Portfolio`/`PortfolioMembership` (DB-триггеры истории — отдельная задача); downgrade при непустых B2-таблицах требует отдельного разрешения |
| **Тест-векторы** | C-10 (две версии одной `Strategy` → `IntegrityError`), C-11 (ACTIVE/ARCHIVED `.delete()` → `ImmutableVersionError`), C-12 (`migrate 0022 → 0021 → 0022` на одноразовой БД, исторические строки и B1 без изменений) |
| **Статус** | **RESOLVED** |

---

## Дополнительно: G2.3 / G2.4 и скрытые зависимости

- **G2.3 / G2.4:** proposal v2 §7 содержит 12 конкретных тест-векторов C-01…C-12 с ожидаемыми результатами; G2 checklist в decision sheet v2 ссылается на M1–M5 и C-01…C-12. **RESOLVED**.
- **Скрытые зависимости устранены (§8):** HHI ≤ 0.25 и portfolio DSR gate перенесены в B3 (доказано: при N=3 min HHI = 1/3 > 0.25; weight sum заменено на точное 1.0000); B4 не требуется (B2-0 независим); B5 (`_b1_internal()`, триггеры `StrategyVersion`) зафиксирован как ограничение B5.
- **Новые открытые вопросы, вынесенные на оператора (не решены агентом):**
  1. **B2-OD-5:** при `const_weight_max=0.4000` и `Σw=1` `N=2` математически неосуществим (макс. сумма 0.80); рекомендация A — сохранить `min_strategies=2`, но требовать `N×max ≥ 1` (allocate N≥3).
  2. **Prerequisite B2-0:** признать необходимость и наполнение `StrategyReturnObservation`.
  3. **B2-OD-2 / B2-OD-3 / B2-OD-4** — как в decision sheet v2.

---

## Итоговый вердикт

**READY FOR INDEPENDENT REVIEW**

Все пять блокеров BL-1…BL-5 устранены на уровне дизайна с конкретными доказательствами из кода, формальными спецификациями и числовыми тест-векторами. Документы готовы к повторной независимой READ-ONLY проверке.

**НЕ объявляется READY FOR IMPLEMENTATION:** требуется повторный независимый review, решение оператора по B2-OD-2/3/4/5 и prerequisite B2-0 и **отдельное разрешение на реализацию B2**. G1 остаётся ACCEPTED, B1 закрыт; B2 не начат; decision sheet не подписан; production и Git не затронуты.
