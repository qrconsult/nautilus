# Performance & Process Isolation Architecture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut warm `GET /signals/` and `GET /api/terminal/bootstrap/` response times to `<= 250 ms` via precomputed `RadarSnapshot` database rows, isolate the market scheduler into a separate OS worker process with a Windows launcher, and optimize `BacktestEngine` quadratic loops to `O(N)` pure Python.

**Architecture:** `apps/strategies/models.py` adds `RadarSnapshot` keyed by `(account, pair, strategy_mode)` with compact `evals_by_tf`, `tf_matrix`, and 24h market fields populated inside `evaluation_cache()` by `RadarSnapshotService`. Web views stop auto-spawning in-process scheduler threads and instead read precomputed DB snapshots in `O(1)` (with write-through only for missing rows), while `manage.py run_scheduler` emits `source='worker'` heartbeats alongside a two-process `scripts/start_dev.ps1` launcher.

**Tech Stack:** Python `>=3.13`, Django `5.1+`, SQLite WAL / PostgreSQL, APScheduler (`BlockingScheduler`), Django `TestCase`, PowerShell (`scripts/start_dev.ps1`).

**Spec:** [2026-11-27-performance-architecture-design.md](file:///D:/qrconsult_backup/nautilus/docs/superpowers/specs/2026-11-27-performance-architecture-design.md)

## Global Constraints

- **Python & dependencies:** Pure Python `>=3.13` and existing Django dependencies only; zero Rust/Cython/PyO3 toolchains and no mandatory external Redis in local dev.
- **Database compatibility:** All queries must run identically on Windows `db.sqlite3` (WAL mode) and PostgreSQL (`docker-compose.yml`); `RadarSnapshot` must live in `apps/strategies/models.py` (avoiding circular imports with `apps/market_data`).
- **Staleness & No-Lookahead parity:** `STALE_AFTER_MINUTES = 15` matches `external_scheduler_active()` (`age_minutes <= 15`); stale snapshots (`> 15 min`) return in `O(1)` without synchronous `GET` recomputation; `_bollinger_stats` and `_donchian` preserve exact zero-lookahead parity and numerical agreement `< 1e-9` at `$95,000–100,000` price levels.
- **Existing contracts:** Preserve `apps/core/tests_heartbeat.py` (`'docker'` -> authoritative `True`, `'in_app'` -> `False`), Terminal watchlist `4h` parity (`bull_supertrends`/`bear_supertrends`), and keyless workflow without exchange API keys.
- **Git hygiene:** Stage only the explicit task files (`git add <files>`); never wipe or mix unrelated uncommitted workspace files.

## Review Focus

1. **Stale `RadarSnapshot` (> 15 min) with offline worker on `GET`:** Must serve existing snapshots in `O(1)` with `is_stale=True` UI/JSON metadata, `0` strategy evaluations, and `0` scheduler auto-spawns (`ensure_scheduler_running` never called). Pinned in Task 4 & Task 5.
2. **Non-builtin `StrategyStudioService` active override (`STUDIO_ACTIVE`) + non-JSON types (`datetime`, `Decimal`) in `RadarSnapshot.scan_payload`:** Must serialize cleanly, resolve via `effective_strategy_mode(global_settings)`, preserve `evals_by_tf['4h']['metrics']` (`bull_supertrends`/`bear_supertrends`), and invalidate on Studio save/activate/delete. Pinned in Task 3 & Task 5.
3. **Float64 cancellation on `$95k–100k` closes & Donchian grid cache collision:** Shifted rolling window in `_bollinger_stats` must match naive two-pass within `1e-9`, and `_indicator_cache_key('trend_breakout', params)` must include `lookback` so `20` and `55` do not collide in `_optimize`. Pinned in Task 1.
4. **Staff user with zero `ExchangeAccount` rows on `/api/system/services/` and cold missing-strategy switch (`radar_strategy='MEAN_REVERSION'`):** `/api/system/services/` must return `snapshots_age_minutes=None, snapshots_stale=False`, and `get_or_compute_for_account` must write-through only missing rows inside `evaluation_cache()`. Pinned in Task 3 & Task 4.
5. **Gratuitous SQLite write locks on `GET` (`rotate_stale_proposals`):** `GET /api/terminal/bootstrap/` must not call `rotate_stale_proposals`, and `GET /signals/` must run an `exists()` check before mutating proposals so clean page loads perform zero proposal writes. Pinned in Task 5.

---

### Task 1: Pure-Python `O(N)` `BacktestEngine` Optimization (`_bollinger_stats` & `_donchian`)

**Files:**
- Modify: `apps/strategies/backtest.py:139-160`, `apps/strategies/backtest.py:555-586`, `apps/strategies/backtest.py:1195-1245`
- Create: `apps/strategies/tests_backtest_perf.py`

**Interfaces:**
- Produces: `_bollinger_stats(closes: list[float], period: int = 20, std_mult: float = 2.0) -> tuple[list[float | None], list[float | None], list[float | None], list[float | None]]`
- Produces: `_donchian(bars: list[Bar], lookback: int) -> tuple[list[float | None], list[float | None]]`
- Updates: `BacktestEngine._indicator_cache_key(strategy, params)` and `BacktestEngine._build_indicators(bars, strategy, params)` and `BacktestEngine._signal_breakout(...)`

- [ ] **Step 1: Write failing parity, precision, cache-key, and anti-lookahead tests in `apps/strategies/tests_backtest_perf.py`**

```python
from datetime import datetime, timedelta, timezone
import math
from django.test import SimpleTestCase
from apps.strategies.backtest import BacktestEngine, Bar, _bollinger_stats, _donchian


def _naive_bollinger(closes, period=20, std_mult=2.0):
    n = len(closes)
    mid, upper, lower, zscore = [None] * n, [None] * n, [None] * n, [None] * n
    for i in range(period - 1, n):
        win = closes[i - period + 1:i + 1]
        m = sum(win) / period
        sd = math.sqrt(sum((x - m) ** 2 for x in win) / period)
        mid[i], upper[i], lower[i] = m, m + std_mult * sd, m - std_mult * sd
        zscore[i] = ((closes[i] - m) / sd) if sd > 1e-12 else 0.0
    return mid, upper, lower, zscore


def _make_bars(closes):
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        Bar(ts=t0 + timedelta(hours=i), open=c, high=c * 1.008, low=c * 0.992, close=c, volume=100.0 + i)
        for i, c in enumerate(closes)
    ]


class BacktestO1IndicatorParityTests(SimpleTestCase):
    def test_bollinger_matches_naive_at_high_btc_prices_and_no_lookahead(self):
        closes = [95000.0 + math.sin(i * 0.17) * 420.0 + (i * 0.35) for i in range(700)]
        mid, up, lo, zs = _bollinger_stats(closes, period=20, std_mult=2.0)
        n_mid, n_up, n_lo, n_zs = _naive_bollinger(closes, period=20, std_mult=2.0)
        for arr, n_arr in ((mid, n_mid), (up, n_up), (lo, n_lo), (zs, n_zs)):
            for i, (a, b) in enumerate(zip(arr, n_arr)):
                if a is None or b is None:
                    self.assertEqual(a, b)
                else:
                    self.assertAlmostEqual(a, b, delta=1e-9, msg=f"mismatch at {i}")
        mutated = list(closes)
        mutated[401] = 150000.0
        m2, _, _, z2 = _bollinger_stats(mutated, period=20, std_mult=2.0)
        self.assertEqual(mid[:401], m2[:401])
        self.assertEqual(zs[:401], z2[:401])

    def test_donchian_excludes_current_bar_and_matches_simulate_parity(self):
        closes = [100.0 + math.sin(i * 0.23) * 8.0 + i * 0.05 for i in range(420)]
        bars = _make_bars(closes)
        up, lo = _donchian(bars, lookback=20)
        self.assertTrue(all(x is None for x in up[:20]))
        for i in range(20, len(bars)):
            self.assertEqual(up[i], max(b.high for b in bars[i - 20:i]))
            self.assertEqual(lo[i], min(b.low for b in bars[i - 20:i]))

    def test_trend_breakout_indicator_cache_key_includes_lookback_and_simulate_parity(self):
        k20 = BacktestEngine._indicator_cache_key('trend_breakout', {'lookback': 20, 'ema_trend': 100})
        k55 = BacktestEngine._indicator_cache_key('trend_breakout', {'lookback': 55, 'ema_trend': 100})
        self.assertNotEqual(k20, k55)
        closes = [100.0 + math.sin(i * 0.15) * 12.0 for i in range(450)]
        bars = _make_bars(closes)
        params = {'lookback': 20, 'ema_trend': 100, 'atr_stop_mult': 2.0, 'atr_tp_mult': 4.0}
        ind = BacktestEngine._build_indicators(bars, 'trend_breakout', params)
        sim_fast = BacktestEngine.simulate(bars, [], params, strategy='trend_breakout', precomputed_indicators=ind)
        ind_no_dc = {k: v for k, v in ind.items() if k not in ('dc_upper', 'dc_lower')}
        sim_ref = BacktestEngine.simulate(bars, [], params, strategy='trend_breakout', precomputed_indicators=ind_no_dc)
        self.assertEqual(sim_fast['trades'], sim_ref['trades'])
        self.assertEqual(sim_fast['metrics'], sim_ref['metrics'])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_backtest_perf -v 2`  
Expected: `ImportError: cannot import name '_donchian' from 'apps.strategies.backtest'`

- [ ] **Step 3: Implement shifted `O(N)` `_bollinger_stats`, monotonic `deque` `_donchian`, cache-key fix, and `_signal_breakout` integration in `apps/strategies/backtest.py`**

Implement in `apps/strategies/backtest.py`:
1. In `_bollinger_stats(closes, period=20, std_mult=2.0)`: maintain an `anchor = closes[0]` shifted sum (`d = x - anchor`, `sum_d`, `sum_d2`), sliding out `closes[i - period] - anchor` on each step `i >= period`, and re-anchoring `(anchor = closes[i - period + 1])` by recomputing exact `sum_d`, `sum_d2` over `[i - period + 1 .. i]` every `REANCHOR_STEP = max(period, 256)` bars so variance `max(0.0, (sum_d2 / period) - mean_d * mean_d)` retains full float64 precision. Preserve existing guards (`period <= 1 or n < period`, `sd > 1e-12`).
2. Add `_donchian(bars: list[Bar], lookback: int) -> tuple[list[float | None], list[float | None]]` using two `collections.deque`s (`max_dq` tracking descending `high` indices, `min_dq` tracking ascending `low` indices): pop expired indices `<= i - lookback - 1`, record `(bars[max_dq[0]].high, bars[min_dq[0]].low)` for `i >= lookback`, **then** push index `i` (strictly excluding bar `i` to preserve no-lookahead). Return `[None] * n, [None] * n` if `lookback <= 0 or n <= lookback`.
3. Update `BacktestEngine._indicator_cache_key('trend_breakout', params)` (lines `1197-1203`) to append `int(params.get('lookback', 20))` when `strategy == 'trend_breakout'`.
4. Update `BacktestEngine._build_indicators` (`'trend_breakout'`) to compute and include `'dc_upper'` and `'dc_lower'` from `_donchian(bars, int(params.get('lookback', 20)))`, and update `_signal_breakout` (`lines 570-571`) to read `indicators.get('dc_upper', [None]*len(bars))[i]` / `dc_lower` when present, falling back to slice `max`/`min` only if absent.

- [ ] **Step 4: Run performance parity & existing optimizer tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_backtest_perf apps.strategies.tests.OptimizerTests -v 2`  
Expected: `OK` (all tests pass, `< 1e-9` float diff, identical trades/metrics).

- [ ] **Step 5: Commit**

```bash
git add apps/strategies/backtest.py apps/strategies/tests_backtest_perf.py
git commit -m "perf(backtest): optimize bollinger and donchian indicators to O(N)"
```

---

### Task 2: `RadarSnapshot` Model, Migration & Batch `DerivativesMetric` Helper

**Files:**
- Modify: `apps/strategies/models.py:300-316`
- Create: `apps/strategies/migrations/0008_radarsnapshot.py`
- Modify: `apps/market_data/quality.py` (append `fetch_latest_metrics_for_pairs`)
- Create: `apps/strategies/tests_snapshots.py`

**Interfaces:**
- Produces model: `apps.strategies.models.RadarSnapshot(account, pair, strategy_mode, action, timeframe, signal_at, last_closed_bar_ts, mark_price, funding_rate, change_24h_pct, volume_24h_usd, open_interest_usd, has_candles, scan_payload, computed_at)` with `unique_together = ('account', 'pair', 'strategy_mode')` and index `(account, strategy_mode, action)`
- Produces helper: `apps.market_data.quality.fetch_latest_metrics_for_pairs(pairs: Iterable[TradingPair]) -> dict[int, DerivativesMetric]`

- [ ] **Step 1: Write failing model & batch metric helper tests in `apps/strategies/tests_snapshots.py`**

```python
from datetime import timedelta
from decimal import Decimal
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric
from apps.market_data.quality import fetch_latest_metrics_for_pairs
from apps.strategies.models import RadarSnapshot


class RadarSnapshotModelAndBatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('snap_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.btc = TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT')
        self.eth = TradingPair.objects.create(exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT')

    def test_radar_snapshot_unique_constraint(self):
        RadarSnapshot.objects.create(account=self.account, pair=self.btc, strategy_mode='AUTO', action='LONG', timeframe='4h')
        with self.assertRaises(IntegrityError):
            RadarSnapshot.objects.create(account=self.account, pair=self.btc, strategy_mode='AUTO', action='SHORT', timeframe='1h')

    def test_fetch_latest_metrics_for_pairs_batches_and_picks_newest_timestamp(self):
        now = timezone.now()
        DerivativesMetric.objects.create(pair=self.btc, mark_price=Decimal('90000'), funding_rate=0.0001, timestamp=now - timedelta(minutes=10))
        newest_btc = DerivativesMetric.objects.create(pair=self.btc, mark_price=Decimal('91000'), funding_rate=0.0002, timestamp=now)
        with self.assertNumQueries(2):
            result = fetch_latest_metrics_for_pairs([self.btc, self.eth])
        self.assertEqual(result[self.btc.id].id, newest_btc.id)
        self.assertNotIn(self.eth.id, result)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_snapshots -v 2`  
Expected: `ImportError: cannot import name 'RadarSnapshot' from 'apps.strategies.models'`

- [ ] **Step 3: Add `RadarSnapshot` to `apps/strategies/models.py`, create migration `0008_radarsnapshot.py`, and add `fetch_latest_metrics_for_pairs` to `apps/market_data/quality.py`**

1. In `apps/strategies/models.py`, append `class RadarSnapshot(models.Model)` with the exact fields from Spec Section 4.1 (`account`, `pair`, `strategy_mode` max_length=32 db_index=True, `action` max_length=8 default='HOLD' db_index=True, `timeframe` max_length=8 default='4h', `signal_at` DateTimeField null/blank, `last_closed_bar_ts` DateTimeField null/blank, `mark_price` DecimalField(20, 8) null/blank, `funding_rate` FloatField null/blank, `change_24h_pct` FloatField null/blank, `volume_24h_usd` FloatField null/blank, `open_interest_usd` FloatField null/blank, `has_candles` BooleanField default=False, `scan_payload` JSONField default=dict blank=True, `computed_at` DateTimeField auto_now=True db_index=True; `Meta`: `unique_together = ('account', 'pair', 'strategy_mode')`, `indexes = [models.Index(fields=['account', 'strategy_mode', 'action'])]`).
2. Generate `apps/strategies/migrations/0008_radarsnapshot.py` via `.\.venv\Scripts\python.exe manage.py makemigrations strategies`.
3. In `apps/market_data/quality.py`, add `fetch_latest_metrics_for_pairs(pairs)`: extract `pair_ids`, return `{}` if empty, annotate `TradingPair.objects.filter(id__in=pair_ids)` with `Subquery(DerivativesMetric.objects.filter(pair_id=OuterRef('pk')).order_by('-timestamp', '-id').values('id')[:1])` to gather non-null metric IDs, then query `DerivativesMetric.objects.filter(id__in=metric_ids)` in 1 query (`<= 2` SQL queries total, portable across SQLite & Postgres) and return `{m.pair_id: m}`.

- [ ] **Step 4: Run migration and tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_snapshots -v 2`  
Expected: `OK` (2 tests pass cleanly).

- [ ] **Step 5: Commit**

```bash
git add apps/strategies/models.py apps/strategies/migrations/0008_radarsnapshot.py apps/market_data/quality.py apps/strategies/tests_snapshots.py
git commit -m "feat(strategies): add RadarSnapshot model and batch metric lookup"
```

---

### Task 3: `RadarSnapshotService` & `StrategyStudioService` Invalidation

**Files:**
- Create: `apps/strategies/snapshots.py`
- Modify: `apps/strategies/studio.py:397-447`
- Modify: `apps/strategies/tests_snapshots.py`

**Interfaces:**
- Produces in `apps/strategies/snapshots.py`:
  - `RadarSnapshotService.STALE_AFTER_MINUTES = 15`
  - `RadarSnapshotService.effective_strategy_mode(global_settings=None) -> str`
  - `RadarSnapshotService.build_scan_payload(multi_scan: dict) -> dict`
  - `RadarSnapshotService.refresh_for_account(account, *, pairs=None, strategy_modes=None, global_settings=None, metric_by_pair=None) -> list[RadarSnapshot]`
  - `RadarSnapshotService.get_or_compute_for_account(account, pairs, *, strategy_mode: str, global_settings=None, metric_by_pair=None) -> tuple[dict[int, RadarSnapshot], dict]`
  - `RadarSnapshotService.invalidate(*, account=None, pair=None, strategy_mode=None) -> int`
- Calls into `apps/strategies/studio.py`: `save_strategy`, `delete_strategy`, `set_active`, `activate_and_sync` call `RadarSnapshotService.invalidate(...)`.

- [ ] **Step 1: Add failing tests for `RadarSnapshotService` (JSON payload serialization, batch refresh, stale O(1) vs missing write-through, `STUDIO_ACTIVE` override & invalidation) to `apps/strategies/tests_snapshots.py`**

```python
from unittest.mock import patch
from apps.accounts.models import SystemGlobalSettings
from apps.strategies.snapshots import RadarSnapshotService
from apps.strategies.studio import StrategyStudioService


class RadarSnapshotServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('svc_u', password='pw')
        self.account = ExchangeAccount.objects.create(user=self.user, name='Bybit', exchange_id='bybit')
        self.pair = TradingPair.objects.create(exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT')
        self.pair2 = TradingPair.objects.create(exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT')
        self.gs = SystemGlobalSettings.get_settings()

    def _fake_eval(self, action='LONG'):
        now = timezone.now()
        return {
            'action': action,
            'strategy': 'triple_supertrend',
            'reason': '3/3 bull',
            'entry_price': Decimal('95000.5'),
            'stop_loss': Decimal('93000.0'),
            'take_profit': Decimal('99000.0'),
            'confidence': 0.8,
            'timeframe': '4h',
            'signal_at': now,
            'source_timeframe': '4h',
            'tf_matrix': [{'tf': '4h', 'label': '4h', 'action': action, 'signal_at': now, 'bars': ['drop_me']}],
            'evals_by_tf': {'4h': {'action': action, 'timeframe': '4h', 'metrics': {'bull_supertrends': 3, 'bear_supertrends': 0}, 'signal_at': now}},
        }

    def test_build_scan_payload_normalizes_json_and_preserves_metrics_without_raw_bars(self):
        payload = RadarSnapshotService.build_scan_payload(self._fake_eval())
        self.assertIsInstance(payload['entry_price'], float)
        self.assertIsInstance(payload['signal_at'], str)
        self.assertEqual(payload['evals_by_tf']['4h']['metrics']['bull_supertrends'], 3)
        self.assertNotIn('bars', payload['tf_matrix'][0])

    def test_refresh_and_stale_passthrough_vs_missing_writethrough(self):
        with patch('apps.strategies.snapshots.evaluate_active_strategy_multitf', return_value=self._fake_eval()) as mock_eval, \
             patch('apps.strategies.snapshots.get_pair_market_snapshot', return_value={'mark_price': 95000.0, 'change_24h_pct': 2.5, 'volume_24h_usd': 1e8, 'open_interest_usd': 5e7, 'funding_pct': 0.01, 'has_candles': True}):
            snaps = RadarSnapshotService.refresh_for_account(self.account, pairs=[self.pair], strategy_modes={'AUTO'}, global_settings=self.gs)
            self.assertEqual(len(snaps), 1)
            self.assertEqual(mock_eval.call_count, 1)

            # Force stale (>15 min) -> GET path returns stale snapshot in O(1) with 0 evals
            RadarSnapshot.objects.filter(id=snaps[0].id).update(computed_at=timezone.now() - timedelta(minutes=25))
            mock_eval.reset_mock()
            by_pair, meta = RadarSnapshotService.get_or_compute_for_account(self.account, [self.pair], strategy_mode='AUTO', global_settings=self.gs)
            self.assertEqual(mock_eval.call_count, 0)
            self.assertTrue(meta['is_stale'])
            self.assertGreater(meta['age_minutes'], 20.0)

            # Missing pair2 triggers write-through only for pair2
            by_pair2, meta2 = RadarSnapshotService.get_or_compute_for_account(self.account, [self.pair, self.pair2], strategy_mode='AUTO', global_settings=self.gs)
            self.assertEqual(mock_eval.call_count, 1)
            self.assertEqual(meta2['recomputed_missing_count'], 1)
            self.assertIn(self.pair2.id, by_pair2)

    def test_effective_mode_studio_override_and_invalidation(self):
        RadarSnapshot.objects.create(account=self.account, pair=self.pair, strategy_mode='STUDIO_ACTIVE', action='LONG', timeframe='4h')
        with patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value={'id': 'custom_1', 'builtin': False}):
            self.assertEqual(RadarSnapshotService.effective_strategy_mode(self.gs), 'STUDIO_ACTIVE')
        with patch('apps.strategies.studio.StrategyStudioService._save_all'):
            StrategyStudioService.save_strategy({'id': 'custom_1', 'name': 'MyRule', 'timeframe': '4h', 'rules': []})
        self.assertFalse(RadarSnapshot.objects.filter(strategy_mode='STUDIO_ACTIVE').exists())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_snapshots -v 2`  
Expected: `ModuleNotFoundError: No module named 'apps.strategies.snapshots'`

- [ ] **Step 3: Implement `apps/strategies/snapshots.py` and hook `RadarSnapshotService.invalidate` into `apps/strategies/studio.py`**

1. In `apps/strategies/snapshots.py`:
   - Define `STALE_AFTER_MINUTES = 15`.
   - `effective_strategy_mode(global_settings=None)`: return `'STUDIO_ACTIVE'` if active non-builtin `StrategyStudioService.get_active_strategy()` exists or `gs.strategy_mode == 'STUDIO_ACTIVE'`, else `(gs.strategy_mode or 'AUTO').upper()`.
   - `build_scan_payload(multi_scan)`: recursively JSON-normalizes `Decimal -> float`, `datetime -> isoformat()`, keeps scalar/compact `metrics` (`bull_supertrends`, `bear_supertrends`, scalar values), and drops large sequence fields (`bars`, `candles`, `series`, `closes`, `highs`, `lows`, `volumes`).
   - `_compute_snapshot_fields(account, pair, strategy_mode, global_settings, metric)`: runs `evaluate_active_strategy_multitf(pair, account, global_settings, strategy_mode=strategy_mode)` + `get_pair_market_snapshot(pair)`, extracts `action`, `timeframe`, `signal_at` (parsed datetime or `None`), `mark_price`/`funding_rate` from `metric` or snapshot, `change_24h_pct`/`volume_24h_usd`/`open_interest_usd`/`has_candles`, and `scan_payload`.
   - `refresh_for_account(...)`: loads existing `(account, pair__in=pairs, strategy_mode__in=modes)`, fetches `metric_by_pair` via `fetch_latest_metrics_for_pairs(pairs)` if omitted, computes all `(pair, mode)` inside one `with evaluation_cache():`, sets explicit `computed_at = timezone.now()`, and commits in a single short `with transaction.atomic():` via `bulk_update` + `bulk_create` (note `bulk_update` does not auto-trigger `auto_now=True`, so pass `'computed_at'` explicitly in `bulk_update` fields!).
   - `get_or_compute_for_account(...)`: loads existing rows for `(account, pair__in=pairs, strategy_mode=mode)` in 1 query. Computes missing pairs only via `refresh_for_account(..., pairs=missing_pairs, strategy_modes={mode})` if `missing_pairs` is non-empty, merges results, computes `oldest_computed_at`, `newest_computed_at`, `age_minutes`, `is_stale = age_minutes > STALE_AFTER_MINUTES` (when snapshots exist), `recomputed_missing_count`.
   - `invalidate(*, account=None, pair=None, strategy_mode=None)`: filters `RadarSnapshot.objects` by non-`None` kwargs and deletes, returning deleted count.
2. In `apps/strategies/studio.py`: call `RadarSnapshotService.invalidate(strategy_mode='STUDIO_ACTIVE')` at the end of `save_strategy`, `delete_strategy`, `set_active`, and inside `activate_and_sync` (invalidating both `'STUDIO_ACTIVE'` and `target_mode` when changed).

- [ ] **Step 4: Run tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_snapshots apps.strategies.tests_studio -v 2`  
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add apps/strategies/snapshots.py apps/strategies/studio.py apps/strategies/tests_snapshots.py
git commit -m "feat(strategies): add RadarSnapshotService with O(1) stale passthrough and Studio invalidation"
```

---

### Task 4: Process Isolation, Local `worker` Heartbeat & `run_scheduler` Throttling

**Files:**
- Modify: `apps/core/runtime_manager.py:144-160`
- Modify: `apps/market_data/management/commands/run_scheduler.py:1-60`
- Modify: `apps/market_data/tasks.py:240-260`, `apps/market_data/tasks.py:560-585`
- Modify: `apps/execution/views.py:70-75`, `apps/execution/views.py:1150-1155`, `apps/execution/views.py:1893-1898`
- Modify: `apps/execution/mvp_views.py:603-620`
- Modify: `apps/core/tests_heartbeat.py`
- Modify: `apps/market_data/tests_scheduler.py`

**Interfaces:**
- Updates `RuntimeServiceManager.external_scheduler_active()` -> `True` for `source in ('docker', 'worker')` and `age_minutes <= 15`
- Updates `run_scheduler.run_full_cycle()` -> runs `run_market_data_scheduler()` every cycle, throttles `backfill_funding()` (`3600s`) and `sync_rss()` (`900s`)
- Updates `GET /api/system/services/` -> accepts optional `?account_id=<id>`, adds `source`, `snapshots_age_minutes`, `snapshots_stale` inside `services['scheduler_heartbeat']`

- [ ] **Step 1: Add failing tests for `'worker'` heartbeat, optional `account_id` + zero-account safety on `/api/system/services/`, GET views never auto-spawning scheduler, and `run_full_cycle` throttling**

Add to `apps/core/tests_heartbeat.py`:
- `test_worker_heartbeat_is_authoritative_and_reports_source_and_snapshot_status`: sets `SystemHeartbeat(source='worker')`, verifies `external_scheduler_active() == True`, GET `/api/system/services/` (user with zero accounts) returns `authoritative=True`, `source='worker'`, `snapshots_age_minutes=None`, `snapshots_stale=False`, and `POST` start returns `409`.
- `test_services_endpoint_reports_snapshot_staleness_for_account`: creates `ExchangeAccount`, `TradingPair`, and `RadarSnapshot` backdated `>15` min, GET `/api/system/services/?account_id=<id>` returns `snapshots_stale=True` and `snapshots_age_minutes >= 15.0`.

Add to `apps/market_data/tests_scheduler.py`:
- `test_run_full_cycle_throttles_funding_backfill_and_rss_sync`: calls `run_full_cycle()` twice inside mock `time.monotonic` stepping `+300s`, asserts `run_market_data_scheduler` called twice, `backfill_funding` called once (`60m` throttle), `sync_rss` called once (`15m` throttle), and after stepping `+960s` `sync_rss` runs a second time while `backfill_funding` stays skipped until `3600s`.
- `test_get_views_do_not_call_ensure_scheduler_running`: patches `RuntimeServiceManager.ensure_scheduler_running` and calls GET `/signals/`, `/`, `/api/signals/live/`, asserting `mock_ensure.assert_not_called()`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe manage.py test apps.core.tests_heartbeat apps.market_data.tests_scheduler -v 2`  
Expected: FAIL (`worker` returns `authoritative=False`, `snapshots_stale` missing, `ensure_scheduler_running` called).

- [ ] **Step 3: Implement process isolation, `worker` marker, scheduler snapshot refresh, throttling, and `/api/system/services/` metadata**

1. In `apps/core/runtime_manager.py`: update `external_scheduler_active()` (`line 155`) to check `(hb.details or {}).get('source') in ('docker', 'worker') and age_minutes <= 15`. Keep `ensure_scheduler_running()` intact only for backwards test compatibility if referenced explicitly, while removing all callers from HTTP views.
2. In `apps/execution/views.py`: delete `RuntimeServiceManager.ensure_scheduler_running()` calls at `dashboard_view` (`line 72`), `signals_desk_view` (`line 1152`), and `api_signals_live_view` (`line 1895`).
3. In `apps/market_data/management/commands/run_scheduler.py`: set `os.environ.setdefault('NAUTILUS_SCHEDULER_SOURCE', 'worker')` at start of `Command.handle()`. Track module timestamps `_LAST_FUNDING_BACKFILL_TS` (`3600` sec) and `_LAST_RSS_SYNC_TS` (`900` sec) via `time.monotonic()` in `run_full_cycle(force_secondary: bool = False)` so `run_market_data_scheduler()` runs first on every cycle, `sync_rss()` at most once per 15 min, and `backfill_funding()` at most once per 60 min (reset timestamps cleanly if `force_secondary=True`).
4. In `apps/market_data/tasks.py`:
   - In `run_market_data_scheduler()` candle check (`lines 242-258`): ensure `('1h', '4h', '12h', '1d')` closed-bar freshness checks run across all active directional accounts (note existing `already_fresh` DB check avoids exchange HTTP calls when latest closed bar + `>=220` bars are already stored).
   - Collect `metric_by_pair[pair.id] = metric` per account and before moving to the next account (whenever `strategy_mode != 'CARRY_ONLY'`), call `RadarSnapshotService.refresh_for_account(acc, pairs=list(pairs), strategy_modes={RadarSnapshotService.effective_strategy_mode(global_settings), strategy_mode, 'AUTO', 'ALL'}, global_settings=global_settings, metric_by_pair=metric_by_pair)`.
   - Include `'pid': os.getpid()` and `'interval_min': 5` in `SystemHeartbeat.details`.
5. In `apps/execution/mvp_views.py` (`api_system_services`, `lines 603-617`): resolve optional `account_id = request.GET.get('account_id')` over `ExchangeAccount.objects.filter(user=request.user)` (first active account if omitted, or `None` if user has no accounts). Compute `snapshots_age_minutes` and `snapshots_stale` from `RadarSnapshot.objects.filter(account=acc)` (newest/oldest `computed_at` for active mode or latest snapshot on account), defaulting to `(None, False)` when empty. Include `'source': (hb.details or {}).get('source') if hb else 'none'`, `'snapshots_age_minutes'`, `'snapshots_stale'` in `heartbeat`.

- [ ] **Step 4: Run heartbeat and scheduler tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.core.tests_heartbeat apps.market_data.tests_scheduler apps.market_data.tests.SchedulerExecutionModeTests -v 2`  
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add apps/core/runtime_manager.py apps/market_data/management/commands/run_scheduler.py apps/market_data/tasks.py apps/execution/views.py apps/execution/mvp_views.py apps/core/tests_heartbeat.py apps/market_data/tests_scheduler.py
git commit -m "feat(scheduler): isolate worker process, compute snapshots, and throttle secondary jobs"
```

---

### Task 5: Wire `RadarSnapshot` Reads & Staleness UI into `/signals/`, `/api/signals/live/`, and `/api/terminal/bootstrap/`

**Files:**
- Modify: `apps/execution/views.py:1232-1238`, `apps/execution/views.py:1356-1460`, `apps/execution/views.py:1643-1865`, `apps/execution/views.py:1930-1985`
- Modify: `apps/execution/terminal_api.py:513-565`, `apps/execution/terminal_api.py:859-930`
- Modify: `templates/signals_desk.html:123-135`
- Modify: `templates/dashboard.html:247-253`, `templates/dashboard.html:346-382`
- Modify: `apps/execution/tests_signals.py`
- Modify: `apps/execution/tests_terminal.py`

**Interfaces:**
- Consumes: `RadarSnapshotService` (`effective_strategy_mode`, `get_or_compute_for_account`, `refresh_for_account`, `invalidate`) & `fetch_latest_metrics_for_pairs`
- Context / JSON additions: `radar_snapshot_age_minutes`, `radar_snapshots_stale`, and worker offline hint when `not (scheduler_status.running or scheduler_external)`.

- [ ] **Step 1: Write failing `O(1)` warm-GET, stale pass-through, 4h parity, zero-write GET, and invalidation tests in `apps/execution/tests_signals.py` and `apps/execution/tests_terminal.py`**

Add to `apps/execution/tests_signals.py`:
- `test_warm_signals_get_uses_precomputed_snapshots_with_zero_strategy_evals_and_stale_banner`: pre-populates `RadarSnapshot` (including backdated `>15` min row), calls `GET /signals/?account_id=<id>` while patching `evaluate_active_strategy_multitf` (must have `0` calls) and asserting clean GET runs `0` `rotate_stale_proposals` updates when no proposals are expired, returns `200`, renders stale notice + offline worker hint `scripts\start_dev.ps1`.
- `test_scan_now_refreshes_radar_snapshot`: mocks collector candles/derivatives + triggers `POST /signals/` `action=scan_now`, verifies `RadarSnapshot` row is updated immediately.

Add to `apps/execution/tests_terminal.py`:
- `test_warm_terminal_bootstrap_reads_4h_snapshot_with_zero_evals_zero_per_pair_market_queries_and_no_rotation`: pre-populates `RadarSnapshot` with `evals_by_tf['4h']` having `action='SHORT'`, `bull_supertrends=0`, `bear_supertrends=3`, `change_24h_pct=-4.2` while top-level multi-TF `action='HOLD'`; calls `GET /api/terminal/bootstrap/` with patches on `evaluate_active_strategy`, `evaluate_active_strategy_multitf`, `get_pair_market_snapshot`, `rotate_stale_proposals` -> asserts `0` calls to all four! Verifies watchlist item has `action='SHORT'`, `bear_supertrends=3`, `change_24h_pct=-4.2` (preserving 4h parity + bull/bear supertrends), and `meta`/`snapshot_stale` is present.

- [ ] **Step 2: Run tests to verify they fail**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.execution.tests_terminal -v 2`  
Expected: FAIL (bootstrap calls `evaluate_active_strategy`, `get_pair_market_snapshot`, `rotate_stale_proposals`, and `/signals/` calls `evaluate_active_strategy_multitf`).

- [ ] **Step 3: Refactor `views.py`, `terminal_api.py`, and templates to consume `RadarSnapshot`**

1. In `apps/execution/terminal_api.py` (`api_terminal_bootstrap`, `lines 513-642`):
   - Remove `rotate_stale_proposals(account)` from `GET`.
   - Resolve `eff_mode = RadarSnapshotService.effective_strategy_mode(global_settings)`.
   - Batch-fetch `metric_by_pair = fetch_latest_metrics_for_pairs(pairs)` and `snap_by_pair, snap_meta = RadarSnapshotService.get_or_compute_for_account(account, list(pairs), strategy_mode=eff_mode, global_settings=global_settings, metric_by_pair=metric_by_pair)`.
   - Build `watchlist` rows directly from `snap_by_pair[p.id]`: read `tf4 = (snap.scan_payload.get('evals_by_tf') or {}).get('4h') or snap.scan_payload`; read `action = tf4.get('action', 'HOLD')`, `metrics = tf4.get('metrics') or {}` for `bull_supertrends`/`bear_supertrends`; read `change_24h_pct`, `volume_24h_usd`, `open_interest_usd`, `funding_pct` / `mark_price` from `metric_by_pair.get(p.id)` with fallback to `snap`.
   - Include `'snapshots_stale': snap_meta['is_stale'], 'snapshots_age_minutes': snap_meta['age_minutes']` in bootstrap JSON.
   - In `_scan_pairs(account, pairs, global_settings)` (`lines 859-930`): after scanning pairs, call `RadarSnapshotService.refresh_for_account(account, pairs=list(pairs), strategy_modes={RadarSnapshotService.effective_strategy_mode(global_settings), 'AUTO'}, global_settings=global_settings)`.
2. In `apps/execution/views.py`:
   - Batch `latest_metrics_by_pair = fetch_latest_metrics_for_pairs(pairs)` in `signals_desk_view` (`line 1643`) and `api_signals_live_view` (`line 1916`).
   - Guard `rotate_stale_proposals(...)` in `signals_desk_view` (`line 1652`) and `api_signals_live_view` (`line 1930`) when `do_refresh` is False by checking `TradeProposal.objects.filter(account=account, status='PENDING', expires_at__lte=now).exists()` first (and still run full stop/TP barrier check when `do_refresh=True` or on `POST`/scheduler) so clean GETs issue zero proposal writes.
   - Replace the `for p in pairs: evaluate_active_strategy_multitf(...)` loop (`lines 1773-1821`) in `signals_desk_view` with `RadarSnapshotService.get_or_compute_for_account(account, list(pairs), strategy_mode=radar_strategy, global_settings=global_settings, metric_by_pair=latest_metrics_by_pair)`: extract `multi_scan = snap.scan_payload`, and when `radar_tf != 'ALL'`, read `(multi_scan.get('evals_by_tf') or {}).get(radar_tf)` (with fallback to `multi_scan`), keeping `tf_matrix` attached.
   - In `signals_desk_view` `set_strategy_mode` (`line 1228`): invalidate `RadarSnapshotService.invalidate(account=account)` (`chosen`) cleanly.
   - In `signals_desk_view` `scan_now` (`line 1356`): after fetching exchange candles & derivatives, call `RadarSnapshotService.refresh_for_account(account, pairs=list(pairs), strategy_modes={scan_strategy}, global_settings=global_settings)`.
   - Pass `radar_snapshot_age_minutes`, `radar_snapshots_stale` to `signals_desk.html` and `scheduler` status payload in `api_signals_live_view`.
3. In `templates/signals_desk.html` (`lines 123-133`) and `templates/dashboard.html` (`lines 247-253`, `346-382`): display snapshot freshness badge (`Снимки: X мин назад` / warning if `radar_snapshots_stale`) and when scheduler worker is stopped show clear guidance to run `scripts\start_dev.ps1` (or `manage.py run_scheduler`).

- [ ] **Step 4: Run signals, terminal & cross-page QA tests to verify pass**

Run: `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals apps.execution.tests_terminal apps.execution.tests_cross_page_qa -v 2`  
Expected: `OK`

- [ ] **Step 5: Commit**

```bash
git add apps/execution/views.py apps/execution/terminal_api.py templates/signals_desk.html templates/dashboard.html apps/execution/tests_signals.py apps/execution/tests_terminal.py
git commit -m "perf(web): serve /signals and /api/terminal/bootstrap from RadarSnapshot in O(1)"
```

---

### Task 6: Windows Dual-Process Dev Launcher (`scripts/start_dev.ps1`) & End-to-End Benchmarks

**Files:**
- Create: `scripts/start_dev.ps1`
- Test/Verify: full test suite + real `db.sqlite3` latency measurement + `run_scheduler --once` verification + `graphify update .`

**Interfaces:**
- Produces script: `scripts/start_dev.ps1` accepting optional `-BindHost 127.0.0.1 -Port 8000` (with graceful `try ... finally` shutdown of child `run_scheduler` process).

- [ ] **Step 1: Write `scripts/start_dev.ps1`**

Ensure `scripts/start_dev.ps1`:
1. Resolves repo root (`Split-Path -Parent $PSScriptRoot`) and checks `.venv\Scripts\python.exe` exists.
2. Runs pre-flight `python manage.py check` and `python manage.py migrate --check` (applying `manage.py migrate` automatically if unapplied migrations exist, failing fast on error).
3. Checks whether `$Port` (default `8000`) already has a listener via `Get-NetTCPConnection -LocalPort $Port -State Listen` and fails with an actionable message if occupied.
4. Ensures `logs/` directory exists and launches `Start-Process -FilePath $Python -ArgumentList 'manage.py','run_scheduler' -WorkingDirectory $RepoRoot -RedirectStandardOutput 'logs\scheduler_dev.out.log' -RedirectStandardError 'logs\scheduler_dev.err.log' -NoNewWindow -PassThru`.
5. Runs `& $Python manage.py runserver "${BindHost}:${Port}"` inside `try { ... } finally { if ($schedProc -and -not $schedProc.HasExited) { Stop-Process -Id $schedProc.Id -Force } }` so Ctrl+C cleanly tears down the worker.

- [ ] **Step 2: Smoke-test PowerShell syntax and single scheduler cycle (`run_scheduler --once`)**

Run:
```powershell
powershell -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('D:\qrconsult_backup\nautilus\scripts\start_dev.ps1', [ref]$null, [ref]$null) | Out-Null; Write-Output 'PS1_OK'"
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py run_scheduler --once
```
Expected: `PS1_OK`, migrations applied cleanly, `run_scheduler --once` updates pairs + populates `RadarSnapshot` + records `SystemHeartbeat(details={'source': 'worker', ...})`.

- [ ] **Step 3: Run full relevant test suite and real warm HTTP latency benchmark on `db.sqlite3`**

Run:
```powershell
.\.venv\Scripts\python.exe manage.py test apps.core apps.market_data apps.strategies apps.execution -v 1
.\.venv\Scripts\python.exe -c "import os, time, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); django.setup(); from django.contrib.auth.models import User; from django.test import Client; u=User.objects.first(); c=Client(); c.force_login(u); t0=time.perf_counter(); r1=c.get('/signals/?account_id=1'); t1=time.perf_counter(); r2=c.get('/api/terminal/bootstrap/?account_id=1'); t2=time.perf_counter(); print('SIG_MS=', round((t1-t0)*1000,1), r1.status_code, 'BOOT_MS=', round((t2-t1)*1000,1), r2.status_code)"
graphify update .
```
Expected: All unit/integration tests pass (`OK`); `SIG_MS <= 250.0`, `BOOT_MS <= 250.0` (both `200`); `graphify update .` exits `0`.

- [ ] **Step 4: Commit**

```bash
git add scripts/start_dev.ps1
git commit -m "chore(dev): add two-process Windows dev launcher scripts/start_dev.ps1"
```

---

## Self-Review Results

- **Spec coverage:** Every section in `docs/superpowers/specs/2026-11-27-performance-architecture-design.md` maps directly to a task: §4.1 -> Tasks 2, 3, 5; §4.2 -> Tasks 4, 6; §4.3 -> Task 1; §5 -> test steps across Tasks 1–6.
- **Type & signature consistency:** `RadarSnapshotService` method names (`effective_strategy_mode`, `build_scan_payload`, `refresh_for_account`, `get_or_compute_for_account`, `invalidate`), field names (`scan_payload`, `change_24h_pct`, `volume_24h_usd`, `open_interest_usd`, `has_candles`, `computed_at`), and `fetch_latest_metrics_for_pairs` match verbatim across Tasks 2, 3, 4, and 5.
- **Proportion & executability:** Unambiguous signatures, verified target lines, exact assertions, and no placeholder TODOs.
