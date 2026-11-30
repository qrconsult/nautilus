# Динамический набор пар Bybit — Implementation Plan (этап 1)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** получать все пары Bybit (спот + фьючерсы), синхронизировать историю, ранжировать по качеству и автоматически ротировать лучшие.

**Architecture:** новый сервис каталога пар на базе `CryptoCollector.fetch_markets`, ранжирование по последним `BacktestResult`, отдельные management-команды, минимальные изменения в бэктестере для спота.

**Tech Stack:** Django, CCXT через `CryptoCollector`, SQLite, `LabJobManager`, APScheduler.

**Spec:** `docs/superpowers/specs/2026-11-30-dynamic-pair-universe-and-leverage-design.md`

## Global Constraints

- Работа только в worktree `quality-strategies`; основное дерево не трогать.
- Тип рынка определяется из символа: `':' in symbol` → фьючерс (swap), иначе спот. Нового поля в `TradingPair` не добавляем.
- Для спот-пар фандинг не требуется: `run_walk_forward` не должен возвращать `INSUFFICIENT` только из-за пустой истории funding.
- Рейтинг: `score = OOS% / max(DD%, 1)`; доп. фильтры `DSR >= 0,9`, `DD <= 20%`.
- По умолчанию в работе (top-N) 5 пар; параметр хранится в `SystemGlobalSettings`.
- Каждая правка кода — с падающим тестом RED→GREEN.

## Review Focus

- Bybit возвращает и spot, и swap — оба типа должны попасть в каталог; тест в Task 1.
- Спот без funding не должен давать `INSUFFICIENT`; тест в Task 2.
- Пара с OOS 50% и DD 25% не должна попасть в топ; тест в Task 3.
- Повторный запуск синхронизации не дублирует пары; тест в Task 1.
- Ротация не должна деactivate все пары, если нет свежих бэктестов; тест в Task 3.

---

### Task 1: каталог пар Bybit

**Files:** Create `apps/market_data/pair_universe.py`, `apps/market_data/management/commands/sync_pair_universe.py`; Test `apps/market_data/tests_pair_universe.py`

**Interfaces:**
- Consumes: `CryptoCollector.fetch_markets(quote='USDT') -> list[dict]` с ключами `symbol`, `base`, `quote`, `swap`, `spot`, `last`, `volume`.
- Produces: `PairUniverseService.sync(account, markets=None) -> dict` с ключами `created`, `updated`, `skipped`.

- [ ] **Step 1:** failing test — submited markets list with one spot and one swap creates 2 TradingPair rows; second call with same list creates 0 new rows.
- [ ] **Step 2:** run test, expect FAIL.
- [ ] **Step 3:** implement service: filter quote USDT and active markets, infer `base/quote`, set `min_notional`, `get_or_create` by (exchange, symbol).
- [ ] **Step 4:** implement command `sync_pair_universe --account-id <id>` calling the service.
- [ ] **Step 5:** run tests, expect OK; commit.

### Task 2: спот в walk-forward

**Files:** Modify `apps/strategies/backtest.py:1519-1524`; Test `apps/strategies/tests_spot_walk_forward.py`

- [ ] **Step 1:** failing test — for spot symbol `BTC/USDT` with candles and no funding, `run_walk_forward` does not return `INSUFFICIENT` with reason "Нет истории funding".
- [ ] **Step 2:** run test, expect FAIL.
- [ ] **Step 3:** `if not funding and ':' in pair.symbol: return INSUFFICIENT`; for spot pass `funding=[]` further.
- [ ] **Step 4:** run tests, expect OK; commit.

### Task 3: рейтинг и ротация

**Files:** Create `apps/strategies/pair_rotation.py`, `apps/strategies/models.py` (модель `PairRanking`), migration, `apps/strategies/management/commands/rotate_pairs.py`; Test `apps/strategies/tests_pair_rotation.py`

**Interfaces:**
- Consumes: `BacktestResult` (pair, status, oos_net_return_pct, oos_max_drawdown_pct, deflated_sharpe, created_at), `SystemGlobalSettings.research_top_pairs`.
- Produces: `PairRotationService.rank(account, now=None) -> dict` с ключами `ranked`, `selected`, `deactivated`; записи `PairRanking`.

- [ ] **Step 1:** failing tests — (a) high OOS + high DD not selected; (b) stale result older than 7 days not selected; (c) if fewer than top-N candidates, existing active pairs are not all deactivated.
- [ ] **Step 2:** run tests, expect FAIL.
- [ ] **Step 3:** implement model and service; score = OOS / max(DD,1); filters DSR>=0.9, DD<=20%, fresh<=7d; set `TradingPair.is_active` for selected and previously-selected only.
- [ ] **Step 4:** implement command `rotate_pairs --account-id <id>`.
- [ ] **Step 5:** run tests, expect OK; commit.

### Task 4: запуск по расписанию

**Files:** Modify `apps/market_data/management/commands/run_scheduler.py`; Test `apps/market_data/tests_scheduler_rotation.py`

- [ ] **Step 1:** failing test — daily rotation function calls `PairRotationService.rank` once per day and skips second call same day.
- [ ] **Step 2:** run test, expect FAIL.
- [ ] **Step 3:** implement daily rotation call with timestamp guard analogous to funding backfill.
- [ ] **Step 4:** run tests, expect OK; commit.
