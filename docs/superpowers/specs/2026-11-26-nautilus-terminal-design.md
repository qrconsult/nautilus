# Nautilus Unified Trading Terminal (`/terminal/`) — Design Spec (Release 1 of 4)

**Date:** 2026-11-26
**Status:** Approved (Builder Check Passed — all 7 items settled)
**Roadmap Context:** Release 1 of 4
1. **Release 1 (this spec):** Unified Trading Terminal (`/terminal/`) — TradingView-like charts, pluggable indicators, universal CCXT ticker search/watchlist, unified `SIGNALS (MANUAL) / PAPER / LIVE` execution panel, on-chart stops/trailing ladder, and clean extension slots for Releases 2–4.
2. **Release 2 (future):** Knowledge RAG over `@crypto_frontman` & arbitrary influencer transcripts/notes/macro feeds.
3. **Release 3 (future):** Nautilus MCP Server (safe read/edit bridge for external agents like Hermes / OpenCode / Claude, always gated by `RiskGuard` and `ResearchGate`).
4. **Release 4 (future):** Strategy Studio (primitive-to-AI ensemble strategies + rule builder + AI arbiter).

---

## 1. Intent & Why

The user wants one calm, visually clean, intuitive local crypto terminal to make money trading **any tradeable ticker** across exchanges — starting immediately **without exchange API keys** (`SIGNALS` / `MANUAL` mode), and seamlessly scaling up to `PAPER` and `LIVE` automation once API keys are configured.

Today Nautilus already has strong backend engines (CCXT across 100+ exchanges, `TripleSuperTrendStrategy` 4h, Walk-Forward backtester, `RiskManager`, `ResearchGate`, `ExecutionEngine` with `MANUAL/PAPER/LIVE` + stepped trailing, Carry Radar, and `InfluencerContextService`), **but the UX is fragmented**:
- `/` (`dashboard.html`) is a 1,478-line cluttered screen with 14 top buttons and hardcoded `FundingOISqueezeStrategy`.
- `/signals/`, `/carry/`, `/research/` are separate disconnected pages without interactive indicator charts.
- Indicators calculated by strategies (`EMA200`, `Triple SuperTrend`, `WaveTrend`, `RSI`) are invisible on the chart, so the trader cannot visually verify why a signal fired or where the stepped trailing ladder sits on price.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **One primary workspace (`/terminal/`)** with a calm, dark TradingView/Linear aesthetic (max 5 controls in the top bar; rare settings tucked into a single gear drawer).
2. **Interactive candlestick chart on local `TradingView Lightweight Charts v4.2.1`** (`static/js/lightweight-charts.js`) + one-click toggle to original TradingView Embed (`static/js/tv.js`) for freehand drawing.
3. **Pluggable server-computed indicators** sharing the exact pure-Python math & parameters from `apps/strategies/backtest.py` (`EMA 20/50/200`, `Triple SuperTrend (10,1.0)/(11,2.0)/(12,3.0)`, `Bollinger Bands (20, 2.0)`, `Donchian (20)`, `WaveTrend (10, 21)`, `RSI (14)`, `Volume`), toggleable via an "Indicators" popover and persisted per user in `UserTradingProfile.terminal_preferences` (JSONField).
4. **On-chart trade overlays:** active open position (or, if none open, latest non-expired pending signal) entry price, current stop-loss, and stepped trailing ladder levels (`+1R -> БУ`, `+2R -> +1R`, ...) rendered directly as horizontal price lines on the main chart, plus entry markers on candles.
5. **Universal ticker discovery & watchlist:** left sidebar lists active pairs for the selected account with live `4h` strategy status dots (`LONG` / `SHORT` / `HOLD`), plus live search across all CCXT exchange markets (`/api/markets/`) with 1-click "Add ticker to watchlist" reusing `CryptoCollector.ensure_pair(symbol)` (validates symbol, populates `min_notional`, activates pair, fetches initial public candles — zero keys needed).
6. **Unified right-hand Action Panel (3 clean tabs):**
   - **Trade / Signals:** per-user trade-ticket mode switcher (`MANUAL` [labeled «Сигналы · без ключей»] / `PAPER` / `LIVE`), active signal card with auto-calculated risk sizing (`$`, qty) and stepped ladder, 1-click **"Я вошёл (MANUAL)"** or **Paper/Live order** (strictly through `ExecutionEngine` + `RiskManager` + `ResearchGate`), plus manual custom-trade entry.
   - **Strategy:** display active strategy (`TRIPLE_SUPERTREND`, `MODERATE_TREND`, `FUNDING_SQUEEZE`), inspect current pair's signal telemetry, and trigger an on-demand 4h/1h scan. (Switching global `SystemGlobalSettings.strategy_mode` / `execution_mode` is restricted to `request.user.is_staff`.)
   - **AI / Context:** renders `InfluencerContextService` (`@crypto_frontman` bias, BTC/ETH levels, macro flags, recent videos) today, with explicit clean slot architecture ready for Release 2 RAG & Release 3 MCP activity feed.
7. **Collapsible bottom dock:** Open Positions (`MANUAL / PAPER / LIVE` with live `+R`, stop status, and close button) · Active Pending Signals · Closed Trade Journal · Quick link to Carry Radar & Research Gate.
8. **Clean JSON REST API (`/api/terminal/...`)** backing the UI so Release 3 (MCP Server) can reuse the exact same service layer without duplicating business logic.

### Non-Goals (explicitly out of scope for Release 1)
- Vector embeddings / semantic RAG search (Release 2).
- MCP server protocol / external Hermes/OpenCode bridge (Release 3).
- Visual drag-and-drop strategy rule builder / AI ensemble ("НейроБОГ") (Release 4).
- Removing or breaking existing routes (`/`, `/signals/`, `/carry/`, `/research/`). Existing routes stay intact; `/` gains a prominent link to `/terminal/`.
- Adding Node.js / Vite / React build pipelines.

### Anti-Goals (what would make this a failure even if tests pass)
- **Visual clutter:** putting more than 5 primary controls in the top header or copying `dashboard.html`'s wall of buttons.
- **Indicator drift:** re-implementing SuperTrend or EMA in JavaScript differently from Python backtest math, or including the forming candle in indicator computation so chart lines repaint and disagree with strategy signals.
- **Keyless breakage:** requiring API keys anywhere in `/terminal/`, `/api/terminal/*`, watchlist addition, or `MANUAL` trading.
- **Safety regression:** bypassing `RiskManager`, `ResearchGate`, `LIVE_TRADING_CONFIRM=YES` (for non-testnet LIVE), or `account.user == request.user` / `is_staff` ownership & permission checks.

---

## 3. Architectural Approaches Considered

| Approach | Description | Trade-offs | Decision |
|---|---|---|---|
| **A. Unified Django `/terminal/` + Local Lightweight Charts v4.2.1 + Server Indicator API** | Modular Django views/services + `/api/terminal/*` JSON endpoints + clean ES6 JS modules (`static/js/terminal/*.js`) rendering `LightweightCharts` v4.2.1 with backend-computed indicators. | Zero build step (`uv run python manage.py runserver`), 100% indicator parity with `BacktestEngine`, direct API foundation for Release 3 MCP. Lacks native canvas Fibonacci drawing (mitigated by 1-click TradingView Embed toggle). | **Selected** |
| **B. Separate React/Vite SPA + Django REST API** | Standalone TypeScript SPA with Tailwind + Lightweight Charts talking to DRF. | Highest UI flexibility, but 2–3x longer build time, two runtime processes, Node toolchain maintenance for a solo local terminal. | Rejected |
| **C. Incremental edits to `dashboard.html`** | Add more widgets onto the existing 1,478-line template. | Fastest short-term, but impossible to reach a calm, pleasant TradingView-grade UX on top of legacy markup. | Rejected |

---

## 4. Technical Design & Component Boundaries (Builder-Check Hardened)

### 4.1 Global Constraints
- **Python / Framework:** Python 3.13 (`uv`), Django 5.1, SQLite WAL, zero new third-party Python or Node dependencies for Release 1.
- **Chart Library:** Local `static/js/lightweight-charts.js` (**TradingView Lightweight Charts v4.2.1** — MUST use v4 API: `createChart`, `addCandlestickSeries`, `addLineSeries`, `addHistogramSeries`, `createPriceLine`, `setMarkers`).
- **Timeframes Supported:** `'15m'`, `'1h'`, `'4h'`, `'1d'` (matching `TIMEFRAME_MINUTES` in `apps/strategies/backtest.py`).
- **Closed-Candle Parity:** Chart bars and indicator calculations MUST filter candles with `timestamp__lte=closed_candle_cutoff(timeframe)` (same cutoff as `BacktestEngine` and `TripleSuperTrendStrategy`) so indicators never repaint on forming bars and match signals 100%. Latest live `mark_price` from `DerivativesMetric` is returned separately at top-level `"mark_price"`.
- **Zero-Key Guarantee:** All chart loading, indicator computation, watchlist ticker addition, scanning, and `MANUAL` trade tracking MUST work with empty `api_key` / `api_secret`.
- **Mode Semantics (3 Distinct Enums — Never Conflated):**
  1. **Terminal Trade-Ticket Mode** (`UserTradingProfile.terminal_preferences["trade_mode"]`): `'MANUAL' | 'PAPER' | 'LIVE'` (default `'MANUAL'`). Any logged-in user may switch their own trade-ticket mode in the top bar without touching `SystemGlobalSettings`. When set to `'PAPER'` or `'LIVE'`, `UserTradingProfile.trading_mode` is synced to match (`'PAPER'` / `'LIVE'`); when `'MANUAL'`, `UserTradingProfile.trading_mode` stays untouched.
  2. **Global Scheduler Mode** (`SystemGlobalSettings.execution_mode` in `('SIGNALS', 'EXPERT', 'HYBRID', 'YOLO')` and `strategy_mode` in `('TRIPLE_SUPERTREND', 'MODERATE_TREND', 'FUNDING_SQUEEZE', 'CARRY_ONLY')`): lives in the Settings drawer (`⚙`) and can ONLY be mutated when `request.user.is_staff` (preserving `test_non_staff_cannot_change_global_mode`).
  3. **Position Mode** (`Position.mode` in `('MANUAL', 'PAPER', 'LIVE')`): set per opened trade.
- **LIVE Safety Gate Placement (Preserving Testnet-First Flow):**
  - **View / Terminal API layer (`open_trade` and `take_signal` when target `mode == 'LIVE'`):** MUST enforce `global_settings.allow_live_trading` AND `ResearchGate.evaluate(pair, global_settings, strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode))` for both testnet and non-testnet LIVE orders (returning HTTP 400 with exact reason if blocked).
  - **`ExchangeGateway` layer:** enforces `api_key`/`api_secret` presence AND `LIVE_TRADING_CONFIRM=YES` ONLY for non-testnet accounts (`not account.is_testnet`), preserving the documented Testnet-first workflow.

### 4.2 Data Model Change (Minimal)
- Add `terminal_preferences = models.JSONField(default=dict, blank=True)` to `UserTradingProfile` (`apps/accounts/models.py`) + Django migration.
  - Class constants & helper on `UserTradingProfile`:
    - `ALLOWED_TERMINAL_INDICATORS = ('ema20', 'ema50', 'ema200', 'triple_supertrend', 'bollinger', 'donchian', 'volume', 'rsi14', 'wavetrend')`
    - `ALLOWED_TERMINAL_TIMEFRAMES = ('15m', '1h', '4h', '1d')`
    - `ALLOWED_TERMINAL_TRADE_MODES = ('MANUAL', 'PAPER', 'LIVE')`
    - `get_terminal_preferences() -> dict` merges saved dict over defaults:
      ```python
      {
          "timeframe": "4h",
          "chart_engine": "lightweight",  # "lightweight" | "tradingview"
          "trade_mode": "MANUAL",         # "MANUAL" | "PAPER" | "LIVE"
          "indicators": ["ema200", "triple_supertrend", "volume"],
          "bottom_tab": "positions",
          "right_tab": "trade",
      }
      ```

### 4.3 Indicator Service (`apps/market_data/indicators.py`)
Single source of truth for chart indicator computation, reusing `_ema`, `_rsi`, `_supertrend`, `_wavetrend`, `Bar` from `apps/strategies/backtest.py` and `closed_candle_cutoff` from `apps/market_data/quality.py`:
- **Exact Pinned Parameters (Zero Drift):**
  - `ema20`: `_ema(closes, 20)`
  - `ema50`: `_ema(closes, 50)`
  - `ema200`: `_ema(closes, 200)`
  - `triple_supertrend`: 3 bands via `_supertrend(bars, 10, 1.0)`, `_supertrend(bars, 11, 2.0)`, `_supertrend(bars, 12, 3.0)` (exact `TripleSuperTrendStrategy` params) -> keys `st_1`, `st_2`, `st_3`, each point `{time: int, value: float, color: '#26a69a' | '#ef5350'}`.
  - `bollinger`: `_bollinger(closes, period=20, std_mult=2.0)` (population stdev) -> keys `bb_upper`, `bb_mid`, `bb_lower`.
  - `donchian`: `_donchian(bars, period=20)` (rolling 20-bar high/low inclusive of bar `i`) -> keys `dc_upper`, `dc_lower`.
  - `rsi14`: `_rsi(closes, 14)` -> subpane key `rsi14`.
  - `wavetrend`: `_wavetrend(bars, n1=10, n2=21)` -> subpane keys `wt1`, `wt2`.
  - `volume`: bar volume histogram `{time, value, color}` (`#26a69a66` if `close >= open` else `#ef535066`) -> subpane key `volume`.
- Public function:
  `compute_chart_payload(pair: TradingPair, timeframe: str, indicator_keys: list[str], limit: int = 350, fetch_if_missing: bool = True) -> dict`
- Behavior:
  1. Validate `timeframe in ('15m', '1h', '4h', '1d')` (else raise `ValueError`).
  2. Query closed candles (`timestamp__lte=closed_candle_cutoff(timeframe)`) ordered `-timestamp` sliced `[:limit]`, then reversed ascending. If count `< 220` and `fetch_if_missing` and `pair.exchange`: fetch via `CryptoCollector(pair.exchange.exchange_id, pair.exchange).fetch_and_save_candles(pair.symbol, timeframe=timeframe, limit=min(limit, 300), account=pair.exchange)` inside `try/except`, then re-query closed candles.
  3. Deduplicate strictly ascending Unix timestamps (`int(c.timestamp.timestamp())`) because Lightweight Charts v4 throws on duplicate/non-ascending timestamps.
  4. Compute only requested whitelisted `indicator_keys`, omitting `None` warmup points.
  5. Attach latest `mark_price` from `DerivativesMetric` as `"mark_price": float | None` (without altering closed candles).
  6. Return JSON-serializable dict:
     ```python
     {
         "symbol": pair.symbol,
         "exchange": pair.exchange.exchange_id if pair.exchange else "",
         "timeframe": timeframe,
         "mark_price": float | None,
         "candles": [{"time": ..., "open": ..., "high": ..., "low": ..., "close": ..., "volume": ...}],
         "overlays": { ... },
         "subpanes": { ... },
         "price_lines": [],
         "markers": [],
         "last_bar_ts": int | None,
     }
     ```

### 4.4 Terminal API Endpoints (`apps/execution/terminal_api.py`, mounted under `/api/terminal/`)
All JSON endpoints (`@login_required`), scoped to `account__user=request.user`, designed so Release 3 MCP tools wrap the exact same service functions:
1. `GET /api/terminal/bootstrap/?account_id=&symbol=&timeframe=`
   - Returns: `accounts`, active `account`, `watchlist`, `preferences`, `is_staff`, `global_settings` (safe subset), `risk_policy`, `open_positions` (annotated), `pending_proposals` (annotated), `closed_positions` (last 20), `influencer_ctx`.
2. `GET /api/terminal/chart/?account_id=&symbol=&timeframe=4h&indicators=ema200,triple_supertrend,volume`
   - Calls `compute_chart_payload(...)`, computes active strategy snapshot (`signal`), and populates `price_lines` & `markers` with **explicit precedence**:
     - **Precedence rule:** An active `OPEN` `Position` for `(account, pair)` ALWAYS takes precedence over any `PENDING` `TradeProposal`. If open position exists, emit its Entry, current Stop-Loss, Take-Profit (if set), and stepped trailing ladder lines (from `initial_stop_price` + `trailing_step_r`). Only when NO open position exists for `(account, pair)` do we emit `price_lines` from the latest non-expired `PENDING` `TradeProposal`.
3. `POST /api/terminal/preferences/`
   - JSON body updates `UserTradingProfile.terminal_preferences` (whitelisted keys/values only; if `trade_mode` is `'PAPER'` or `'LIVE'`, syncs `profile.trading_mode`).
4. `POST /api/terminal/watchlist/`
   - `action == "add"`: `{account_id, symbol}` — validates non-empty symbol, tries `collector.ensure_pair(symbol)` first (validates against CCXT public markets, normalizes `min_notional`/`base_asset`/`quote_asset`, sets `is_active=True`); if the exchange is unreachable offline or raises a transport error (not explicit "not found"), falls back cleanly or returns HTTP 400 with the error message on unknown symbol; attempts non-fatal initial public `4h` candle + derivatives fetch.
   - `action == "remove"`: `{account_id, symbol}` — sets `is_active=False` (never deletes historical candles/positions).
5. `POST /api/terminal/action/`
   - Unified JSON POST dispatcher:
     - `scan_pair` / `scan_all`: public derivatives + `4h`/`1h` candles fetch, strategy evaluation, `MANUAL` trailing update, `MANUAL` proposal + Telegram alert in `SIGNALS` mode.
     - `take_signal`: locks `TradeProposal` via `select_for_update()`, validates optional overrides (`actual_entry_price`, `actual_stop_loss`, `actual_size_usd`), respects target mode (`proposal.mode` or explicit `mode` in `MANUAL`/`PAPER`/`LIVE`), enforces `allow_live_trading` + `ResearchGate` for `LIVE`, opens via `ExecutionEngine.open_position(...)`.
     - `skip_signal`: marks pending `TradeProposal` `REJECTED`.
     - `open_trade`: opens direct `MANUAL` / `PAPER` / `LIVE` trade (auto-sizing via `ExecutionEngine.calculate_position_size` if `size_usd` omitted; enforces `allow_live_trading` + `ResearchGate` for `LIVE`; always enforces `RiskManager`).
     - `close_position`:
       - `MANUAL`: `ExecutionEngine.close_manual_position(pos, exit_price=actual_exit_price)` (`apply_slippage=False`).
       - `PAPER`: resolves `exit_price` = explicit `actual_exit_price` (if supplied > 0) else latest `DerivativesMetric.mark_price` else `pos.current_price or pos.entry_price`, then calls `ExecutionEngine.finalize_close(pos, exit_price, "Закрытие из терминала", order_type='MARKET', apply_slippage=True)` (single slippage inside `finalize_close`, never double-applied!).
       - `LIVE`: calls `ExecutionEngine._close_live_position(pos, "Закрытие из терминала")`.
     - `update_settings`: updates `account.balance_usdt` (> 0) and `RiskSettings.max_risk_per_trade_pct` (`0.1..10.0`) for any authenticated owner. Mutating global `execution_mode`, `strategy_mode`, or Telegram settings requires `request.user.is_staff` (returns HTTP 403 if a non-staff user submits global setting keys).

### 4.5 Frontend UI (`templates/terminal.html` + `static/js/terminal/`)
- **Single-page feel, zero build step:**
  - `templates/terminal.html` — clean HTML shell loading Bootstrap 5.3.3, Bootstrap Icons, local `/static/js/lightweight-charts.js`, local `/static/js/tv.js`, `static/css/terminal.css`, and `static/js/terminal/app.js` + `static/js/terminal/chart.js`.
  - **Visual Design ("приятный и понятный для глаза"):**
    - Matte dark surface palette: canvas `#0b0e14`, panels `#131722`, elevated surfaces `#1b202d`, subtle hairline borders `#262c3a`, soft muted text `#8b95a7`, crisp primary text `#e6edf3`, restrained semantic accents (`#26a69a` long/green, `#ef5350` short/red, `#3b82f6` active focus, `#f59e0b` trailing/stop highlight).
    - **Top bar (48px height, max 5 groups):**
      1. Brand (`NAUTILUS`) + Account selector pill.
      2. Active Ticker + Live price & 24h/funding badge.
      3. Timeframe segmented control (`15m | 1h | 4h | 1d`) + **Indicators** dropdown (checkboxes) + `TV` embed toggle.
      4. Mode pill (`SIGNALS · без ключей` / `PAPER` / `LIVE`).
      5. Deposit/Risk readout + Settings gear button (`⚙` opens clean offcanvas drawer for Deposit, Risk %, Mode, Strategy, Telegram bot, and links to legacy Dashboard / Carry / Research).
    - **Left rail (230px, collapsible on mobile):** Watchlist with live CCXT ticker search input (`+ Добавить тикер`), per-ticker strategy status dot, mark price, and quick remove (`×`).
    - **Center canvas (flex-grow ~70%):**
      - Main candlestick pane (`LightweightCharts` v4.2.1) with crosshair OHLCV + active indicator legend strip in top-left corner, plus horizontal `priceLines` for Entry / Stop-Loss / Stepped Ladder (`+1R БУ`, `+2R +1R`, ...).
      - Optional synced lower sub-pane (auto-shown when `rsi14` or `wavetrend` is enabled; volume histogram sits neatly on the bottom 18% of the main pane).
      - One-click switch to `TradingView Embed` container (`tv.js`) for freehand drawing.
    - **Right panel (320px) — 3 tabs:**
      1. **Сделка:** Active signal card (if any) with entry/SL/size/ladder + **«Я вошёл» / «Открыть»** + manual trade ticket (side, entry, SL, auto/manual size, step R).
      2. **Стратегия:** Current strategy selector, live 4h/1h telemetry (`SuperTrend 2↑/1↓`, `EMA200`, `Funding`), and **«Сканировать рынок»** button.
      3. **ИИ / Контекст:** `@crypto_frontman` bias badge, extracted BTC/ETH levels, macro flags, scrollable list of latest videos, and a clean placeholder badge for upcoming Release 2 RAG search & Release 3 MCP agent status.
    - **Bottom dock (collapsible, 220px default):** Tabs for `Открытые позиции`, `Активные сигналы`, `Журнал сделок`, and quick jump to `Carry Radar` / `Research Gate`.
- **Auto-refresh:** Lightweight non-blocking polling every 20s for `/api/terminal/bootstrap/` (updates open position PnL/R and pending signals without resetting chart zoom) + manual refresh button.

---

## 5. What's Left to the Builder / Implementation Plan
- Exact CSS spacing, responsive breakpoints for narrow screens, and offcanvas settings drawer layout.
- Exact chart line color palette for the 3 SuperTrend bands, Bollinger, Donchian, EMA20/50/200, and WaveTrend curves (must stay muted and readable on `#0b0e14`).
- Exact helper decomposition inside `static/js/terminal/chart.js` and `static/js/terminal/app.js`.
- Exact error/empty states (e.g., ticker with `< 220` candles shows candles + gentle notice "Для EMA200 нужно 220 свечей — нажмите Сканировать", never crashes).

---

## 6. Verification Criteria
1. `uv run python manage.py check` — 0 issues.
2. `uv run python manage.py makemigrations --check --dry-run` — no unapplied/missing migrations.
3. Unit & integration tests covering:
   - `compute_chart_payload()` for all 9 indicator keys, ascending/deduplicated timestamps, insufficient candles, invalid timeframe.
   - `/api/terminal/bootstrap/`, `/api/terminal/chart/`, `/api/terminal/preferences/`, `/api/terminal/watchlist/` (`add`/`remove`), `/api/terminal/action/` (`take_signal`, `skip_signal`, `open_trade` in `MANUAL` and `PAPER`, `close_position`, `update_settings` staff vs non-staff).
   - `LIVE` order via `/api/terminal/action/` still blocked when `ResearchGate` fails or `allow_live_trading=False`.
   - Zero-key isolation: opening `/terminal/`, adding a new ticker, loading chart+indicators, taking a `MANUAL` trade, and closing it work with empty `api_key`/`api_secret`.
4. Full existing regression suite (`apps.decision`, `apps.accounts`, `apps.market_data`, `apps.execution`, `apps.strategies`) passes with 0 failures.
5. `uv run graphify update .` succeeds cleanly after implementation.
