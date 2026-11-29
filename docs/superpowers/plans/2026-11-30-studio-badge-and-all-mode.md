# Studio Badge And ALL Mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сделать бейдж в Strategy Studio честным (сверка с реальным режимом терминала) и превратить `ALL` в сохраняемый режим с fail-closed LIVE-гейтом.

**Architecture:** Источник истины для бейджа — `SystemGlobalSettings.strategy_mode`, а не флаг `active` пресета. `ALL` добавляется в список режимов, синхронизирует флаги пресетов и задействует агрегированный ResearchGate, требующий fw-v1 допуск у всех 6 стратегий.

**Tech Stack:** Django 5 / Python 3.13, SQLite ORM, Django messages, `nautilus-ds.css`.

**Spec:** `docs/superpowers/specs/2026-11-30-studio-badge-and-all-mode-design.md`

## Global Constraints

- Не менять сами стратегии, их параметры и пороги; не менять логику `AUTO` (funding/ADX).
- Не добавлять новые кнопки в терминал — только существующий селектор режима.
- Не трогать `apps/decision/*`, RAG/субтитры и `templates/knowledge.html` — там работает другой агент (согласовано через Orca).
- Без новых зависимостей; русские пользовательские подписи, без эмодзи.
- В `AUTO` бейджа нет; в `ALL` — «В НАБОРЕ ALL» для всех 6 встроенных пресетов; в одиночном режиме — только для совпадающего пресета; в `STUDIO_ACTIVE` — только для активного кастомного.
- LIVE в `ALL` разрешён, только если у каждой из 6 стратегий есть свежий `PASSED` walk-forward с положительным OOS.

## Review Focus

1. В `AUTO` ни один пресет не помечен «АКТИВНА В ТЕРМИНАЛЕ» — тест в задаче 2.
2. `ALL` сохраняется как глобальный режим и переживает перезагрузку страницы — тест в задаче 1.
3. Один `FAILED` из 6 блокирует LIVE в `ALL` — тест в задаче 3.
4. `sync_from_global_mode('ALL')` не оставляет активным кастомный Studio-пресет — тест в задаче 1.
5. Новая миграция не теряет текущие значения `strategy_mode` и `active` — проверка в задаче 1.

---

### Task 1: ALL как сохраняемый режим

**Files:**
- Modify: `apps/accounts/models.py:19-29` (`STRATEGY_MODE_CHOICES`)
- Create: `apps/accounts/migrations/0018_all_strategy_mode.py`
- Modify: `apps/execution/views.py:1551-1568` (`set_strategy_mode`)
- Modify: `apps/strategies/studio.py:898-919` (`sync_from_global_mode`)
- Test: `apps/execution/tests_signals.py`, `apps/strategies/tests_studio.py`

**Interfaces:**
- Consumes: `StrategyStudioService.list_strategies()`, `_save_all(items)`, `BUILTIN_TO_STRATEGY_MODE`.
- Produces: `STRATEGY_MODE_CHOICES` содержит `ALL`; `sync_from_global_mode('ALL')` marks all builtin presets active and clears custom ones; POST `action='set_strategy_mode', scan_strategy='ALL'` сохраняет `strategy_mode='ALL'`.

- [ ] **Step 1: Write the failing test**

```python
def test_set_strategy_mode_all_persists_and_syncs_studio(self):
    self.client.force_login(self.admin)
    resp = self.client.post('/signals/', {'action': 'set_strategy_mode', 'scan_strategy': 'ALL'})
    self.admin.refresh_from_db()
    self.assertEqual(self.admin.strategy_mode, 'ALL')  # SystemGlobalSettings, not User
```

(использовать `SystemGlobalSettings.get_settings()`, проверить также `active` у всех builtin-пресетов True и кастомных False).

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.strategies.tests_studio -v 2`
Expected: FAIL — `ALL` неизвестен / режим не сохраняется.

- [ ] **Step 3: Implement**

Добавить `('ALL', 'ALL — все 6 стратегий сразу')` в `STRATEGY_MODE_CHOICES`; сгенерировать миграцию `AlterField`. Удалить radar-only ветку `if chosen == 'ALL'` из `set_strategy_mode` (после добавления в choices она станет недостижимой). В `sync_from_global_mode` добавить ветку `mode == 'ALL'`: все `builtin` preset'ы `active=True`, остальные `active=False`, `_save_all` при изменении.

- [ ] **Step 4: Run tests and migration check**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.strategies.tests_studio -v 2 && .\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS, `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/accounts/models.py apps/accounts/migrations apps/execution/views.py apps/strategies/studio.py apps/execution/tests_signals.py apps/strategies/tests_studio.py && git commit -m "feat(strategy): make ALL a persisted strategy mode"`

---

### Task 2: Честный бейдж в Studio

**Files:**
- Modify: `apps/execution/mvp_views.py:1131-1165` (`strategies_studio_view`)
- Modify: `templates/strategies_studio.html:260-278` (renderList)
- Test: `apps/execution/tests_mvp.py` или `apps/execution/tests_cross_page_qa.py`

**Interfaces:**
- Consumes: Task 1 `strategy_mode`, `BUILTIN_TO_STRATEGY_MODE`, `StrategyStudioService.list_strategies()`.
- Produces: контекст `effective_active_ids: list[str]`, `active_mode: str`, `active_mode_hint: str`; в HTML — одна из надписей «АКТИВНА В ТЕРМИНАЛЕ» / «В НАБОРЕ ALL» / пояснение про AUTO.

- [ ] **Step 1: Write the failing test**

```python
def test_studio_badge_matches_global_mode(self):
    gs = SystemGlobalSettings.get_settings()
    gs.strategy_mode = 'AUTO'; gs.save(update_fields=['strategy_mode'])
    resp = self.client.get('/strategies/?account_id=1')
    self.assertNotContains(resp, 'АКТИВНА В ТЕРМИНАЛЕ')
    self.assertContains(resp, 'AUTO')
```

(дополнительно: `TRIPLE_SUPERTREND` → бейдж у preset_triple_st; `ALL` → «В НАБОРЕ ALL»; `STUDIO_ACTIVE` → бейдж у кастомного).

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: FAIL.

- [ ] **Step 3: Implement**

В `strategies_studio_view` вычислить `effective_active_ids` по правилам: одиночный режим → id preset'а с `BUILTIN_TO_STRATEGY_MODE[id] == mode`; `STUDIO_ACTIVE` → активный кастомный preset; `ALL` → все builtin; `AUTO`/`FUNDING_SQUEEZE`/`CARRY_ONLY` → пусто. Передать `active_mode` и `active_mode_hint`. В `renderList()` заменить `(s.active ? '...АКТИВНА В ТЕРМИНАЛЕ...' : '')` на проверку `effective_active_ids.includes(s.id)` и отдельную подпись для ALL. В AUTO добавить пояснение под списком.

- [ ] **Step 4: Run test to verify it passes**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/mvp_views.py templates/strategies_studio.html apps/execution/tests_mvp.py && git commit -m "feat(studio): show honest active-in-terminal badge"`

---

### Task 3: LIVE-гейт для ALL

**Files:**
- Modify: `apps/strategies/gate.py:32-46, 49-120`
- Modify: `apps/strategies/backtest.py:1640-1644`
- Test: `apps/strategies/tests.py` (ResearchGateTests)

**Interfaces:**
- Consumes: Task 1 `ALL`, `BacktestResult`, существующие проверки `evaluate_result`.
- Produces: `ALL_STRATEGIES = (...6 keys...)`; `STRATEGY_BY_MODE['ALL'] = 'all'`; `ResearchGate.evaluate(pair, strategy='all') -> GateDecision` с причиной, содержащей имена непрошедших стратегий.

- [ ] **Step 1: Write the failing test**

```python
def test_all_gate_requires_every_strategy_passed(self):
    # 5 strategies with PASSED fresh result, 1 with FAILED
    decision = ResearchGate.evaluate(self.pair, strategy='all')
    self.assertFalse(decision.allowed)
    self.assertIn('trend_breakout', decision.reason)
```

(плюс тест, что при всех PASSED `decision.allowed is True`).

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests -v 2`
Expected: FAIL — `strategy='all'` не поддерживается.

- [ ] **Step 3: Implement**

Добавить `ALL_STRATEGIES = ('trend_breakout','volatility_squeeze','mean_reversion','triple_supertrend','moderate_trend','funding_squeeze')` и `STRATEGY_BY_MODE['ALL']='all'`. В `evaluate()` добавить ветку `strategy == 'all'`: для каждого ключа взять последний `BacktestResult` и прогнать через общую проверку (вынести её из `evaluate_result` в helper), собрать непрошедшие; `allowed = len(failed)==0`, при отказе reason со списком имён. В `backtest.py` оставить per-result `evaluate_result` как есть — он маркирует отдельный бэктест; агрегат используется только там, где режим `ALL` (gate/UI).

- [ ] **Step 4: Run test to verify it passes**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/gate.py apps/strategies/backtest.py apps/strategies/tests.py && git commit -m "feat(gate): fail-closed live gate for ALL strategy mode"`

---

### Task 4: Финальная верификация

**Files:** нет новых.

- [ ] **Step 1: Быстрый suite**

Run: `.\scripts\run_tests_fast.ps1`
Expected: PASS.

- [ ] **Step 2: Миграции**

Run: `.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: `No changes detected`.

- [ ] **Step 3: Живая проверка**

Открыть `/strategies/?account_id=1` и `/?account_id=1` под admin: в AUTO бейджа нет; после выбора ALL на странице Strategies видно «В НАБОРЕ ALL»; режим сохраняется после перезагрузки; при непрошедшем бэктесте LIVE заблокирован с причиной.

---

## Self-review

- Spec §1–3 — Global Constraints и Review Focus.
- Spec §4 — Architecture (выбранные подходы зафиксированы).
- Spec §5.1–5.4 — задачи 1–3.
- Непокрытых требований нет.
