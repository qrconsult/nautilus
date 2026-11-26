# YOLO Orchestrator and Execution Modes

This document describes the Phase A slice implemented around the three trading paths.

## Implemented

### Orchestrator

- `PathConfig` stores runtime configuration for `MARKET_MAKING`, `CARRY`, and `DIRECTIONAL`.
- `OrchestratorDecision` is an audit record: mode, trade mode, regime, allocations, reasons, and risk snapshot.
- `apps/strategies/orchestrator.py` checks:
  - data quality;
  - ResearchGate for LIVE;
  - whether a path has a ready executor;
  - cash fallback (100% cash is valid);
  - `yolo_max_gross_pct`;
  - `yolo_max_path_pct`.
- `SystemGlobalSettings`:
  - `execution_mode`: `EXPERT`, `HYBRID`, `YOLO`;
  - `yolo_cash_buffer_pct` (default 30%);
  - `yolo_max_gross_pct` (default 70%);
  - `yolo_max_path_pct` (default 35%);
  - `carry_execution_enabled` (default False);
  - `carry_min_net_apr_pct`, `carry_max_basis_pct`, `carry_max_leverage`,
    `carry_margin_buffer_pct`, `carry_max_positions`,
    `carry_max_price_age_minutes`;
  - `market_making_enabled` (default False).
- `PathConfig` has two separate readiness flags:
  - `execution_ready` means a tested PAPER executor exists;
  - `live_ready` means the LIVE executor, exchange-side protection and
    reconciliation have been tested. It is False for carry and market-making.

### Carry PAPER executor (Path 2)

- `apps/strategies/carry_execution.py` implements a paired-leg PAPER executor:
  - buys the spot leg and shorts the same base quantity on the USDT perpetual;
  - rejects missing/stale spot or perp quotes, basis above the limit, negative
    current funding, insufficient margin buffer, and unsupported assets;
  - sizes both legs from balance x capital budget x (1 - margin buffer) with
    leverage capped at 2x;
  - charges entry/exit taker fees and slippage on both legs;
  - accrues funding only from settled `FundingHistory` rows, once per timestamp;
  - closes both legs together on negative funding, basis breach, a perp adverse
    move, kill switch, or manual command.
- `CarryPosition` and `CarryFundingPayment` store the pair, legs, basis, fees,
  funding, realized/unrealized PnL and close reason.
- The scheduler marks and closes open carry positions every cycle. It opens new
  carry positions only when `execution_mode=YOLO`, `carry_execution_enabled` is
  on, the engine's analysis is actionable, and the orchestrator allocates a
  positive carry budget. HYBRID only marks; EXPERT is manual.
- Directional and carry positions cannot coexist on the same pair. The scheduler
  also skips a directional entry when a carry position is already open.
- `Kill Switch` closes PAPER carry pairs. It refuses to close LIVE carry locally,
  because a one-legged close is worse than leaving the pair untouched.
- Carry requires `DerivativesMetric.spot_price`; the collector fetches spot only
  for BTC/ETH. Without it, the path stays `UNAVAILABLE` instead of guessing.
- LIVE carry is explicitly rejected. `PathConfig.live_ready=False` and
  `CarryEngine.open(mode='LIVE')` raise, so the orchestrator reports
  `BLOCKED_LIVE`.

```powershell
# Inspect recent carry positions
uv run python manage.py run_carry --account 1 --action status

# Mark/accrue/close existing PAPER carry positions (no new entries)
uv run python manage.py run_carry --account 1 --action mark

# Manual PAPER entry (normally the YOLO scheduler decides)
uv run python manage.py run_carry --account 1 --action open --pair BTC/USDT:USDT --capital-pct 10

# Close all PAPER carry positions
uv run python manage.py run_carry --account 1 --action close --reason manual
```

### Risk Manager

- `RiskSettings.max_gross_exposure_pct` (default 100%) limits total open notional.
- `RiskSettings.max_correlated_exposure_pct` (default 70%) and `correlation_threshold` (default 0.70) limit a same-side correlated cluster using 1h returns.
- If history is missing, same-side positions are treated as correlated (fail-closed).
- The existing checks remain: risk per trade, daily/total drawdown, open positions, leverage, stop direction, cooldown.

### Execution modes

- `EXPERT`: scheduler records signals and sends alerts, but does not auto-execute. Manual orders stay on the dashboard.
- `HYBRID`: scheduler creates a `TradeProposal`; no order is sent. The dashboard shows Confirm/Reject.
  - Confirm re-runs `RiskManager` through `ExecutionEngine.open_position`.
  - LIVE proposals additionally re-check `ResearchGate` and the LIVE confirmation.
  - Proposals expire after 30 minutes.
- `YOLO`: scheduler executes through `ExecutionEngine` only after the orchestrator returns a ready path.
  - The directional path budget is split across `RiskSettings.max_open_positions`.
  - `capital_pct` is passed into risk-based sizing.
  - `RiskManager` still enforces gross and correlation limits.

Current allocation is readiness- and cap-based, not performance-based. A path
with recent losses is not automatically cut, and a path with two winning trades
is not automatically expanded. `performance_report` is the evidence source for
a later allocator; do not wire it into sizing until each path has enough closed
trades (roughly 30+) and the ResearchGate has accepted the underlying strategy.

PAPER directional fills apply 5 bp adverse slippage on entry and exit
(`ExecutionEngine.PAPER_SLIPPAGE_PCT`). Carry applies its own per-leg slippage.
This is a conservative model, not exchange truth: latency, queue position,
partial fills and gap slippage beyond the trigger are still missing.

### Realtime execution streams

`apps/execution/streaming.py` adds CCXT Pro WebSocket streams without making the
REST scheduler optional:

- Public ticker stream (`run_stream --mode price`) drives PAPER stop-loss,
  take-profit and trailing logic with a per-symbol throttle (default 1 second).
  It is useful because the 5-minute scheduler can otherwise miss a wick.
- Private user stream (`run_stream --mode user`) watches order updates and
  mirrors exchange-side stop/TP fills into the local database. That closes the
  gap where the exchange had already closed a LIVE position but the dashboard
  still showed it as open.
- `--mode both` runs both; if the account has no API keys, only the public
  stream starts.
- LIVE price ticks never close a position locally. The exchange-side
  reduce-only stop remains authoritative; the private stream only records its
  fill. This avoids a race between a local market close and an exchange stop.
- The private stream requires API keys, refuses a real-money account without
  `LIVE_TRADING_CONFIRM=YES`, and never opens a new position.
- Heartbeats: `price_stream:<account_id>` and `user_stream:<account_id>`.

```powershell
# PAPER: fast local stops, no API keys needed
uv run python manage.py run_stream --account 1 --mode price

# Testnet: mirror exchange stop fills
uv run python manage.py run_stream --account 1 --mode user

# Both, with explicit symbols and a smoke-test duration
uv run python manage.py run_stream --account 1 --mode both `
  --symbols BTC/USDT:USDT,ETH/USDT:USDT --duration 60
```

This is event delivery, not HFT: it does not add an L2 order book, inventory
management, cancel/replace, or a paired-leg executor. The scheduler remains the
source of truth for candles, funding and periodic reconciliation.

### LIVE reconciliation

`ExecutionEngine.reconcile_live_positions` now cross-checks three exchange
sources instead of trusting `fetch_positions` alone:

- **positions** — which local LIVE positions still exist;
- **open orders** — whether each position has a real reduce-only stop, and
  re-places it if the stop disappeared;
- **fills / stop-order status** — independent confirmation before a local
  position is marked closed.

If a position disappears from the exchange but neither a fill nor a filled stop
confirms the close, the local record is left `OPEN` and a
`RECONCILIATION_UNVERIFIED` CRITICAL event is written. The system does not fake
a close on an empty positions response. An untracked exchange stop is adopted
into the local `Order` table; a missing stop is restored. Duplicate stop
protection is avoided when `fetch_open_orders` is unavailable, when the stop's
status is unknown, or when the stop still shows as open by direct `fetch_order`.

The gateway requests the exchange's conditional/trigger order bucket in addition
to regular open orders. On Bybit this is required: `fetch_open_orders` without
`stop=True` does not return conditional stops, and `fetch_order` needs
`acknowledged=True` (plus `stop=True` for a stop).

```powershell
# Manual reconciliation without the dashboard
uv run python manage.py reconcile --account 1
```

### ResearchGate

ResearchGate now selects the backtest that matches `strategy_mode`:

- `MODERATE_TREND` -> `moderate_trend`
- `FUNDING_SQUEEZE` -> `funding_squeeze`
- `CARRY_ONLY` -> `funding_squeeze`

This prevents a LIVE approval from being checked against an unrelated strategy.

### UI and operations

- Dashboard badge shows the current execution mode.
- `/profile/settings/` allows staff to change the global mode, YOLO limits and
  carry risk settings.
- Dashboard shows the current orchestrator allocation and reasons.
- Dashboard shows open carry pairs with basis, funding and unrealized PnL.
- Dashboard shows pending Hybrid proposals with Confirm/Reject.
- Management commands:

```powershell
uv run python manage.py orchestrate --account-id 1 --mode YOLO --trade-mode PAPER --no-save
uv run python manage.py reconcile --account 1
uv run python manage.py kill_switch --account 1 --confirm
uv run python manage.py performance_report --account 1 --days 30 --mode PAPER
```

`kill_switch` exists specifically for the case when the web UI is unavailable;
without `--confirm` it refuses to do anything.

## Path statuses

| Status | Meaning |
|---|---|
| `READY` | Path allowed and executor is available. |
| `WAIT` | Edge condition not met (for example, carry below threshold). |
| `ANALYTICS_ONLY` | Edge exists, but execution is not implemented. |
| `BLOCKED` | Data quality failed. |
| `BLOCKED_LIVE` | LIVE blocked by ResearchGate, missing live confirmation, or a path without a tested LIVE executor. |
| `DISABLED` | Path disabled in `PathConfig`. |
| `UNAVAILABLE` | Pair/data/executor missing. |

## Hard boundaries

YOLO cannot bypass:

- `ResearchGate` for LIVE;
- `RiskManager` (risk per trade, drawdown, open positions, gross exposure, correlation cluster, cooldown);
- data quality gate;
- Kill Switch;
- `LIVE_TRADING_CONFIRM=YES`;
- reduce-only stops and reconciliation.

HYBRID cannot bypass them either: confirmation is a user action, not a risk override.

## Not implemented

- **Market-making**: no L2 order book, toxicity filters, inventory engine, or cancel/replace. The path stays `DISABLED`/`UNAVAILABLE`.
- **LIVE carry**: the PAPER paired-leg executor exists, but there is no live
  spot+perp executor, margin-mode handling, ADL handling, or two-leg
  reconciliation. LIVE carry stays `BLOCKED_LIVE`.
- **Portfolio-level allocator**: the scheduler splits the directional budget across slots; it is not a full portfolio optimizer.
- **Infrastructure**: SQLite + APScheduler remain the default local runtime. Docker Compose now provides PostgreSQL/TimescaleDB and Redis plus separate `web`, `scheduler` and `stream` containers; Celery/beat are not added in this slice. SQLite write contention is still a limitation for local multi-process runs.
- **Profitability**: none of the current OOS results pass the configured DSR/drawdown gates. Paper PnL is not evidence of future profit.

## Next steps

1. Run the PAPER carry executor and the scheduler for at least two weeks;
   verify funding accrual, basis exits, mark-to-market PnL and kill switch.
2. Run `reconcile` and the kill-switch drill on Testnet with real API keys;
   verify stop restoration, unverified-close handling and orphan detection.
3. Implement the live spot+perp paired-leg executor (margin mode, partial-fill
   handling, ADL, two-leg reconciliation) only after PAPER evidence.
4. Add Celery/beat if the scheduler must run as a managed background service.
5. Implement L2 order book, inventory and cancel/replace for market-making (Path 1).
6. Add a portfolio-level allocator based on path-level PnL/fees/funding.
7. Do not enable LIVE without positive OOS/DSR and an explicit
   `LIVE_TRADING_CONFIRM=YES`.
