# Operations Runbook

This runbook is for PAPER and Testnet operations. LIVE remains blocked by the
ResearchGate, `LIVE_TRADING_CONFIRM=YES`, and the absence of a live carry
executor. No command below guarantees profit or protects against exchange
failure, ADL, stablecoin depeg or a gap through a stop.

## Daily PAPER / Testnet checks

```powershell
uv run python manage.py check
uv run python manage.py run_carry --account 1 --action status
uv run python manage.py reconcile --account 1
uv run python manage.py performance_report --account 1 --days 30 --mode PAPER
```

`performance_report` separates directional and carry PnL and subtracts fees and
funding. A positive balance change alone is not evidence of edge: deposits,
open-position mark-to-market and unaccounted funding can all distort it. Do not
increase allocation from fewer than roughly 30 closed trades per path; use the
JSON output if the paper trial is logged by another process.

Check on the dashboard:

- heartbeat `market_data_scheduler` is fresh;
- heartbeats `price_stream:<id>` and `user_stream:<id>` are fresh if the streams
  are expected to run;
- no unresolved `ORPHAN_POSITION`, `STOP_FAILURE`,
  `RECONCILIATION_UNVERIFIED` or `RECONCILIATION_ERROR` events;
- open positions have a stop, and PAPER carry pairs show both legs, basis,
  funding and uPnL;
- account balance matches the exchange balance.

Stop the scheduler before a manual database migration or reconciliation drill.
Do not run two schedulers against the same account. The in-app services on
`/overview/` are threads inside one web process: in Docker (`web`, 3 workers)
they are not a replacement for the `scheduler` container, and starting both
duplicates the 5-minute cycle. Service controls require `is_staff`.

## Database profiles

Local and default Docker runs use SQLite (`DB_ENGINE` unset or `sqlite`).
PostgreSQL/TimescaleDB is opt-in: set `DB_ENGINE=postgres` and start the
`production` profile, for example
`docker compose --profile production up -d`. The `db` service is disabled
otherwise. This cycle does not migrate existing SQLite history; plan a separate
dump/restore before switching an installation with data.

## Kill switch

From the dashboard: use the Kill Switch button. It closes PAPER positions
locally, sends reduce-only market closes for LIVE positions, cancels active
orders, and attempts to close PAPER carry pairs together.

If the web process is unavailable, use the command without the dashboard:

```powershell
uv run python manage.py kill_switch --account 1 --confirm
```

After the command:

1. Read every error line. A non-zero exit means at least one close/cancel failed.
2. Verify positions and open orders directly on the exchange.
3. Run `reconcile --account 1` and inspect the new reconciliation events.
4. Do not restart the scheduler until the exchange and local state agree.

The command refuses to run without `--confirm`. It cannot close LIVE carry
locally: a one-legged close is worse than leaving the pair for manual handling.
If the exchange API is unavailable, the kill switch cannot close LIVE risk; use
the exchange UI or a second device.

## Reconciliation drill (Testnet)

Use a small position and a separate test account.

1. Open a Testnet position with a reduce-only stop.
2. Cancel the stop manually on the exchange.
3. Run `reconcile --account <id>`.
4. Expect a `STOP_RESTORED` event and exactly one new stop order.
5. Run it again. Expect no duplicate stop.
6. Close the position with the exchange stop or a manual close, then run
   `reconcile` again. Expect either a fill-confirmed `PHANTOM_CLOSE` or an
   `RECONCILIATION_UNVERIFIED` event, never a fabricated close.
7. Temporarily make the fills/open-orders API unavailable. Expect the local
   position to stay `OPEN` and an unverified warning, not a false close.
8. Repeat the drill from a second device so the runbook does not depend on one
   host.

## LIVE preconditions

Do not turn on real money until all of the following are true:

- positive walk-forward OOS and DSR above the configured gate;
- at least two weeks of PAPER with taker fees, the 5 bp directional slippage
  model and no unresolved critical events;
- Testnet stop lifecycle and reconciliation drills completed;
- trade-only API keys, withdrawals disabled, IP whitelist, MFA;
- PostgreSQL and separate scheduler/stream processes;
- a kill-switch drill completed from a second device;
- `SystemGlobalSettings.allow_live_trading` enabled deliberately by a staff user. It now defaults to `False` and migration `accounts/0012` also turns it off in existing databases, so an upgrade requires an explicit opt-in again;
- `LIVE_TRADING_CONFIRM=YES` set deliberately, not by default.
