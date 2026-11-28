# Honest Outcome Simulation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сделать постмортем-оценку сигналов честной: рыночные входы исполняются по следующему бару как в бэктесте, лимитные — по касанию, с Reason-кодами и понятными подписями в UI.

**Architecture:** Меняем только постфактум-оценку и отображение, не торговлю. `TradeProposal` получает два поля (`entry_type`, `failure_reason`), `SignalOutcomeEvaluator` классифицирует вход и считает PnL/R от фактического fill, разовая команда `reevaluate_outcomes` пересчитывает всю историю с бэкапом и замороженным `now`. `BacktestEngine` иResolver не трогаются.

**Tech Stack:** Django 5 / Python 3.13, SQLite ORM, `SignalOutcomeEvaluator`, management commands, `nautilus-ds.css`.

**Spec:** `docs/superpowers/specs/2026-11-28-honest-outcome-simulation-design.md`

## Global Constraints

- Slippage evaluator'а остаётся **0,0005** (не снижать до 0,0002 из бэктеста — это улучшило бы цифры за счёт издержек).
- Абсолютные `stop_loss_price` / `take_profit_price`Proposal не пересчитываются; меняется только фактическая цена входа и производный риск.
- Фактический вход — `bar.open * (1 ± SLIPPAGE)`; он заменяет `proposal.entry_price` в `risk_price`, `risk_usd`, R, MFE/MAE и трейлинге. Исходная цена остаётся только для классификации/показа.
- Пересчёт покрывает все `SIMULATED`-исходы всех аккаунтов порциями по 100; `ACTUAL`/`CONFIRMED` не трогаются; перед записью — JSON-бэкап.
- `entry_type` проставляется во всех production-путях созданияProposal; при оценке приоритет: поле БД → `signal['entry_type']` → эвристика 0,5%.
- Легаси-классификация — по барам, которые возвращает `_load_simulation_bars` (адаптивный 15m/1h).
- Идемпотентность через фиксированный `now` и манифест бэкапа.
- HTTP-экшен `recompute_archive_outcomes` удаляется; полный пересчёт — только командой.
- Русские подписи, без эмодзи/иероглифов, без новых зависимостей.

## Review Focus

1. Рыночный сигнал получает fill по открытию следующей свечи и больше не становится «Цена не дошла» — тест в задаче 2.
2. Разрыв через стоп/TP остаётся `NOT_FILLED` с причиной `GAP` — тест в задаче 2.
3. Легаси-сигнал без `entry_type` классируется детерминированно по тем же барам — тест в задаче 2.
4. Пересчёт идемпотентен при замороженном `now` и делает бэкап — тест в задаче 4.
5. Несимуляционные исходы и частичный HTTP-пересчёт не могут изменить статистику — тест в задаче 5.

---

### Task 1: Поля `entry_type`/`failure_reason` и проставление при создании

**Files:**
- Modify: `apps/execution/models.py:185-205`
- Create: `apps/execution/migrations/0011_honest_outcome_fields.py`
- Modify: `apps/market_data/tasks.py:162-188, 441-460`
- Modify: `apps/strategies/services.py` (signal dicts стратегий)
- Test: `apps/execution/tests_outcomes.py`

**Interfaces:**
- Consumes: `TradeProposal`, signal dicts стратегий.
- Produces: `TradeProposal.outcome_entry_type` (`CharField(max_length=12, blank=True, default='')`, значения `MARKET`/`LIMIT`), `TradeProposal.outcome_failure_reason` (`CharField(max_length=24, blank=True, default='')`, значения `GAP`/`PRICE_NOT_REACHED`/`INVALID_RISK`/`EXEC_ERROR`), проставленные при создании.

- [ ] **Step 1: Write the failing test**

```python
def test_new_proposal_stamps_market_entry_type(self):
    prop = _create_manual_signal_proposal(...)  # existing helper from tests_outcomes
    self.assertEqual(prop.outcome_entry_type, 'MARKET')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`
Expected: FAIL — поля отсутствуют.

- [ ] **Step 3: Добавить поля, миграцию и проставление**

Добавить два поля с-default пустыми значениями; миграция `AlterField`/`AddField` без потери данных. В обоих точках созданияProposal в `apps/market_data/tasks.py` проставить `outcome_entry_type=signal.get('entry_type') or 'MARKET'` (limit signals — только где стратегия явно ставит уровень). В signal dicts `apps/strategies/services.py` добавить `'entry_type': 'MARKET'`.

- [ ] **Step 4: Run tests and migration check**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2 && .venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS, `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/execution/models.py apps/execution/migrations apps/market_data/tasks.py apps/strategies/services.py apps/execution/tests_outcomes.py && git commit -m "feat(outcomes): store entry type and failure reason on proposals"`

---

### Task 2: Честный вход в `SignalOutcomeEvaluator`

**Files:**
- Modify: `apps/execution/outcome_evaluator.py:390-510, 572-585`
- Modify: `apps/execution/tests_outcomes.py`
- Modify: `apps/execution/views.py:1037-1060` (`_format_outcome_fields`, `_OUTCOME_STATUS_LABELS`)

**Interfaces:**
- Consumes: поля из задачи 1; `SLIPPAGE=0.0005`, `MARKET_ENTRY_MAX_DEV=0.005`, `_load_simulation_bars`.
- Produces:
  - `_classify_entry_type(proposal, entry_bars: list) -> str` — `MARKET`/`LIMIT`;
  - `_market_fill(open_price: float, is_long: bool) -> float` — open ± slippage;
  - `SignalOutcomeEvaluator._apply_result(..., failure_reason: str = '')` — пишет `outcome_failure_reason`.

- [ ] **Step 1: Write the failing tests**

```python
def test_market_entry_fills_at_next_bar_open(self):
    # proposal entry_price = signal price, next bar open differs by <0.5%
    # assert outcome_status != 'NOT_FILLED' and outcome entry basis == slipped open

def test_gap_through_stop_is_not_filled_with_gap_reason(self):
    self.assertEqual(prop.outcome_status, 'NOT_FILLED')
    self.assertEqual(prop.outcome_failure_reason, 'GAP')

def test_legacy_classification_uses_adaptive_bars(self):
    self.assertEqual(SignalOutcomeEvaluator._classify_entry_type(prop, bars), 'MARKET')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`
Expected: FAIL — нового поведения нет.

- [ ] **Step 3: Implementing the honest fill**

В `_evaluate_simulated`: определять тип входа через `_classify_entry_type` (поле → signal → эвристика по первой entry-свече); для `MARKET` брать `fill = _market_fill(first_bar.open, is_long)`, проверять gap через стоп/TP и при него — `_apply_result(status='NOT_FILLED', failure_reason='GAP')`; для `LIMIT` оставить прежнюю проверку касания с `failure_reason='PRICE_NOT_REACHED'`; `INVALID_RISK`/`EXEC_ERROR` получают свои коды. Передать `fill` в `_simulate_post_entry` как эффективный `entry` (risk, R, MFE/MAE, трейлинг считаются от него). Обновить `_format_outcome_fields` и `_OUTCOME_STATUS_LABELS`: разные подписи для GAP / PRICE_NOT_REACHED / INVALID_RISK / EXEC_ERROR.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes apps.execution.tests_signals -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/outcome_evaluator.py apps/execution/tests_outcomes.py apps/execution/views.py && git commit -m "feat(outcomes): fill market entries at next bar open with honest reasons"`

---

### Task 3: Честные подписи и счётчики на `/signals/`

**Files:**
- Modify: `apps/execution/views.py:1970-1990` (archive_stats context)
- Modify: `templates/signals_desk.html:1105-1145`
- Modify: `apps/execution/tests_signals.py`

**Interfaces:**
- Consumes: `SignalOutcomeEvaluator.summarize()` (уже даёт `evaluated_count`, `tracking_count`, `not_filled_count`, `no_data_count`, `total_archived`).
- Produces: в контексте страницы те же ключи плюс `outcome_label_hint` (пояснение, что TRACKING/NOT_FILLED не входят в Win Rate); в UI — блок «Оценено / Всего», «не состоялось: N», «ожидают входа: N», «нет данных: N», колонка «Вход: рынок/лимит».

- [ ] **Step 1: Write the failing test**

```python
def test_signals_page_explains_outcome_counters(self):
    resp = self.client.get('/signals/?account_id=1')
    self.assertContains(resp, 'не состоялось')
    self.assertContains(resp, 'ожидают входа')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: FAIL.

- [ ] **Step 3: Обновить шаблон и контекст**

Переименовать подписи: `NOT_FILLED` → «Сигнал не сработал», `TRACKING` → «Ожидает входа», `NO_DATA` → «Нет данных для оценки». В KPI-блоке вынести пояснение, что несостоявшиеся сигналы не учитываются в Win Rate. Добавить отображение `outcome_entry_type` в строкеProposal.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py && git commit -m "feat(signals): show honest outcome labels and counters"`

---

### Task 4: Команда полного пересчёта

**Files:**
- Create: `apps/execution/management/commands/reevaluate_outcomes.py`
- Test: `apps/execution/tests_outcomes.py` (или новый `tests_reevaluate.py`)

**Interfaces:**
- Consumes: `SignalOutcomeEvaluator.evaluate_account(account, limit=..., force_all=True, include_no_data=True, now=<frozen>)`; Task 1/2 поля.
- Produces: `Command.handle(*args, **options)` с опциями `--account`, `--all`, `--dry-run`, `--backup <path>`; бэкап JSON в `memory/outcome_backups/<timestamp>.json`; манифест с `now`.

- [ ] **Step 1: Write the failing test**

```python
def test_reevaluate_is_idempotent_with_frozen_now(self):
    call_command('reevaluate_outcomes', '--all', '--backup', tmpdir)
    before = list(TradeProposal.objects.values_list('outcome_status', 'outcome_pnl_usd'))
    call_command('reevaluate_outcomes', '--all', '--backup', tmpdir)
    after = list(TradeProposal.objects.values_list('outcome_status', 'outcome_pnl_usd'))
    self.assertEqual(before, after)
    self.assertTrue(os.path.exists(backup_file))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`
Expected: FAIL — команда не найдена.

- [ ] **Step 3: Реализовать команду**

Параметры: `--account` (фильтр), `--all` (все, режим по умолчанию), `--dry-run`, `--backup`. Заморозить `now = timezone.now()` один раз. Перед записью — JSON-бэкап текущих outcome-полей выбранныхProposal в указанную папку/по умолчанию. Пересчитывать только `outcome_mode='SIMULATED'` (или пустой), батчами по 100, через `evaluate_account(force_all=True, now=frozen)`. ACTUAL/CONFIRMED пропускать. Вывести сводку: checked/finalized/backup path.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/management/commands/reevaluate_outcomes.py apps/execution/tests_outcomes.py && git commit -m "feat(outcomes): add idempotent full reevaluation command"`

---

### Task 5: Удаление частичного HTTP-пересчёта

**Files:**
- Modify: `apps/execution/views.py:1877-1887` (action `recompute_archive_outcomes`)
- Modify: `templates/signals_desk.html` (кнопка)
- Modify: `apps/execution/tests_signals.py`

**Interfaces:**
- Consumes: ничто обязательное.
- Produces: POST `action='recompute_archive_outcomes'` больше не принимается; в UI вместо кнопки — текст с командой `manage.py reevaluate_outcomes` для staff.

- [ ] **Step 1: Write the failing test**

```python
def test_partial_http_recalculation_action_removed(self):
    resp = self.client.post('/signals/', {'action': 'recompute_archive_outcomes'})
    self.assertNotIn('Пересчитано', resp.content.decode('utf-8', 'ignore'))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: FAIL.

- [ ] **Step 3: Удалить экшен и кнопку**

Удалить ветку `recompute_archive_outcomes` из `signals_desk_view`, кнопку из шаблона, оставить для staff подсказку с командой. Обновить тесты, ожидавшие старое сообщение.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py && git commit -m "refactor(signals): remove partial HTTP outcome recalculation"`

---

### Task 6: Финальная верификация и пересчёт реальной БД

**Files:** нет новых.

- [ ] **Step 1: Полный suite**

Run: `.venv\Scripts\python.exe manage.py test apps.accounts apps.strategies apps.execution apps.market_data apps.decision apps.core -v 1`
Expected: PASS (1 POSIX skip допустим).

- [ ] **Step 2: Миграции**

Run: `.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: `No changes detected`.

- [ ] **Step 3: Снять KPI до пересчёта**

`manage.py shell -c "... SignalOutcomeEvaluator.summarize(...) ..."` — записать evaluated_count / win_rate / pnl / not_filled.

- [ ] **Step 4: Выполнить пересчёт**

Run: `.venv\Scripts\python.exe manage.py reevaluate_outcomes --all`
Expected: бэкап создан, сводка выведена, `NOT_FILLED` уменьшилось.

- [ ] **Step 5: Снять KPI после и проверить страницу в браузере**

Открыть `/signals/?account_id=1` под admin, убедиться в новых подписях и счётчиках; сравнить цифры до/после.

---

## Self-review

- Spec §1–3 — Global Constraints и Review Focus.
- Spec §4 — Architecture (подход 2 выбран).
- Spec §5.1–5.2 — задача 2; §5.3 — задача 3; §5.4 — задача 4.
- Spec §6.1–6.9 — задачи 1–5.
- Непокрытых требований нет.
