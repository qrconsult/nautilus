# Signals Post-Mortem Self-Evaluation & Accordion/Filtered UX Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add conservative counterfactual & actual post-mortem evaluation (`SignalOutcomeEvaluator`) with aggregate strategy statistics to archived signals on `/signals/`, expose explicit position-sizing formulas, and compact active signals into a scrollable, collapsed-by-default accordion with instant multi-facet client filtering.

**Architecture:** Extend `TradeProposal` (`apps/execution/models.py`) with a `position` FK and persistent `outcome_*` fields (computed offline/on-demand by `SignalOutcomeEvaluator` in `apps/execution/outcome_evaluator.py`, never during `GET /signals/`). Hook evaluation into `run_market_data_scheduler()` and a manual `recompute_archive_outcomes` POST action, extend `_annotate_proposal` (`apps/execution/views.py`) with numeric filter attributes and formula hints, and render the filtered scrollable accordion + archive KPI bar in `templates/signals_desk.html`.

**Tech Stack:** Python `>=3.13`, Django `5.1+`, SQLite WAL / PostgreSQL, Django Templates, Bootstrap 5, Vanilla JS.

**Spec:** [2026-11-27-signals-postmortem-and-ux-design.md](file:///D:/qrconsult_backup/nautilus/docs/superpowers/specs/2026-11-27-signals-postmortem-and-ux-design.md)

## Global Constraints

- **Execution parity & costs:** `TAKER_FEE = 0.0005` and `SLIPPAGE = 0.0005` applied on both simulated entry and exit; intra-bar exit order strictly checks `SL` before `TP` (worst-case conservative); trailing stops advance only after bar close using dynamic `step_r` (no 4-step cap, no lookahead; disabled for `mean_reversion`).
- **Statistics hygiene:** `BREAKEVEN` (`outcome_status='BREAKEVEN'` or moved-BE exit with `abs(outcome_r) < 0.25`) goes into `breakeven_count` and is **excluded** from `losses_count` and `win_rate_pct` denominator; `win_rate_pct`, `avg_r`, `total_pnl_usd`, and `profit_factor` aggregate strictly across finalized records (`outcome_is_final=True` in `FINAL_OUTCOME_STATUSES`, excluding `TRACKING`, `LIVE_POSITION`, `NOT_FILLED`, `NO_DATA`, `FAILED`).
- **Read performance:** `GET /signals/` must perform **0** candle/outcome evaluations (`<= 250 ms` warm SLA preserved).
- **Default UI state:** All active signal accordion cards start **collapsed** (`aria-expanded="false"`) inside a scrollable container (`max-height: 580px`).
- **Database portability:** Standard Django ORM queries working identically on SQLite WAL and PostgreSQL.

## Review Focus

1. **Zero-division guard on degenerate `TradeProposal` (`size_usd == 0` or `entry_price == stop_loss_price`):** `evaluate_proposal` must return `NOT_FILLED`, `outcome_is_final=True`, `pnl_usd=0` cleanly with no `ZeroDivisionError`. Pinned in Task 2.
2. **Proposals without `take_profit_price` (`take_profit_price=None`, e.g., trailing-only setups):** `SignalOutcomeEvaluator` must simulate entry, `MFE/MAE`, trailing stop exit, and `TIME_EXIT_*` without requiring `TP`. Pinned in Task 2.
3. **`CONFIRMED` proposal linked to `Position` transitioning `OPEN -> CLOSED`:** First evaluation records `LIVE_POSITION` (`outcome_is_final=False`), and subsequent `evaluate_account` after manual close updates `TradeProposal` to finalized actual PnL (`outcome_is_final=True`). Pinned in Task 2 & Task 3.
4. **Accordion & filter preservation per `account_id` across 60s `pollLive` reloads:** Live price/diff/TTL updates work on collapsed `.sig-acc-summary` rows, and `sessionStorage` keys include `account_id` so switching accounts does not leak filters/open cards. Pinned in Task 4.
5. **Pre-migration archived proposals missing historical candles in `[created_at .. expires_at]`:** Marked `NO_DATA` (`outcome_is_final=True`, excluded from KPIs and `not_filled_count`) rather than misclassified as `NOT_FILLED`, whereas recent `< 6h` gaps stay `TRACKING`. Pinned in Task 2.

---

### Task 1: Extend `TradeProposal` Model, Migration `0008` & Position Linkage

**Files:**
- Modify: `apps/execution/models.py:148-201`
- Create: `apps/execution/migrations/0008_tradeproposal_outcome_fields.py`
- Modify: `apps/execution/views.py:415-433`, `apps/execution/views.py:1548-1565`
- Modify: `apps/execution/terminal_api.py:1032-1052`
- Modify: `apps/execution/tests_signals.py`, `apps/execution/tests_terminal.py`

**Interfaces:**
- Produces on `TradeProposal`: `position` (nullable FK to `Position`, `SET_NULL`, `related_name='source_proposals'`), `outcome_status`, `outcome_mode`, `outcome_is_final`, `outcome_pnl_usd`, `outcome_pnl_pct`, `outcome_r`, `outcome_exit_price`, `outcome_mfe_r`, `outcome_mae_r`, `outcome_bars_checked`, `outcome_evaluated_at`, plus composite index `(account, status, outcome_is_final)`.
- Produces invariant: every `CONFIRMED` path (`dashboard_view`, `signals_desk_view`, `terminal_api._take_signal`) persists `proposal.position = pos` alongside `status='CONFIRMED'`.

- [ ] **Step 1: Write failing tests verifying `TradeProposal` outcome defaults and `position` linkage in `apps/execution/tests_signals.py` and `apps/execution/tests_terminal.py`**

Add to `SignalCoPilotTests` (`apps/execution/tests_signals.py`):
- Assert `TradeProposal` has defaults `position=None`, `outcome_status=''`, `outcome_is_final=False`, `outcome_bars_checked=0`.
- Assert `take_signal` sets `prop.position` to the created `Position(mode='MANUAL')`.

Update `TerminalApiTests` (`apps/execution/tests_terminal.py` around `test_take_signal_...`):
- Assert `_take_signal` sets `proposal.position` to the opened `Position`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.execution.tests_terminal -v 1`  
Expected: FAIL (`AttributeError` / `TypeError`: `'position'` / `'outcome_status'` not on `TradeProposal`).

- [ ] **Step 3: Add `TradeProposal` fields, generate migration `0008_tradeproposal_outcome_fields.py`, and wire `proposal.position = pos` across all 3 confirmation paths**

1. In `apps/execution/models.py`, add fields `position`, `outcome_status` (`max_length=24, blank=True, default='', db_index=True`), `outcome_mode` (`max_length=16, blank=True, default=''`), `outcome_is_final` (`default=False, db_index=True`), `outcome_pnl_usd`, `outcome_pnl_pct`, `outcome_r`, `outcome_exit_price`, `outcome_mfe_r`, `outcome_mae_r`, `outcome_bars_checked` (`PositiveIntegerField(default=0)`), `outcome_evaluated_at`, and `models.Index(fields=['account', 'status', 'outcome_is_final'])` in `Meta.indexes`.
2. Run `.\.venv\Scripts\python.exe manage.py makemigrations execution --name tradeproposal_outcome_fields`.
3. Update `apps/execution/views.py:417-432` (capture `pos = ExecutionEngine.open_position(...)`, set `proposal.position = pos`, `update_fields=['status', 'decided_at', 'position']`), `apps/execution/views.py:1549-1565` (`update_fields=['status', 'decided_at', 'position']`), and `apps/execution/terminal_api.py:1048-1051` (`update_fields=['status', 'decided_at', 'position']`).

- [ ] **Step 4: Run tests and migration check to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.execution.tests_terminal apps.execution.tests_cross_page_qa -v 1 && .\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`  
Expected: `OK`, `No changes detected`.

- [ ] **Step 5: Commit**

```bash
git add apps/execution/models.py apps/execution/migrations/0008_tradeproposal_outcome_fields.py apps/execution/views.py apps/execution/terminal_api.py apps/execution/tests_signals.py apps/execution/tests_terminal.py
git commit -m "feat(execution): add TradeProposal outcome fields and link confirmed positions"
```

---

### Task 2: Implement `SignalOutcomeEvaluator` & Comprehensive Unit Tests

**Files:**
- Create: `apps/execution/outcome_evaluator.py`
- Create: `apps/execution/tests_outcomes.py`

**Interfaces:**
- Produces in `apps/execution/outcome_evaluator.py`:
  - `HORIZON_HOURS = {'15m': 24, '1h': 48, '4h': 96, '12h': 144, '1d': 240}`
  - `FINAL_OUTCOME_STATUSES = frozenset({'TP_HIT', 'SL_HIT', 'TRAILING_PROFIT', 'BREAKEVEN', 'TIME_EXIT_WIN', 'TIME_EXIT_LOSS'})`
  - `SignalOutcomeEvaluator.TAKER_FEE = 0.0005`
  - `SignalOutcomeEvaluator.SLIPPAGE = 0.0005`
  - `SignalOutcomeEvaluator.evaluate_proposal(proposal: TradeProposal, *, now=None, force: bool = False) -> TradeProposal`
  - `SignalOutcomeEvaluator.evaluate_account(account, *, limit: int = 50, force_all: bool = False, include_no_data: bool = False, now=None) -> dict`
  - `SignalOutcomeEvaluator.summarize(proposals: Iterable[TradeProposal]) -> dict`

- [ ] **Step 1: Write comprehensive failing tests in `apps/execution/tests_outcomes.py`**

Cover all spec scenarios + Review Focus cases using real `Candle`, `Position`, and `TradeProposal` models:
1. `test_long_and_short_tp_hit_deducts_fees_and_slippage`: verifies `TP_HIT`, `outcome_is_final=True`, `outcome_mode='SIMULATED'`, net `outcome_pnl_usd < gross_tp_usd`, and `outcome_r > 0`.
2. `test_worst_case_sl_beats_tp_on_same_candle`: single candle touches both SL and TP -> classifies `SL_HIT` with negative `outcome_pnl_usd` and `outcome_r <= -1.0`.
3. `test_dynamic_trailing_beyond_four_r_without_lookahead_and_breakeven_classification`: price reaches `+5.5R` on bar 2 then reverses on bar 3 -> dynamic trailing stop locks `+4.0R` (not capped at `+3R`!), and reversal after only `+1.2R` classifies as `BREAKEVEN` cleanly.
4. `test_missing_tp_trailing_and_time_exit_plus_zero_size_guard`: `take_profit_price=None` exits via trailing or `TIME_EXIT_WIN`/`TIME_EXIT_LOSS` cleanly; `size_usd=0` or `entry_price == stop_loss_price` marks `NOT_FILLED` with `pnl_usd=0` without `ZeroDivisionError`.
5. `test_not_filled_vs_no_data_coverage`: entry window candles present without touching entry -> `NOT_FILLED`; historical proposal (>6h old) with 0 candles covering `[created_at .. expires_at]` -> `NO_DATA` (`outcome_is_final=True`); fresh (<6h) without candles -> `TRACKING` (`outcome_is_final=False`).
6. `test_confirmed_open_then_closed_position_sync_and_final_skip`: linked `OPEN` `Position` sets `LIVE_POSITION` (`outcome_is_final=False`); after closing `Position` in profit, re-running `evaluate_account` finalizes `TradeProposal` with `outcome_mode='ACTUAL'` and `realized_pnl`; repeated calls skip `outcome_is_final=True`.
7. `test_summarize_excludes_breakeven_tracking_not_filled_no_data_from_win_rate_and_kpis`: verifies exact `evaluated_count`, `wins_count`, `losses_count`, `breakeven_count`, `not_filled_count`, `no_data_count`, `tracking_count`, `win_rate_pct`, `avg_r`, `total_pnl_usd`, `profit_factor`, and `by_strategy`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`  
Expected: `ModuleNotFoundError: No module named 'apps.execution.outcome_evaluator'`

- [ ] **Step 3: Implement `SignalOutcomeEvaluator` in `apps/execution/outcome_evaluator.py`**

Implement cleanly following Spec §3.2 & §3.3:
- Use `fetch_closed_candles_tuples(pair, tf, lookback=1000, cutoff=now)` inside `evaluation_cache()` (`'15m'` only if closed `15m` candles intersect `[created_at .. min(expires_at, horizon_end)]`, otherwise `'1h'`).
- Careful timezone awareness checks on bar timestamps (`bar_open = ts`, `bar_close = ts + timedelta(minutes=tf_minutes)`).
- Entry fill rule: first bar with `bar_close > created_at and bar_open <= expires_at`: reject immediately as `NOT_FILLED` if `bar_open` already gapped beyond SL or TP (or `execution_error` indicates SL hit / TP reached / 75%+ missed before entry); fill at `entry * (1 ± SLIPPAGE)` if `bar_low <= entry <= bar_high`, or at `worst(entry, bar_open) * (1 ± SLIPPAGE)` on first eligible bar if `abs(bar_open - entry) / entry <= 0.005`.
- Conservative exit simulation: on each bar, track `MFE_R` and `MAE_R`, check `active_stop` **first**, then `tp`, then advance dynamic trailing stop monotonically after bar close (`k = int(r_high // step_r)`, BE at `k==1`, `entry ± (k-1)*step_r*risk` for `k>=2`) unless `strategy == 'mean_reversion'`. Compute net `pnl_usd = gross_pnl - notional * 2 * TAKER_FEE` and persist with `update_fields`.
- Batch/clean `evaluate_account` skipping `outcome_is_final=True` unless `force_all=True` (or `include_no_data=True` re-checks `NO_DATA` rows).
- Clean `summarize(proposals)` strictly following Global Constraints (`BREAKEVEN` excluded from `win_rate_pct`, only `FINAL_OUTCOME_STATUSES` included in finalized KPIs).

- [ ] **Step 4: Run tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_outcomes -v 2`  
Expected: `OK` (all 7 tests pass cleanly).

- [ ] **Step 5: Commit**

```bash
git add apps/execution/outcome_evaluator.py apps/execution/tests_outcomes.py
git commit -m "feat(execution): implement conservative SignalOutcomeEvaluator and archive KPI summary"
```

---

### Task 3: Wire `SignalOutcomeEvaluator` into Scheduler, `/signals/` View & Sizing Formula Hints

**Files:**
- Modify: `apps/market_data/tasks.py:540-585`
- Modify: `apps/execution/views.py:901-1060`, `apps/execution/views.py:1350-1370`, `apps/execution/views.py:1718-1765`, `apps/execution/views.py:1892-1935`
- Modify: `apps/market_data/tests_scheduler.py`, `apps/execution/tests_signals.py`

**Interfaces:**
- `_annotate_proposal(...)` returns additional keys:
  - numeric: `size_usd_val`, `risk_usd_val`, `reward_usd_val`, `rr_ratio_val`, `stop_pct_val`, `created_ts`
  - sizing hint: `sizing_formula_hint`
  - outcome display: `outcome_status`, `outcome_badge_cls`, `outcome_label`, `outcome_mode_label`, `outcome_pnl_fmt`, `outcome_r_fmt`, `outcome_mfe_mae_hint`, `outcome_pnl_num`, `outcome_is_win`, `outcome_is_loss`
- `signals_desk_view` handles `POST action='recompute_archive_outcomes'`, passes `archived_proposals` (`[:50]`) and `archive_stats` without running candle evaluations on `GET`.
- `run_market_data_scheduler()` calls `SignalOutcomeEvaluator.evaluate_account(acc)` inside `evaluation_cache()`.

- [ ] **Step 1: Add failing tests to `apps/execution/tests_signals.py` and `apps/market_data/tests_scheduler.py`**

1. In `apps/execution/tests_signals.py`:
   - `test_signals_get_renders_sizing_formula_archive_stats_and_runs_zero_outcome_evals`: creates pending + finalized archived proposals (`TP_HIT`, `SL_HIT`, `BREAKEVEN`), patches `SignalOutcomeEvaluator.evaluate_proposal` (must stay `0` calls on `GET /signals/`), checks `200`, checks `sizing_formula_hint` text (`допустимый убыток` / `÷ стоп`), and checks `archive_stats` (`Win Rate`, `50.0%` or `100.0%` with `BREAKEVEN` excluded).
   - `test_recompute_archive_outcomes_post_evaluates_proposals`: seeds closed 1h candles + un-evaluated `EXPIRED` proposal, sends `POST /signals/` `action='recompute_archive_outcomes'`, verifies `outcome_is_final=True` and `outcome_status='TP_HIT'` persisted in DB.
2. In `apps/market_data/tests_scheduler.py`:
   - `test_scheduler_runs_signal_outcome_evaluator`: verifies `run_market_data_scheduler()` invokes `SignalOutcomeEvaluator.evaluate_account`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.market_data.tests_scheduler -v 1`  
Expected: FAIL (`SignalOutcomeEvaluator` not invoked / context keys missing).

- [ ] **Step 3: Wire `SignalOutcomeEvaluator` into `tasks.py` and `views.py`**

1. In `apps/market_data/tasks.py` inside `run_market_data_scheduler()`: right after `rotate_stale_proposals(acc, ...)`, call `SignalOutcomeEvaluator.evaluate_account(acc)` inside `with evaluation_cache():` wrapped cleanly in `try/except`.
2. In `apps/execution/views.py`:
   - In `_annotate_proposal`: add numeric fields (`size_usd_val`, `risk_usd_val`, `reward_usd_val`, `rr_ratio_val`, `stop_pct_val`, `created_ts`), `sizing_formula_hint` (`"Расчёт лота: допустимый убыток $X ÷ стоп Y% = размер $Z"` + `" · фильтр ×0.5"` if `REDUCE_50`), and `_format_outcome_fields(proposal)` returning humanized Russian badge class, label, `outcome_pnl_fmt`, `outcome_r_fmt`, `outcome_mfe_mae_hint`, `outcome_mode_label`, `outcome_is_win`, `outcome_is_loss`.
   - In `signals_desk_view` POST: handle `action == 'recompute_archive_outcomes'` calling `SignalOutcomeEvaluator.evaluate_account(account, limit=100, include_no_data=True)` with `messages.success(...)`.
   - In `signals_desk_view` GET: expand `archived_raw` slice from `[:15]` to `[:50]`, select-related `('pair', 'position')`, pass `archive_stats = SignalOutcomeEvaluator.summarize([a['obj'] for a in archived_proposals])` in context. Keep 0 calls to `evaluate_proposal` on `GET`!

- [ ] **Step 4: Run tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.execution.tests_outcomes apps.market_data.tests_scheduler -v 1`  
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add apps/market_data/tasks.py apps/execution/views.py apps/execution/tests_signals.py apps/market_data/tests_scheduler.py
git commit -m "feat(signals): wire SignalOutcomeEvaluator into scheduler and /signals/ view"
```

---

### Task 4: Compact Scrollable Accordion, Multi-Facet Client Filters & Archive KPI Strip in `templates/signals_desk.html`

**Files:**
- Modify: `templates/signals_desk.html:1-110` (CSS), `templates/signals_desk.html:324-505` (Active Signals Accordion & Toolbar), `templates/signals_desk.html:892-943` (Archive Stats, Filter Tabs & Scrollable Table), `templates/signals_desk.html:987-1054` (JS filters, accordion persistence & `pollLive` preservation)
- Modify: `apps/execution/tests_signals.py`

**Interfaces:**
- HTML/JS contracts:
  - `#activeSignalsToolbar` with `[data-sig-filter="symbol"]`, `[data-sig-filter="risk"]`, `[data-sig-filter="min_reward"]`, `[data-sig-filter="max_size"]`, `[data-sig-filter="sort"]`, `#activeSignalsCountBadge`, `#activeSignalsResetBtn`
  - `.sig-acc-list` (`max-height: 580px; overflow-y: auto`) containing `.sig-acc-item` (`data-prop-id`, `data-symbol`, `data-verdict`, `data-stop-pct`, `data-risk-usd`, `data-reward-usd`, `data-size-usd`, `data-rr`, `data-created-ts`)
  - `.sig-acc-summary[aria-expanded="false"]` collapsed by default, toggling `.sig-acc-body.d-none`
  - `sessionStorage` keys scoped by `accountId` (`nautilus.signals.acc.open.<id>`, `nautilus.signals.acc.filters.<id>`)
  - `#archiveSignalsBox` with `archive_stats` KPI strip, `recompute_archive_outcomes` button, archive filter tabs (`all`, `win`, `loss`, `taken`, `missed`), and scrollable table (`max-height: 440px; overflow-y: auto`) showing **Самооценка (итог $ / R)**.

- [ ] **Step 1: Add failing template-contract tests to `apps/execution/tests_signals.py`**

Add `test_signals_accordion_filters_and_archive_outcome_markup`:
- Seeds 2 pending proposals (different sizes/rewards) + 2 archived proposals (`TP_HIT`, `NOT_FILLED`), requests `GET /signals/?account_id=<id>`:
- Asserts `id="activeSignalsToolbar"`, `data-sig-filter="symbol"`, `data-sig-filter="risk"`, `data-sig-filter="min_reward"`, `data-sig-filter="max_size"`, `aria-expanded="false"`, `sizing_formula_hint`, `action="recompute_archive_outcomes"`, `Самооценка (итог $ / R)`, `Win Rate`, `Profit Factor`, and collapsed body `sig-acc-body d-none` are present in HTML (`200`).

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals.SignalCoPilotTests.test_signals_accordion_filters_and_archive_outcome_markup -v 2`  
Expected: FAIL (`activeSignalsToolbar` / `sig-acc-body` not found).

- [ ] **Step 3: Redesign active signals & archive blocks + JS in `templates/signals_desk.html`**

Implement in `templates/signals_desk.html`:
1. Add concise CSS classes for `.sig-acc-list` (`max-height: 580px; overflow-y: auto;`), `.sig-acc-item`, `.sig-acc-summary` (single compact grid row with directional left accent, chevron rotation on `[aria-expanded="true"]`), `.sig-acc-body`, `.sig-filter-bar`, and `.sig-kpi-strip`.
2. Replace expanded active cards loop with `#activeSignalsToolbar` + `.sig-acc-list` where every card starts collapsed (`aria-expanded="false"`, `.sig-acc-body.d-none`), keeps `data-live-price`, `data-live-diff`, and `data-live-ttl` visible directly inside `.sig-acc-summary`, and shows `item.sizing_formula_hint` cleanly in the expanded body.
3. Update the Archive section (`#archiveSignalsBox`): render `archive_stats` KPI strip + per-strategy mini badges + `POST action="recompute_archive_outcomes"` button + client tabs (`Все`, `Прибыльные`, `Убыточные`, `Взятые`, `Не вошёл / отмена`) + scrollable table (`max-height: 440px; overflow-y: auto`) with the **Самооценка (итог $ / R)** column (`outcome_badge_cls`, `outcome_label`, `outcome_pnl_fmt`, `outcome_r_fmt`, `outcome_mfe_mae_hint`).
4. Add clean vanilla JS in `{% block extra_js %}` handling:
   - Accordion toggle (`aria-expanded`, `.d-none` on `.sig-acc-body`, persisting open IDs in `sessionStorage` keyed by `accountId`),
   - Client-side filter + sort (`symbol`, `risk`, `min_reward`, `max_size`, `sort`) persisting in `sessionStorage` keyed by `accountId` and updating `#activeSignalsCountBadge` + `#activeFilterEmptyMsg`,
   - Archive category filter tabs,
   - Restoring state cleanly after `pollLive` reloads.

- [ ] **Step 4: Run full relevant test suite, migration check, and `graphify update .`**

Run:
```powershell
.\.venv\Scripts\python.exe manage.py test apps.execution apps.market_data apps.strategies apps.core apps.decision -v 1
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
graphify update .
```
Expected: All tests pass (`OK`), `No changes detected`, `graphify update .` exits `0`.

- [ ] **Step 5: Commit**

```bash
git add templates/signals_desk.html apps/execution/tests_signals.py
git commit -m "feat(ui): compact scrollable accordion, filters, and archive KPIs on /signals/"
```

---

## Self-Review Results

- **Spec coverage:** §3.1 -> Task 1; §3.2 & §3.3 -> Tasks 2 & 3; §4.1 & §4.2 -> Tasks 3 & 4; §5 -> test steps in Tasks 1–4.
- **Type & contract consistency:** `TradeProposal` field names (`position`, `outcome_status`, `outcome_mode`, `outcome_is_final`, `outcome_pnl_usd`, `outcome_r`, `outcome_mfe_r`, `outcome_mae_r`), `SignalOutcomeEvaluator` method names, and JS/HTML attributes match identically across Tasks 1–4.
- **Proportion:** Focused 4-task incremental slice with TDD per task.
