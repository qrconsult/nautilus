"""Resample 1h research candles into 4h / 12h / 1d and run mass walk-forward backtests."""

from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

STRATEGIES = [
    'funding_squeeze',
    'trend_breakout',
    'ema_supertrend',
    'triple_supertrend',
    'moderate_trend',
]

TF_CONFIGS = [
    # (timeframe, train_days, test_days, step_days)
    ('4h', 180, 60, 60),
    ('12h', 240, 90, 90),
    ('1d', 365, 120, 120),
]


def _worker(task: tuple[int, str, int, int, int, list[str]]) -> tuple[str, str, float, list[dict]]:
    pair_id, tf, train_days, test_days, step_days, strategies = task
    import django
    django.setup()
    from django.db import close_old_connections
    from apps.exchanges.models import TradingPair
    from apps.strategies.backtest import BacktestEngine
    from apps.strategies.dsr import effective_dsr

    close_old_connections()
    pair = TradingPair.objects.select_related('exchange').get(id=pair_id)
    t0 = time.time()
    out: list[dict] = []

    for strat in strategies:
        try:
            res = BacktestEngine.run_walk_forward(
                pair,
                strategy=strat,
                timeframe=tf,
                train_days=train_days,
                test_days=test_days,
                step_days=step_days,
            )
            dsr = effective_dsr(res)
            row = {
                'timeframe': tf,
                'symbol': pair.symbol,
                'strategy': strat,
                'status': res.status,
                'approved_for_live': bool(res.approved_for_live),
                'oos_net_return_pct': float(res.oos_net_return_pct),
                'oos_max_drawdown_pct': float(res.oos_max_drawdown_pct),
                'oos_sharpe': float(res.oos_sharpe),
                'deflated_sharpe': float(dsr) if dsr is not None else 0.0,
                'oos_trades': int(res.oos_trades),
                'folds': int(res.folds),
                'profit_factor': float((res.metrics or {}).get('profit_factor', 0)),
                'win_rate_pct': float((res.metrics or {}).get('win_rate_pct', 0)),
                'failure_reason': res.failure_reason or '',
                'backtest_id': res.id,
            }
        except Exception as exc:
            row = {
                'timeframe': tf,
                'symbol': pair.symbol,
                'strategy': strat,
                'status': 'ERROR',
                'approved_for_live': False,
                'oos_net_return_pct': 0.0,
                'oos_max_drawdown_pct': 0.0,
                'oos_sharpe': 0.0,
                'deflated_sharpe': 0.0,
                'oos_trades': 0,
                'folds': 0,
                'profit_factor': 0.0,
                'win_rate_pct': 0.0,
                'failure_reason': str(exc),
                'backtest_id': None,
            }
        out.append(row)

    close_old_connections()
    return tf, pair.symbol, time.time() - t0, out


def main():
    import django
    django.setup()
    from django.db.models import Count
    from apps.exchanges.models import TradingPair
    from apps.market_data.historical_importer import resample_ohlcv
    from apps.market_data.models import Candle

    candidates = (
        TradingPair.objects
        .filter(exchange__name__startswith='Research')
        .annotate(candle_count=Count('candles'))
        .filter(candle_count__gte=2000)
        .select_related('exchange')
        .order_by('symbol', '-candle_count')
    )
    by_symbol: dict[str, TradingPair] = {}
    for p in candidates:
        if p.symbol not in by_symbol:
            by_symbol[p.symbol] = p
    pairs = [by_symbol[s] for s in sorted(by_symbol)]

    # Step 1: Resample 1h candles -> 4h, 12h, 1d locally (zero network)
    t_res = time.time()
    print(f"Resampling 1h -> 4h / 12h / 1d for {len(pairs)} pairs...", flush=True)
    for pair in pairs:
        rows_1h = list(
            Candle.objects.filter(pair=pair, timeframe='1h')
            .order_by('timestamp')
            .values_list('timestamp', 'open', 'high', 'low', 'close', 'volume')
        )
        if not rows_1h:
            continue
        for tf, _, _, _ in TF_CONFIGS:
            agg = resample_ohlcv(rows_1h, tf)
            objs = [
                Candle(pair=pair, timeframe=tf, timestamp=ts, open=o, high=h, low=l, close=c, volume=v)
                for ts, o, h, l, c, v in agg
            ]
            if objs:
                Candle.objects.bulk_create(objs, batch_size=1000, ignore_conflicts=True)
    print(f"Resampling done in {time.time() - t_res:.1f}s.", flush=True)

    # Step 2: Parallel walk-forward across all 3 timeframes
    t_all = time.time()
    all_rows: list[dict] = []
    for tf, train_d, test_d, step_d in TF_CONFIGS:
        t_tf = time.time()
        print(
            f"\n=== Timeframe {tf} ({len(pairs)} pairs x {len(STRATEGIES)} strategies, "
            f"train={train_d}d test={test_d}d step={step_d}d) ===",
            flush=True,
        )
        tasks = [(p.id, tf, train_d, test_d, step_d, STRATEGIES) for p in pairs]
        done = 0
        with ProcessPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker, t) for t in tasks]
            for fut in as_completed(futs):
                _, sym, elapsed, pair_rows = fut.result()
                done += 1
                all_rows.extend(pair_rows)
                summary = " | ".join(
                    f"{r['strategy']}={r['oos_net_return_pct']:+.1f}%[{'LIVE' if r['approved_for_live'] else r['status']}]"
                    for r in pair_rows
                )
                print(f"[{tf} {done:02d}/{len(pairs):02d}] {sym:15s} ({elapsed:4.1f}s) | {summary}", flush=True)
        print(f"=== {tf} finished in {time.time() - t_tf:.1f}s ===", flush=True)

    rows_sorted = sorted(
        all_rows,
        key=lambda r: (r['approved_for_live'], r['oos_sharpe'], r['oos_net_return_pct']),
        reverse=True,
    )

    reports_dir = BASE_DIR / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / 'mass_backtest_multitf_2022_2026.json'
    md_path = reports_dir / 'mass_backtest_multitf_2022_2026.md'
    json_path.write_text(json.dumps(rows_sorted, ensure_ascii=False, indent=2), encoding='utf-8')

    live_pass = [r for r in rows_sorted if r['approved_for_live']]
    oos_pos = [r for r in rows_sorted if r['oos_net_return_pct'] > 0 and r['oos_trades'] > 0]

    lines = [
        f"# Multi-TF Walk-Forward Backtest (4h / 12h / 1d, 2022–2026, {len(pairs)} монет × {len(STRATEGIES)} стратегий)",
        "",
        f"- Всего прогонов: **{len(all_rows)}** | Прошли **LIVE gate**: **{len(live_pass)}** | Положительный OOS: **{len(oos_pos)}**",
        f"- Время расчёта: {time.time() - t_all:.1f} сек.",
        "",
        "## Сравнение таймфреймов",
        "",
        "| Таймфрейм | Прогонов | LIVE PASS | OOS > 0 | Средний OOS Net % | Средний Sharpe |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for tf, _, _, _ in TF_CONFIGS:
        sub = [r for r in all_rows if r['timeframe'] == tf]
        lp = sum(1 for r in sub if r['approved_for_live'])
        pos = sum(1 for r in sub if r['oos_net_return_pct'] > 0 and r['oos_trades'] > 0)
        avg_ret = sum(r['oos_net_return_pct'] for r in sub) / max(1, len(sub))
        avg_sh = sum(r['oos_sharpe'] for r in sub) / max(1, len(sub))
        lines.append(f"| `{tf}` | {len(sub)} | **{lp}** | {pos}/{len(sub)} | {avg_ret:+.2f}% | {avg_sh:.2f} |")

    lines.extend([
        "",
        "## Прошли LIVE Gate",
        "",
        "| # | TF | Монета | Стратегия | OOS Net % | Max DD % | Sharpe | DSR | Сделок | WinRate % | PF |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    if live_pass:
        for i, r in enumerate(live_pass, 1):
            lines.append(
                f"| {i} | `{r['timeframe']}` | **{r['symbol']}** | `{r['strategy']}` | "
                f"{r['oos_net_return_pct']:+.2f}% | {r['oos_max_drawdown_pct']:.2f}% | "
                f"{r['oos_sharpe']:.2f} | {r['deflated_sharpe']:.2f} | "
                f"{r['oos_trades']} | {r['win_rate_pct']:.1f}% | {r['profit_factor']:.2f} |"
            )
    else:
        lines.append("| — | — | Ни одна связка не прошла строгий LIVE gate | — | — | — | — | — | — | — | — |")

    lines.extend([
        "",
        "## Топ-30 связок по OOS Sharpe (4h / 12h / 1d)",
        "",
        "| # | TF | Монета | Стратегия | LIVE | OOS Net % | Max DD % | Sharpe | DSR | Сделок | WinRate % |",
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ])
    for i, r in enumerate(rows_sorted[:30], 1):
        gate = 'PASS' if r['approved_for_live'] else 'BLOCK'
        lines.append(
            f"| {i} | `{r['timeframe']}` | {r['symbol']} | `{r['strategy']}` | {gate} | "
            f"{r['oos_net_return_pct']:+.2f}% | {r['oos_max_drawdown_pct']:.2f}% | "
            f"{r['oos_sharpe']:.2f} | {r['deflated_sharpe']:.2f} | "
            f"{r['oos_trades']} | {r['win_rate_pct']:.1f}% |"
        )

    lines.extend([
        "",
        "## Сводка по стратегиям и таймфреймам",
        "",
        "| TF | Стратегия | LIVE PASS | OOS > 0 | Средний OOS Net % | Средний Sharpe |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for tf, _, _, _ in TF_CONFIGS:
        for strat in STRATEGIES:
            sub = [r for r in all_rows if r['timeframe'] == tf and r['strategy'] == strat]
            lp = sum(1 for r in sub if r['approved_for_live'])
            pos = sum(1 for r in sub if r['oos_net_return_pct'] > 0 and r['oos_trades'] > 0)
            avg_ret = sum(r['oos_net_return_pct'] for r in sub) / max(1, len(sub))
            avg_sh = sum(r['oos_sharpe'] for r in sub) / max(1, len(sub))
            lines.append(f"| `{tf}` | `{strat}` | {lp}/{len(sub)} | {pos}/{len(sub)} | {avg_ret:+.2f}% | {avg_sh:.2f} |")

    md_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f"\nALL DONE in {time.time() - t_all:.1f}s! LIVE PASS: {len(live_pass)}/{len(all_rows)}. Report: {md_path}", flush=True)


if __name__ == '__main__':
    main()
