# Nautilus Unified Trading Terminal (`/terminal/`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` or `superpowers:executing-plans` (or Orca parallel workers with strict non-overlapping file ownership) to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver Release 1 of the Nautilus Unified Trading Terminal (`/terminal/`): a calm, dark TradingView-grade local trading workspace backed by local `Lightweight Charts v4.2.1`, server-computed pluggable indicators with 100% backtest parity, universal CCXT ticker search/watchlist, unified `MANUAL (Signals, keyless) / PAPER / LIVE` execution, on-chart stops/trailing ladder, and clean `/api/terminal/*` contracts ready for Releases 2–4 (RAG, MCP Server, Strategy Studio).

**Architecture:** Modular Django 5.1 backend (`apps/market_data/indicators.py` + `apps/execution/terminal_api.py`) paired with zero-build vanilla ES6 frontend modules (`static/js/terminal/chart.js` + `static/js/terminal/app.js`) and a matte dark CSS theme (`static/css/terminal.css`). Indicators reuse the exact pure-Python math in `apps/strategies/backtest.py` and closed-candle filtering in `apps/market_data/quality.py` so charts never repaint or drift from signals. Execution reuses `ExecutionEngine`, `RiskManager`, and `ResearchGate` without bypassing any safety gate.

**Tech Stack:** Python 3.13 (`uv`), Django 5.1, SQLite WAL, CCXT (public endpoints keyless), TradingView Lightweight Charts v4.2.1 (`static/js/lightweight-charts.js`), TradingView Embed (`static/js/tv.js`), Bootstrap 5.3.3, Bootstrap Icons.

**Spec:** [`docs/superpowers/specs/2026-11-26-nautilus-terminal-design.md`](file:///D:/qrconsult_backup/nautilus/docs/superpowers/specs/2026-11-26-nautilus-terminal-design.md)

**Global Constraints:**
- Zero new Python or Node dependencies; zero build pipeline (`uv run python manage.py runserver` works directly).
- `static/js/lightweight-charts.js` is **v4.2.1** — MUST use v4 API (`createChart`, `addCandlestickSeries`, `addLineSeries`, `addHistogramSeries`, `createPriceLine`, `setMarkers`); NEVER v5 `addSeries()`.
- Closed-candle parity: `compute_chart_payload()` MUST filter `timestamp__lte=closed_candle_cutoff(timeframe)` and deduplicate strictly ascending Unix timestamps. Latest `DerivativesMetric.mark_price` is returned separately at top-level `"mark_price"`.
- Zero-key guarantee: `/terminal/`, `/api/terminal/*`, watchlist addition, scanning, and `MANUAL` trading MUST work with empty `api_key`/`api_secret`.
- 3 distinct mode enums never conflated:
  1. `UserTradingProfile.terminal_preferences["trade_mode"]` (`'MANUAL' | 'PAPER' | 'LIVE'`, default `'MANUAL'`), syncing `profile.trading_mode` only when `'PAPER'` or `'LIVE'`.
  2. `SystemGlobalSettings.execution_mode` (`'SIGNALS' | 'EXPERT' | 'HYBRID' | 'YOLO'`) and `strategy_mode` (`'TRIPLE_SUPERTREND' | 'MODERATE_TREND' | 'FUNDING_SQUEEZE' | 'CARRY_ONLY'`) — staff-only (`request.user.is_staff`, else HTTP 403).
  3. `Position.mode` (`'MANUAL' | 'PAPER' | 'LIVE'`).
- LIVE gate placement: View/API layer (`open_trade`, `take_signal` with `mode == 'LIVE'`) enforces `global_settings.allow_live_trading` AND `ResearchGate.evaluate(...)` for both testnet and non-testnet accounts; `ExchangeGateway` enforces `api_key`/`api_secret` + `LIVE_TRADING_CONFIRM=YES` only for non-testnet (`not account.is_testnet`).
- `price_lines` precedence: Active `OPEN` `Position` for `(account, pair)` ALWAYS takes precedence over any `PENDING` `TradeProposal`.
- `PAPER` close exit price: explicit `actual_exit_price` (> 0) else latest `DerivativesMetric.mark_price` else `pos.current_price or pos.entry_price`, passed directly into `ExecutionEngine.finalize_close(..., apply_slippage=True)` (never pre-slipped).

**Review Focus (5 Concrete Failure Modes Pinned to Verification):**
1. **Closed-bar / indicator drift:** Including forming candles or mismatched SuperTrend/WaveTrend params causes chart lines to disagree with `TripleSuperTrendStrategy` -> pinned to `apps/market_data/tests_indicators.py` (`test_excludes_forming_candle`, `test_triple_supertrend_matches_backtest_math`).
2. **Non-staff privilege escalation on global settings:** A non-staff user submitting `execution_mode` or `strategy_mode` via `/api/terminal/action/` mutates `SystemGlobalSettings` -> pinned to `apps/execution/tests_terminal.py` (`test_non_staff_cannot_update_global_settings`).
3. **LIVE safety gate bypass:** Submitting `open_trade` or `take_signal` with `mode='LIVE'` succeeds when `allow_live_trading=False` or `ResearchGate` fails -> pinned to `apps/execution/tests_terminal.py` (`test_live_order_blocked_by_research_gate_and_allow_live_flag`).
4. **Stale proposal overriding active position overlays / double slippage on PAPER close:** A pending proposal overwrites an open position's live stop lines, or PAPER close slips twice -> pinned to `apps/execution/tests_terminal.py` (`test_chart_price_lines_open_position_overrides_pending_proposal`, `test_paper_close_applies_single_slippage`).
5. **Lightweight Charts v4 API / XSS / keyless breakage in frontend:** Calling v5 `addSeries()`, injecting unescaped ticker/reason strings into `innerHTML`, or requiring API keys -> pinned to code review + `test_zero_key_end_to_end_manual_flow`.

**File Structure:**
- **Task 1 (Foundation — Model, Migration, Indicator Engine):**
  - Modify: `apps/accounts/models.py`
  - Create: `apps/accounts/migrations/0011_usertradingprofile_terminal_preferences.py` (via `makemigrations`)
  - Create: `apps/market_data/indicators.py`
  - Create: `apps/market_data/tests_indicators.py`
- **Task 2 (Backend Terminal API, View & Routing — runs after Task 1, parallel with Task 3):**
  - Create: `apps/execution/terminal_api.py`
  - Modify: `config/urls.py`
  - Modify: `templates/dashboard.html`
  - Create: `apps/execution/tests_terminal.py`
- **Task 3 (Frontend Terminal UI — runs after Task 1, parallel with Task 2):**
  - Create: `static/css/terminal.css`
  - Create: `static/js/terminal/chart.js`
  - Create: `static/js/terminal/app.js`
  - Create: `templates/terminal.html`

---

### Task 1: Model Preferences, Migration & Server Indicator Engine

**Files:**
- Modify: `apps/accounts/models.py`
- Create: `apps/accounts/migrations/0011_usertradingprofile_terminal_preferences.py`
- Create: `apps/market_data/indicators.py`
- Create: `apps/market_data/tests_indicators.py`

- [ ] **Step 1: Add `terminal_preferences` JSONField and constants/helper to `UserTradingProfile`**

In `apps/accounts/models.py`, inside `UserTradingProfile`:
1. Add class constants:
   ```python
   ALLOWED_TERMINAL_INDICATORS = (
       'ema20', 'ema50', 'ema200', 'triple_supertrend',
       'bollinger', 'donchian', 'volume', 'rsi14', 'wavetrend',
   )
   ALLOWED_TERMINAL_TIMEFRAMES = ('15m', '1h', '4h', '1d')
   ALLOWED_TERMINAL_TRADE_MODES = ('MANUAL', 'PAPER', 'LIVE')
   ALLOWED_CHART_ENGINES = ('lightweight', 'tradingview')
   ALLOWED_BOTTOM_TABS = ('positions', 'signals', 'journal')
   ALLOWED_RIGHT_TABS = ('trade', 'strategy', 'context')
   DEFAULT_TERMINAL_PREFERENCES = {
       'timeframe': '4h',
       'chart_engine': 'lightweight',
       'trade_mode': 'MANUAL',
       'indicators': ['ema200', 'triple_supertrend', 'volume'],
       'bottom_tab': 'positions',
       'right_tab': 'trade',
   }
   ```
2. Add field:
   ```python
   terminal_preferences = models.JSONField(
       default=dict, blank=True,
       help_text="Настройки единого торгового терминала (индикаторы, таймфрейм, режим тикета)",
   )
   ```
3. Add method `get_terminal_preferences(self) -> dict` returning a sanitized copy merged over `DEFAULT_TERMINAL_PREFERENCES` (validating each key against the `ALLOWED_*` tuples and preserving indicator order while filtering unknown keys).

- [ ] **Step 2: Generate and apply Django migration**

Run:
```powershell
uv run python manage.py makemigrations accounts
uv run python manage.py migrate
```
Expected: creates `apps/accounts/migrations/0011_usertradingprofile_terminal_preferences.py` and applies cleanly.

- [ ] **Step 3: Create `apps/market_data/indicators.py`**

Implement:
- `ALLOWED_INDICATORS = ('ema20', 'ema50', 'ema200', 'triple_supertrend', 'bollinger', 'donchian', 'volume', 'rsi14', 'wavetrend')`
- `ALLOWED_TIMEFRAMES = ('15m', '1h', '4h', '1d')`
- `_bollinger(closes: list[float], period: int = 20, std_mult: float = 2.0) -> tuple[list[float | None], list[float | None], list[float | None]]` using population stdev (`math.sqrt(sum((x - mean) ** 2 for x in window) / period)`).
- `_donchian(bars: list[Bar], period: int = 20) -> tuple[list[float | None], list[float | None]]` using rolling `max(high)` / `min(low)` over `bars[i - period + 1 : i + 1]`.
- `compute_chart_payload(pair: TradingPair, timeframe: str, indicator_keys: list[str] | tuple[str, ...], limit: int = 350, fetch_if_missing: bool = True, now=None) -> dict`:
  1. Validate `timeframe in ALLOWED_TIMEFRAMES` (else raise `ValueError`). Clamp `limit` to `50..500`.
  2. Query closed candles: `Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__lte=closed_candle_cutoff(timeframe, now=now)).order_by('-timestamp')[:limit]`, reverse ascending.
  3. If `len(candles) < 220` and `fetch_if_missing` and `pair.exchange`: call `CryptoCollector(pair.exchange.exchange_id, pair.exchange).fetch_and_save_candles(pair.symbol, timeframe=timeframe, limit=min(limit, 300), account=pair.exchange)` inside `try/except Exception as exc: logger.warning(...)`, then re-query closed candles.
  4. Deduplicate strictly ascending Unix timestamps (`ts = int(c.timestamp.timestamp())`; skip `ts <= last_ts`). Build `bars: list[Bar]` and `candle_rows`.
  5. Reuse `_ema`, `_rsi`, `_supertrend`, `_wavetrend` from `apps.strategies.backtest`:
     - `ema20`, `ema50`, `ema200` -> `overlays[key] = [{"time": ts, "value": round(v, 6)}, ...]` (skip `None`).
     - `triple_supertrend` -> bands `(10, 1.0)`, `(11, 2.0)`, `(12, 3.0)` -> `overlays['st_1']`, `overlays['st_2']`, `overlays['st_3']` with `{"time": ts, "value": round(b, 6), "color": "#26a69a" if d == 1 else "#ef5350"}`.
     - `bollinger` -> `overlays['bb_upper']`, `overlays['bb_mid']`, `overlays['bb_lower']`.
     - `donchian` -> `overlays['dc_upper']`, `overlays['dc_lower']`.
     - `rsi14` -> `subpanes['rsi14']`.
     - `wavetrend` -> `subpanes['wt1']`, `subpanes['wt2']`.
     - `volume` -> `subpanes['volume'] = [{"time": ts, "value": round(b.volume, 4), "color": "#26a69a66" if b.close >= b.open else "#ef535066"}, ...]`.
  6. Fetch latest `DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()` and attach `"mark_price": float(metric.mark_price) if metric and metric.mark_price is not None else None`.
  7. Return dict matching Spec §4.3 (`symbol`, `exchange`, `timeframe`, `mark_price`, `candles`, `overlays`, `subpanes`, `price_lines: []`, `markers: []`, `last_bar_ts`).

- [ ] **Step 4: Write unit tests in `apps/market_data/tests_indicators.py`**

Tests to write:
1. `test_all_nine_indicators_and_strictly_ascending_timestamps`: seed 250 closed `4h` candles, request all 9 keys, verify all expected overlay/subpane keys present, `None` warmup omitted, all timestamps strictly increasing ints.
2. `test_excludes_forming_candle`: insert 230 closed candles + 1 forming candle (`timestamp = now - 10min` for `4h`), assert `candles` omits forming candle and `mark_price` reflects latest `DerivativesMetric`.
3. `test_triple_supertrend_matches_backtest_math`: verify `overlays['st_1'][-1]['value']`, `st_2`, `st_3` match direct `_supertrend(bars, 10, 1.0)`, `(11, 2.0)`, `(12, 3.0)` from `apps.strategies.backtest`.
4. `test_insufficient_candles_returns_gracefully`: seed 15 candles with `fetch_if_missing=False`, request `['ema200', 'triple_supertrend', 'bollinger', 'rsi14', 'wavetrend', 'volume']`, verify no crash, `ema200 == []`, `volume` has 15 items.
5. `test_invalid_timeframe_raises_value_error` and unknown indicator keys are silently ignored.
6. `test_user_profile_terminal_preferences_defaults_and_sanitization`.

- [ ] **Step 5: Run Task 1 verification**

Run:
```powershell
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run
uv run python manage.py test apps.market_data.tests_indicators apps.accounts
```
Expected: 0 issues, no missing migrations, all tests pass.

---

### Task 2: Backend Terminal REST API, View & Dashboard Link

**Files (EXCLUSIVE OWNERSHIP — do NOT touch Task 3 files):**
- Create: `apps/execution/terminal_api.py`
- Modify: `config/urls.py`
- Modify: `templates/dashboard.html`
- Create: `apps/execution/tests_terminal.py`

- [ ] **Step 1: Implement `apps/execution/terminal_api.py`**

Implement clean, modular Django views (`@login_required`) strictly scoped to `account__user=request.user`, plus reusable helper functions (so Release 3 MCP can call them directly):

1. **Helpers:**
   - `_resolve_user_account(user, account_id=None) -> tuple[QuerySet, ExchangeAccount]`: ensures user has at least one `ExchangeAccount` (keyless `Bybit Futures (Сигналы)` with `balance_usdt=1000.0`, `is_testnet=False` if empty), selects `account_id` if owned by `user` else first.
   - `_ensure_default_pairs(account) -> QuerySet`: ensures active pairs exist (creates `BTC/USDT:USDT`, `ETH/USDT:USDT` if none).
   - `_normalize_symbol(raw: str) -> str`: strips whitespace, uppercases, preserves explicit `BASE/QUOTE` or `BASE/QUOTE:SETTLE`, converts bare ticker like `SOL` or `SOLUSDT` into `SOL/USDT:USDT`.
   - `_strategy_for_mode(strategy_mode: str, symbol: str, account)`: instantiates `TripleSuperTrendStrategy()` for `TRIPLE_SUPERTREND`, `ModerateTrendStrategy.from_db(symbol, account)` for `MODERATE_TREND`, `FundingOISqueezeStrategy.from_db(symbol, account)` for `FUNDING_SQUEEZE`, or returns `HOLD` stub for `CARRY_ONLY`.
   - `_serialize_position(pos: Position) -> dict`: uses `_annotate_manual_position` math (works for all modes `MANUAL/PAPER/LIVE`), converts all `Decimal`/`datetime` to JSON-safe floats/strings (`id`, `symbol`, `mode`, `side`, `entry_price`, `current_price`, `stop_loss_price`, `initial_stop_price`, `take_profit_price`, `size`, `notional_usd`, `unrealized_pnl`, `realized_pnl`, `r_multiple`, `step_r`, `stop_status`, `next_step`, `ladder`, `strategy_name`, `opened_at`, `closed_at`).
   - `_serialize_proposal(prop: TradeProposal) -> dict`: uses `_annotate_proposal`, JSON-safe dict (`id`, `symbol`, `mode`, `side`, `entry_price`, `stop_loss_price`, `take_profit_price`, `size_usd`, `qty`, `step_r`, `ladder`, `reason`, `strategy`, `confidence`, `expires_at`, `created_at`).
   - `_build_chart_overlays(account, pair, candles: list[dict]) -> tuple[list[dict], list[dict]]`:
     - **Precedence rule:** Query `Position.objects.filter(account=account, pair=pair, status='OPEN').order_by('-opened_at').first()`.
     - If open position exists: build `price_lines` for `Entry` (`#3b82f6`), `Stop-Loss` (`#ef5350` or `#f59e0b` if in BE/profit), `Take-Profit` (`#26a69a`, if set), plus stepped trailing ladder target levels (`+1R -> БУ`, `+2R -> +1R`, ... via `build_trailing_ladder` in muted `#f59e0b` dashed). Build entry `marker` pinned to the closest candle timestamp `<= int(pos.opened_at.timestamp())` (if candles non-empty).
     - Else query latest non-expired `TradeProposal.objects.filter(account=account, pair=pair, status='PENDING', expires_at__gt=timezone.now()).order_by('-created_at').first()`: emit dashed `price_lines` for Proposal Entry, Stop-Loss, Take-Profit (if set), and stepped ladder levels.
     - Return `(price_lines, markers)`.
   - `_parse_json_body(request) -> dict`: parses `request.body` safely, returns `{}` on empty body or raises `ValueError` on malformed JSON.
   - `_check_live_gates(pair, global_settings) -> tuple[bool, str]`: checks `global_settings.allow_live_trading` AND `ResearchGate.evaluate(pair, global_settings, strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode))`.

2. **Views:**
   - `terminal_view(request)`: `@login_required`, renders `templates/terminal.html` with initial `account_id`, `symbol`, `is_staff`, `username` context (does NOT trigger network fetches on page render).
   - `api_terminal_bootstrap(request)` (`GET /api/terminal/bootstrap/`):
     - Expires stale `PENDING` proposals for `account`.
     - Returns JSON: `accounts`, `account` (id, name, exchange_id, balance_usdt, is_testnet, has_api_keys — NEVER returns raw keys/secrets!), `selected_symbol`, `watchlist` (each active pair with `symbol`, `base_asset`, `mark_price`, `funding_pct`, `action`, `bull_supertrends`, `bear_supertrends`, `has_open_position`), `preferences` (`profile.get_terminal_preferences()`), `is_staff`, `global_settings` (`execution_mode`, `strategy_mode`, `allow_live_trading`, `require_research_approval`, `telegram_alerts_enabled`, `telegram_chat_id`, `telegram_configured: bool(global_settings.telegram_bot_token)` — NEVER returns `telegram_bot_token`!), `risk_policy` (`max_risk_per_trade_pct`, `max_position_pct`, `max_leverage`, `max_open_positions`), `open_positions`, `pending_proposals`, `closed_positions` (last 20), `influencer_ctx` (`InfluencerContextService.get_recent_context(limit=15)`), `research_gate` (status for selected pair).
   - `api_terminal_chart(request)` (`GET /api/terminal/chart/`):
     - Params: `account_id`, `symbol`, `timeframe` (default from user prefs or `'4h'`), `indicators` (comma-separated, default from user prefs), `fetch` (`'0'` disables network fetch, default `'1'`).
     - Calls `compute_chart_payload(...)`, populates `price_lines` & `markers` via `_build_chart_overlays(...)`, attaches active strategy `signal` snapshot (with Decimal converted to float) and `research_gate` status.
     - Returns `400` on invalid timeframe or unknown pair.
   - `api_terminal_preferences(request)` (`POST /api/terminal/preferences/`):
     - Updates whitelisted fields in `profile.terminal_preferences`: `timeframe`, `chart_engine`, `trade_mode`, `indicators`, `bottom_tab`, `right_tab`.
     - If `trade_mode in ('PAPER', 'LIVE')`, syncs `profile.trading_mode = trade_mode`.
     - Saves `profile` and returns `{"ok": True, "preferences": profile.get_terminal_preferences(), "trading_mode": profile.trading_mode}`.
   - `api_terminal_watchlist(request)` (`POST /api/terminal/watchlist/`):
     - `action == "add"`: validates non-empty `symbol`, normalizes via `_normalize_symbol`, runs `collector = CryptoCollector(account.exchange_id, account)` and `pair = collector.ensure_pair(symbol)` (if `ValueError` -> HTTP 400 with error message + suggestions; if transport/offline error -> `TradingPair.objects.get_or_create` fallback? Better: check if `ensure_pair` raises `ValueError` for unknown symbol -> return 400; if network exception -> return 400 with readable message unless pair already exists in DB where we reactivate `is_active=True`). Also reactivates `pair.is_active = True` if it was previously deactivated! Attempts non-fatal `fetch_and_save_candles(pair.symbol, '4h', 260, account=account)` + `fetch_and_save_derivatives(pair.symbol, account)` (swallowing network exceptions so UI still gets the added pair). Returns `{"ok": True, "pair": {"symbol": pair.symbol, "base_asset": pair.base_asset, "min_notional": float(pair.min_notional)}}`.
     - `action == "remove"`: sets `is_active = False` on matching pair for `account` (keeps historical candles/positions intact).
   - `api_terminal_action(request)` (`POST /api/terminal/action/`):
     - Dispatches `action`:
       - `scan_pair` / `scan_all`: fetches public derivatives + `4h` (and `1h` if strategy is `MODERATE_TREND`/`FUNDING_SQUEEZE`) candles, evaluates active strategy, creates `MANUAL` proposal + Telegram alert when `global_settings.execution_mode == 'SIGNALS'` and no open position on pair, updates `MANUAL` trailing stops via `ExecutionEngine.update_positions_trailing(account, current_prices, modes={'MANUAL'})`, returns summary + `errors`.
       - `take_signal`: `with transaction.atomic():` locks `TradeProposal.objects.select_for_update().filter(id=proposal_id, account__user=request.user, status='PENDING')`. Checks expiry (`EXPIRED` if `<= now`). Validates `actual_entry_price`, `actual_stop_loss`, `actual_size_usd` (positive, stop on right side of entry). Resolves `target_mode` (explicit `mode` in `('MANUAL', 'PAPER', 'LIVE')` else `proposal.mode`). If `target_mode == 'LIVE'`, enforces `_check_live_gates(proposal.pair, global_settings)` (HTTP 400 if blocked). Calls `ExecutionEngine.open_position(...)`, marks proposal `CONFIRMED`, returns `{"ok": True, "position": _serialize_position(pos)}`.
       - `skip_signal`: locks pending `TradeProposal` owned by user, sets `status='REJECTED'`, `decided_at=now`.
       - `open_trade`: validates `symbol` (owned by `account`), `side in ('LONG', 'SHORT')`, `mode in ('MANUAL', 'PAPER', 'LIVE')` (default from user's `trade_mode`), `entry_price`, `stop_loss`, optional `take_profit`, optional `size_usd` (auto-calculated via `ExecutionEngine.calculate_position_size` if omitted/empty), optional `trailing_step_r` (default `1.0`). Validates `entry > 0`, `stop > 0`, `size_usd > 0`, stop direction. If `mode == 'LIVE'`, enforces `_check_live_gates(pair, global_settings)` (HTTP 400 if blocked). Calls `ExecutionEngine.open_position(...)`, returns `{"ok": True, "position": _serialize_position(pos)}`.
       - `close_position`: fetches `Position` owned by `request.user` with `status='OPEN'`.
         - `MANUAL`: `ExecutionEngine.close_manual_position(pos, exit_price=actual_exit_price)` (`apply_slippage=False`).
         - `PAPER`: resolves `exit_price` = `actual_exit_price` (if supplied and `> 0`) else latest `DerivativesMetric.mark_price` else `pos.current_price or pos.entry_price`, then calls `ExecutionEngine.finalize_close(pos, exit_price, "Закрытие из терминала", order_type='MARKET', apply_slippage=True)`.
         - `LIVE`: calls `ExecutionEngine._close_live_position(pos, "Закрытие из терминала")`.
         Returns `{"ok": True, "position": _serialize_position(pos), "exit_price": float(closed_price)}`.
       - `update_settings`:
         - Owner-allowed fields: `balance_usdt` (`> 0`), `max_risk_per_trade_pct` (`0.1..10.0`).
         - Staff-only fields: `execution_mode`, `strategy_mode`, `telegram_bot_token`, `telegram_chat_id`, `telegram_alerts_enabled`. If ANY staff-only key is present in payload and `not request.user.is_staff`: return HTTP `403` (`{"ok": False, "error": "Изменение глобальных настроек доступно только администратору (staff)."}`) WITHOUT applying partial global changes.
         - Validates choices for `execution_mode` and `strategy_mode` against `SystemGlobalSettings` choices.
       - `test_telegram`: staff-only (HTTP 403 if not `is_staff`), calls `TelegramNotifier.send_message(...)`.

- [ ] **Step 2: Wire routes in `config/urls.py` and add link in `templates/dashboard.html`**

1. In `config/urls.py`: import `terminal_view`, `api_terminal_bootstrap`, `api_terminal_chart`, `api_terminal_preferences`, `api_terminal_watchlist`, `api_terminal_action` from `apps.execution.terminal_api` and add paths:
   - `path('terminal/', terminal_view, name='terminal'),`
   - `path('api/terminal/bootstrap/', api_terminal_bootstrap, name='api_terminal_bootstrap'),`
   - `path('api/terminal/chart/', api_terminal_chart, name='api_terminal_chart'),`
   - `path('api/terminal/preferences/', api_terminal_preferences, name='api_terminal_preferences'),`
   - `path('api/terminal/watchlist/', api_terminal_watchlist, name='api_terminal_watchlist'),`
   - `path('api/terminal/action/', api_terminal_action, name='api_terminal_action'),`
2. In `templates/dashboard.html` (around line 239, right before the `/signals/` button): add a prominent button linking to `/terminal/?account_id={{ account.id }}` («🖥️ Единый Терминал»).

- [ ] **Step 3: Write comprehensive tests in `apps/execution/tests_terminal.py`**

Tests covering all verification criteria & Review Focus items:
1. `test_terminal_page_and_bootstrap_keyless`: non-staff user with empty API keys gets 200 on `/terminal/` and `/api/terminal/bootstrap/`, secrets never leaked (`api_key`, `api_secret`, `telegram_bot_token` absent).
2. `test_preferences_persistence_and_trade_mode_sync`: `POST /api/terminal/preferences/` persists indicators/timeframe/`trade_mode='PAPER'` and syncs `profile.trading_mode == 'PAPER'`; switching back to `'MANUAL'` keeps `profile.trading_mode` intact; invalid indicator keys filtered out.
3. `test_watchlist_add_reuses_ensure_pair_and_remove_deactivates`: mocks `CryptoCollector.ensure_pair` (and `fetch_and_save_candles`/`derivatives`), verifies `add` calls `ensure_pair('SOL/USDT:USDT')` and activates pair, and `remove` sets `is_active=False` without deleting candles.
4. `test_chart_price_lines_open_position_overrides_pending_proposal`: creates BOTH an `OPEN` `Position` and a `PENDING` `TradeProposal` on the same `(account, pair)`, calls `GET /api/terminal/chart/?fetch=0`, asserts `price_lines` come ONLY from the `OPEN` position (Entry/SL/ladder) and NOT the proposal. Then closes position and verifies proposal's `price_lines` appear.
5. `test_zero_key_end_to_end_manual_flow`: keyless user takes a `PENDING` proposal (`take_signal`), opens a direct manual trade (`open_trade` with auto-sizing), and closes it (`close_position`), verifying DB state and PnL without any exchange API call.
6. `test_skip_signal_and_expired_proposal`: `skip_signal` marks `REJECTED`; taking an expired proposal marks `EXPIRED` and returns 400.
7. `test_paper_close_applies_single_slippage`: opens a `PAPER` LONG position, seeds `DerivativesMetric(mark_price=Decimal('100'))`, closes via `close_position` without explicit exit price, asserts fill price equals `100 * (1 - ExecutionEngine.PAPER_SLIPPAGE_PCT)` (single slippage, NOT double).
8. `test_live_order_blocked_by_research_gate_and_allow_live_flag`: verifies `open_trade` and `take_signal` with `mode='LIVE'` return 400 when `allow_live_trading=False` AND when `ResearchGate` fails (even on `is_testnet=True` account!).
9. `test_non_staff_cannot_update_global_settings`: non-staff user CAN update `balance_usdt` and `max_risk_per_trade_pct`, but gets HTTP 403 when submitting `execution_mode` or `strategy_mode`; staff user succeeds.
10. `test_cross_user_isolation`: user B cannot take/skip user A's proposal or close user A's position or mutate user A's watchlist.

- [ ] **Step 4: Run Task 2 verification**

Run:
```powershell
uv run python manage.py test apps.execution.tests_terminal
```
Expected: all tests in `tests_terminal.py` pass.

---

### Task 3: Calm TradingView-Grade Frontend UI (`/terminal/`)

**Files (EXCLUSIVE OWNERSHIP — do NOT touch Task 1 or Task 2 files):**
- Create: `static/css/terminal.css`
- Create: `static/js/terminal/chart.js`
- Create: `static/js/terminal/app.js`
- Create: `templates/terminal.html`

- [ ] **Step 1: Create `static/css/terminal.css`**

Implement the calm matte dark design tokens from Spec §4.5:
- Palette: `--bg-canvas: #0b0e14`, `--bg-panel: #131722`, `--bg-elevated: #1b202d`, `--border: #262c3a`, `--text-primary: #e6edf3`, `--text-muted: #8b95a7`, `--accent-long: #26a69a`, `--accent-short: #ef5350`, `--accent-focus: #3b82f6`, `--accent-warn: #f59e0b`.
- Full-viewport workspace (`100vh`) CSS Grid / Flexbox layout:
  - Fixed 48px top header (`.term-topbar`) with max 5 clean groups.
  - Main middle row: left rail (`230px`, collapsible on `< 1100px`), center chart canvas (`flex: 1`, `min-width: 0`), right panel (`320px`, stacks cleanly on `< 992px`).
  - Bottom dock (`220px` default, collapsible to 34px header bar).
- Tabular numeric alignment (`font-variant-numeric: tabular-nums`) on all prices, PnL, R-multiples, and percentages.
- Clean OHLCV + indicator legend overlay in top-left of chart container, non-interactive (`pointer-events: none`) so it never blocks panning/zooming.
- Styled Indicators popover, subtle scrollbars, mode pill color variants (`MANUAL` teal/emerald, `PAPER` blue, `LIVE` amber/crimson), toast notification stack.

- [ ] **Step 2: Create `static/js/terminal/chart.js`**

Implement `window.NautilusChart` (ES module or clean IIFE exposing `NautilusChart` class) strictly using **Lightweight Charts v4.2.1** API:
- `createChart(container, options)` with `#0b0e14` background, `#1e2433` subtle grid lines, `#8b95a7` axis text, `CrosshairMode.Normal`, `timeScale: { timeVisible: true, secondsVisible: false }`.
- Main pane series:
  - `addCandlestickSeries({ upColor: '#26a69a', downColor: '#ef5350', borderVisible: false, wickUpColor: '#26a69a', wickDownColor: '#ef5350' })`.
  - Volume histogram on bottom 18% of main pane: `addHistogramSeries({ priceFormat: { type: 'volume' }, priceScaleId: 'vol' })` + `chart.priceScale('vol').applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } })`.
  - Overlay line series via `addLineSeries(...)` for:
    - `ema20` (`#60a5fa`, width 1), `ema50` (`#f59e0b`, width 1.5), `ema200` (`#e2e8f0`, width 2)
    - `st_1`, `st_2`, `st_3` (lineWidth 1/1.5/2, per-point `color` passed from backend)
    - `bb_upper`, `bb_mid`, `bb_lower` (`#64748b`, dashed upper/lower)
    - `dc_upper`, `dc_lower` (`#818cf8`, dashed)
  - Price lines (`candleSeries.createPriceLine(...)`) for Entry, Stop-Loss, Take-Profit, and Stepped Ladder (`+1R -> БУ`, ...), properly removed before re-rendering (`candleSeries.removePriceLine`).
  - Trade markers (`candleSeries.setMarkers(...)`).
- Optional synced lower sub-pane (`#subpaneChart`):
  - Auto-shown only when `rsi14` or `wavetrend` has data; hidden cleanly when neither is active.
  - Syncs `logicalRange` bi-directionally with the main chart's `timeScale().subscribeVisibleLogicalRangeChange(...)` (with guard flag to prevent infinite feedback loops).
  - Adds reference dashed price lines at `70/30` for RSI and `+60/0/-60` for WaveTrend.
- Crosshair subscription (`subscribeCrosshairMove`) updating the top-left OHLCV + active overlay legend safely via `textContent` (no unescaped HTML).
- `ResizeObserver` on chart wrappers so resizing sidebar/bottom dock/window smoothly resizes both panes.
- TradingView Embed toggle (`tv.js` `new TradingView.widget(...)`): converts `BTC/USDT:USDT` + `bybit` -> `BYBIT:BTCUSDT.P` (or `BINANCE:BTCUSDT.P` / `EXCHANGE:BASEQUOTE`) and maps timeframe `'15m'->'15'`, `'1h'->'60'`, `'4h'->'240'`, `'1d'->'D'`.

- [ ] **Step 3: Create `static/js/terminal/app.js`**

Implement clean, modular vanilla JS controller consuming `/api/terminal/*` APIs:
- **Security:** Every dynamic string inserted into DOM uses a dedicated `escapeHtml(str)` helper or `textContent` — ZERO raw unescaped string interpolation into `innerHTML`.
- **CSRF helper:** reads `csrftoken` cookie (with fallback to meta tag `<meta name="csrf-token">`) and sends `X-CSRFToken` on all `POST` requests.
- **State store:** holds `accountId`, `symbol`, `timeframe`, `chartEngine`, `tradeMode`, `indicators`, `bootstrap`, `chartPayload`.
- **Lifecycle:**
  1. On `DOMContentLoaded`: calls `GET /api/terminal/bootstrap/` -> renders top bar, watchlist, right panel, bottom dock, settings drawer -> calls `GET /api/terminal/chart/` -> renders Lightweight Chart (or TV embed).
  2. Starts 20s non-blocking `setInterval` calling `/api/terminal/bootstrap/` (only updates prices, positions, pending proposals, watchlist badges — NEVER resets chart zoom or clears form inputs being edited!).
- **Interactive flows:**
  - Account switcher pill -> reloads bootstrap + chart.
  - Watchlist item click -> switches active symbol + reloads chart (updates URL query via `history.replaceState`).
  - Live CCXT search input (debounced 300ms) -> calls `GET /api/markets/?account_id=...&q=...` -> renders dropdown of matching tickers with 1-click `+ Добавить` (`POST /api/terminal/watchlist/` with `{action: 'add', account_id, symbol}`).
  - Watchlist remove (`×`) -> `POST /api/terminal/watchlist/` `{action: 'remove', account_id, symbol}`.
  - Timeframe segmented control (`15m | 1h | 4h | 1d`) -> persists via `POST /api/terminal/preferences/` + reloads chart.
  - Indicators popover (checkboxes for all 9 keys) -> persists via `POST /api/terminal/preferences/` + reloads chart.
  - `TV` embed toggle button -> switches between Lightweight Charts and TradingView Embed (`tv.js`), persisted in preferences.
  - Mode pill (`SIGNALS · без ключей` [`MANUAL`] / `PAPER` / `LIVE`) -> persists `trade_mode` via `POST /api/terminal/preferences/` + updates right-panel ticket CTA label & safety notice (shows `ResearchGate` status badge if `LIVE`).
  - Right Panel 3 Tabs:
    - **Сделка (`trade`):** Active pending signal card for selected symbol (if any) with entry/SL/size/ladder + **«Я вошёл (MANUAL)» / «Исполнить»** (`take_signal`) + **«Пропустить»** (`skip_signal`); below it, compact Custom Trade Ticket (`LONG`/`SHORT`, Entry [prefilled with `mark_price`], Stop-Loss, optional Size `$` [auto-risk if blank], Step R) -> `open_trade`.
    - **Стратегия (`strategy`):** Active strategy badge, current pair's `4h` telemetry (`SuperTrend X↑ / Y↓`, `EMA200`, `Funding %`, `Reason`), and **«Сканировать пару»** / **«Сканировать все»** buttons (`scan_pair` / `scan_all`).
    - **ИИ / Контекст (`context`):** `@crypto_frontman` sentiment bias badge, extracted BTC/ETH levels, macro flags, latest videos list, plus clean upcoming extension slots (`RAG База знаний — Release 2`, `MCP Агенты — Release 3`).
  - Bottom Dock (collapsible):
    - `Открытые позиции`: table of `MANUAL`/`PAPER`/`LIVE` positions with entry, current price, stop-loss + status badge (`БУ`, `+1.0R`), live `R`, PnL `$`, inline optional exit price + **«Закрыть»** (`close_position`).
    - `Активные сигналы`: all pending proposals across pairs with quick **«Взять»** / **«Пропустить»** / click to jump to chart.
    - `Журнал сделок`: last 20 closed positions with mode badge, side, entry/exit, realized PnL `$`.
  - Settings Offcanvas Drawer (`⚙`):
    - Deposit (`balance_usdt`) & Risk per trade (`max_risk_per_trade_pct`) editable by owner.
    - Global `execution_mode`, `strategy_mode`, Telegram Bot Token / Chat ID / Alerts checkbox + Test button (enabled only when `is_staff`, with calm read-only hint for non-staff).
    - Quick navigation links to legacy `/` Dashboard, `/signals/`, `/carry/`, `/research/`, `/profile/settings/`.
  - Gentle empty-state notice on chart when `candles.length < 220` and `ema200` is enabled: *"Загружено N свечей (для EMA200 нужно 220) — нажмите «Сканировать»"*.

- [ ] **Step 4: Create `templates/terminal.html`**

Clean Django template (`{% load static %}`) containing:
- `<meta name="csrf-token" content="{{ csrf_token }}">`
- Bootstrap 5.3.3 CSS & Bootstrap Icons (matching existing templates), `static/css/terminal.css`.
- Semantic layout containers for top bar (max 5 groups), left watchlist rail, center chart canvas (`#lwChartContainer` + `#subpaneContainer` + `#tvEmbedContainer` + `#chartLegend` + `#chartNotice`), right 3-tab action panel, collapsible bottom dock, Settings offcanvas drawer (`#settingsDrawer`), and toast container (`#toastContainer`).
- Scripts: Bootstrap bundle JS, `/static/js/lightweight-charts.js`, `/static/js/tv.js`, `/static/js/terminal/chart.js`, `/static/js/terminal/app.js`.
- Initial bootstrap config passed safely via `<script id="terminal-config" type="application/json">` (or `data-*` attributes).

---

### Verification & Integration (Wave 3 — Coordinator)

- [ ] **Step 1:** Run `uv run python manage.py check` and `uv run python manage.py makemigrations --check --dry-run`.
- [ ] **Step 2:** Run full test suite:
  ```powershell
  uv run python manage.py test apps.decision apps.accounts apps.market_data apps.execution apps.strategies
  ```
- [ ] **Step 3:** Dispatch fresh code-review Orca worker against the Release 1 diff checking all 5 `Review Focus` items + Spec §6 Verification Criteria.
- [ ] **Step 4:** Resolve any review findings, re-verify full test suite, and run `uv run graphify update .`.
