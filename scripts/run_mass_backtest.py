"""Mass walk-forward backtest across all loaded research coins (2022-2026).

Runs pairs in parallel across CPU cores and saves a sorted Markdown report to
reports/mass_backtest_2022_2026.md + JSON to reports/mass_backtest_2022_2026.json.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

DEFAULT_STRATEGIES = [
    'funding_squeeze',
    'trend_breakout',
    'ema_supertrend',
    'triple_supertrend',
    'moderate_trend',
]


def _run_pair_worker(task: tuple[int, list[str], str, int, int, int]) -> tuple[str, float, list[dict]]:
    pair_id, strategies, timeframe, train_days, test_days, step_days = task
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
                timeframe=timeframe,
                train_days=train_days,
                test_days=test_days,
                step_days=step_days,
            )
            dsr = effective_dsr(res)
            row = {
                'symbol': pair.symbol,
                'exchange': pair.exchange.name,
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
                'params': res.params or {},
                'failure_reason': res.failure_reason or '',
                'backtest_id': res.id,
            }
        except Exception as exc:
            row = {
                'symbol': pair.symbol,
                'exchange': pair.exchange.name,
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
                'params': {},
                'failure_reason': str(exc),
                'backtest_id': None,
            }
        out.append(row)

    close_old_connections()
    return pair.symbol, time.time() - t0, out


def main():
    parser = argparse.ArgumentParser(description="Mass walk-forward backtest across loaded research coins")
    parser.add_argument('--timeframe', default='1h', choices=['15m', '1h', '4h', '1d'])
    parser.add_argument('--train-days', type=int, default=180)
    parser.add_argument('--test-days', type=int, default=60)
    parser.add_argument('--step-days', type=int, default=60)
    parser.add_argument('--strategies', nargs='+', default=DEFAULT_STRATEGIES)
    parser.add_argument('--min-candles', type=int, default=2000)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()

    import django
    django.setup()
    from django.db.models import Count
    from apps.exchanges.models import TradingPair

    candidates = (
        TradingPair.objects
        .filter(exchange__name__startswith='Research')
        .annotate(candle_count=Count('candles'))
        .filter(candle_count__gte=args.min_candles)
        .select_related('exchange')
        .order_by('symbol', '-candle_count')
    )
    by_symbol: dict[str, TradingPair] = {}
    for p in candidates:
        if p.symbol not in by_symbol:
            by_symbol[p.symbol] = p

    pairs = [by_symbol[s] for s in sorted(by_symbol)]
    print(
        f"Mass walk-forward: {len(pairs)} pairs x {len(args.strategies)} strategies "
        f"(tf={args.timeframe}, train={args.train_days}d, test={args.test_days}d, step={args.step_days}d, workers={args.workers})",
        flush=True,
    )

    tasks = [
        (p.id, list(args.strategies), args.timeframe, args.train_days, args.test_days, args.step_days)
        for p in pairs
    ]

    rows: list[dict] = []
    t_all = time.time()
    done = 0

    with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = [pool.submit(_run_pair_worker, t) for t in tasks]
        for fut in as_completed(futs):
            sym, elapsed, pair_rows = fut.result()
            done += 1
            rows.extend(pair_rows)
            summary = " | ".join(
                f"{r['strategy']}={r['oos_net_return_pct']:+.1f}%[{'LIVE' if r['approved_for_live'] else r['status']}]"
                for r in pair_rows
            )
            print(f"[{done:02d}/{len(pairs):02d}] {sym:15s} ({elapsed:5.1f}s) | {summary}", flush=True)

    rows_sorted = sorted(
        rows,
        key=lambda r: (r['approved_for_live'], r['oos_sharpe'], r['oos_net_return_pct']),
        reverse=True,
    )

    reports_dir = BASE_DIR / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    json_path = reports_dir / 'mass_backtest_2022_2026.json'
    md_path = reports_dir / 'mass_backtest_2022_2026.md'

    json_path.write_text(json.dumps(rows_sorted, ensure_ascii=False, indent=2), encoding='utf-8')

    live_pass = [r for r in rows_sorted if r['approved_for_live']]
    oos_pos = [r for r in rows_sorted if r['oos_net_return_pct'] > 0 and r['oos_trades'] > 0]

    lines = [
        f"# Mass Walk-Forward Backtest (2022–2026, {len(pairs)} монет × {len(args.strategies)} стратегий)",
        "",
        f"- Таймфрейм: `{args.timeframe}` | Train: `{args.train_days}d` | Test (OOS): `{args.test_days}d` | Step: `{args.step_days}d`",
        f"- Всего прогонов: **{len(rows)}** | Прошли **LIVE gate**: **{len(live_pass)}** | Положительный OOS: **{len(oos_pos)}**",
        f"- Время расчёта: {time.time() - t_all:.1f} сек.",
        "",
        "## Прошли LIVE Gate (готовы к допуску)",
        "",
        "| # | Монета | Стратегия | OOS Net % | Max DD % | Sharpe | DSR | Сделок | WinRate % | PF |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if live_pass:
        for i, r in enumerate(live_pass, 1):
            lines.append(
                f"| {i} | **{r['symbol']}** | `{r['strategy']}` | "
                f"{r['oos_net_return_pct']:+.2f}% | {r['oos_max_drawdown_pct']:.2f}% | "
                f"{r['oos_sharpe']:.2f} | {r['deflated_sharpe']:.2f} | "
                f"{r['oos_trades']} | {r['win_rate_pct']:.1f}% | {r['profit_factor']:.2f} |"
            )
    else:
        lines.append("| — | Ни одна связка не прошла строгий LIVE gate | — | — | — | — | — | — | — | — |")

    lines.extend([
        "",
        "## Топ-25 связок по OOS Sharpe (все прогоны)",
        "",
        "| # | Монета | Стратегия | LIVE | OOS Net % | Max DD % | Sharpe | DSR | Сделок | WinRate % |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ])
    for i, r in enumerate(rows_sorted[:25], 1):
        gate = 'PASS' if r['approved_for_live'] else 'BLOCK'
        lines.append(
            f"| {i} | {r['symbol']} | `{r['strategy']}` | {gate} | "
            f"{r['oos_net_return_pct']:+.2f}% | {r['oos_max_drawdown_pct']:.2f}% | "
            f"{r['oos_sharpe']:.2f} | {r['deflated_sharpe']:.2f} | "
            f"{r['oos_trades']} | {r['win_rate_pct']:.1f}% |"
        )

    lines.extend([
        "",
        "## Сводка по стратегиям",
        "",
        "| Стратегия | LIVE PASS | OOS > 0 | Средний OOS Net % | Средний Sharpe |",
        "|---|---:|---:|---:|---:|",
    ])
    for strat in args.strategies:
        sub = [r for r in rows if r['strategy'] == strat]
        lp = sum(1 for r in sub if r['approved_for_live'])
        pos = sum(1 for r in sub if r['oos_net_return_pct'] > 0 and r['oos_trades'] > 0)
        avg_ret = sum(r['oos_net_return_pct'] for r in sub) / max(1, len(sub))
        avg_sh = sum(r['oos_sharpe'] for r in sub) / max(1, len(sub))
        lines.append(f"| `{strat}` | {lp}/{len(sub)} | {pos}/{len(sub)} | {avg_ret:+.2f}% | {avg_sh:.2f} |")

    md_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f"\nDONE in {time.time() - t_all:.1f}s! LIVE PASS: {len(live_pass)}/{len(rows)}. Report: {md_path}", flush=True)


if __name__ == '__main__':
    main()
