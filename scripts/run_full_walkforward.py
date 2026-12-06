"""Массовый walk-forward: все пары с историей x 8 стратегий x 4 таймфрейма.

Результаты пишутся в базу через сам движок (как и в любом другом прогоне),
а сводка — в reports/. Кривые капитала и списки сделок не сохраняются
(`store_curves=False`): иначе 800 связок добавили бы ~450 МБ JSON, который
не читает ни одна страница.

Примеры:

    python scripts/run_full_walkforward.py --pairs BTC/USDT:USDT --timeframes 1d
    python scripts/run_full_walkforward.py --workers 8
    python scripts/run_full_walkforward.py --workers 8 --resume
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

STRATEGIES = [
    'trend_breakout', 'triple_supertrend', 'ema_supertrend', 'moderate_trend',
    'funding_squeeze', 'wave_reversal', 'mean_reversion', 'volatility_squeeze',
]

# Окна как в замере 27.11: иначе цифры не с чем сравнивать.
WINDOWS = {
    '1h': (180, 60, 60),
    '4h': (180, 60, 60),
    '12h': (240, 90, 90),
    '1d': (365, 120, 120),
}

# Столько свечей нужно на прогрев индикаторов (EMA200 + запас).
WARMUP_CANDLES = 250


def _bars_needed(timeframe: str, test_days: int) -> int:
    from apps.strategies.backtest import TIMEFRAME_MINUTES

    minutes = TIMEFRAME_MINUTES.get(timeframe, 60)
    return WARMUP_CANDLES + int(test_days * 1440 / minutes)


def _summary_row(pair, strategy: str, timeframe: str, res) -> dict:
    from apps.strategies.dsr import effective_dsr

    folds = res.fold_results or []
    gross_win = sum(float(f.get('oos_gross_win_pct') or 0.0) for f in folds)
    gross_loss = sum(float(f.get('oos_gross_loss_pct') or 0.0) for f in folds)
    metrics = res.metrics or {}
    dsr = effective_dsr(res)
    return {
        'pair_id': pair.id,
        'symbol': pair.symbol,
        'exchange': pair.exchange.name,
        'strategy': strategy,
        'timeframe': timeframe,
        'status': res.status,
        'folds': int(res.folds),
        'trades': int(res.oos_trades),
        'profit_factor': float(metrics.get('profit_factor', 0) or 0),
        'win_rate_pct': float(metrics.get('win_rate_pct', 0) or 0),
        'oos_net_return_pct': float(res.oos_net_return_pct),
        'oos_max_drawdown_pct': float(res.oos_max_drawdown_pct),
        'oos_sharpe': float(res.oos_sharpe),
        'deflated_sharpe': float(dsr) if dsr is not None else 0.0,
        'gross_win_pct': round(gross_win, 4),
        'gross_loss_pct': round(gross_loss, 4),
        'backtest_id': res.id,
        'failure_reason': res.failure_reason or '',
    }


def _run_task(task: tuple) -> tuple[str, str, float, list[dict]]:
    pair_id, symbol, timeframe, strategies, train_days, test_days, step_days = task
    import django

    django.setup()
    from django.db import close_old_connections

    from apps.exchanges.models import TradingPair
    from apps.strategies.backtest import BacktestEngine

    close_old_connections()
    pair = TradingPair.objects.select_related('exchange').get(id=pair_id)
    t0 = time.time()
    rows: list[dict] = []
    for strategy in strategies:
        try:
            res = BacktestEngine.run_walk_forward(
                pair, strategy=strategy, timeframe=timeframe,
                train_days=train_days, test_days=test_days, step_days=step_days,
                store_curves=False,
            )
            rows.append(_summary_row(pair, strategy, timeframe, res))
        except Exception as exc:  # noqa: BLE001 — одна связка не должна ронять прогон
            rows.append({
                'pair_id': pair.id,
                'symbol': pair.symbol,
                'exchange': pair.exchange.name,
                'strategy': strategy,
                'timeframe': timeframe,
                'status': 'ERROR',
                'folds': 0,
                'trades': 0,
                'profit_factor': 0.0,
                'win_rate_pct': 0.0,
                'oos_net_return_pct': 0.0,
                'oos_max_drawdown_pct': 0.0,
                'oos_sharpe': 0.0,
                'deflated_sharpe': 0.0,
                'gross_win_pct': 0.0,
                'gross_loss_pct': 0.0,
                'backtest_id': None,
                'failure_reason': '',
                'error': f'{type(exc).__name__}: {exc}',
            })
    close_old_connections()
    return symbol, timeframe, time.time() - t0, rows


def _git_hash() -> str:
    try:
        return subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'], cwd=BASE_DIR,
            capture_output=True, text=True, timeout=10,
        ).stdout.strip() or 'unknown'
    except Exception:  # noqa: BLE001 — отчёт не должен падать из-за git
        return 'unknown'


def _build_tasks(pairs, timeframes, strategies, pair_filter):
    tasks: list[tuple] = []
    skipped: list[dict] = []
    for pair in pairs:
        if pair_filter and pair.symbol not in pair_filter:
            continue
        for timeframe in timeframes:
            train_days, test_days, step_days = WINDOWS[timeframe]
            have = pair.candles.filter(timeframe=timeframe).count()
            need = _bars_needed(timeframe, test_days)
            if have < need:
                skipped.append({
                    'symbol': pair.symbol, 'strategy': '—', 'timeframe': timeframe,
                    'status': 'INSUFFICIENT',
                    'failure_reason': f'Свечей {have} < {need}.',
                })
                continue
            tasks.append((
                pair.id, pair.symbol, timeframe, list(strategies),
                train_days, test_days, step_days,
            ))
    return tasks, skipped


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Массовый walk-forward по всем парам с историей',
    )
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--timeframes', nargs='+', default=list(WINDOWS),
                        choices=list(WINDOWS))
    parser.add_argument('--strategies', nargs='+', default=STRATEGIES)
    parser.add_argument('--exchange', default='Research',
                        help='начало названия аккаунта-биржи с историей')
    parser.add_argument('--pairs', nargs='+', default=None,
                        help='символы для дымового прогона')
    parser.add_argument('--resume', action='store_true',
                        help='дочитать чекпойнт и пропустить посчитанное')
    parser.add_argument('--out', default=None,
                        help='базовое имя отчёта без расширения')
    args = parser.parse_args()

    import django

    django.setup()
    from apps.exchanges.models import TradingPair

    from apps.strategies.walkforward_report import aggregate, render_markdown

    out_base = Path(args.out) if args.out else (
        BASE_DIR / 'reports' / f'walkforward_all_pairs_{datetime.now():%Y-%m-%d}'
    )
    if not out_base.is_absolute():
        out_base = BASE_DIR / out_base
    out_base.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_path = out_base.with_suffix('.checkpoint.json')

    pairs = list(
        TradingPair.objects
        .filter(exchange__name__startswith=args.exchange)
        .select_related('exchange')
        .order_by('symbol')
    )
    tasks, skipped = _build_tasks(pairs, args.timeframes, args.strategies, args.pairs)

    rows: list[dict] = list(skipped)
    done: set[tuple] = set()
    if args.resume and checkpoint_path.exists():
        saved = json.loads(checkpoint_path.read_text(encoding='utf-8'))
        rows.extend(saved)
        done = {(r.get('symbol'), r.get('strategy'), r.get('timeframe')) for r in saved}
        print(f'Возобновление: в чекпойнте {len(saved)} строк.', flush=True)

    tasks = [
        t for t in tasks
        if not all((t[1], s, t[2]) in done for s in t[3])
    ]

    total_combos = sum(len(t[3]) for t in tasks)
    print(
        f'Walk-forward: пар {len(pairs)}, задач {len(tasks)}, связок {total_combos}, '
        f'таймфреймы {", ".join(args.timeframes)}, процессов {args.workers}.',
        flush=True,
    )
    if not tasks:
        print('Нечего запускать: всё уже посчитано.', flush=True)

    t_all = time.time()
    finished = 0
    try:
        with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(_run_task, t): t for t in tasks}
            for future in as_completed(futures):
                symbol, timeframe, elapsed, task_rows = future.result()
                rows.extend(task_rows)
                finished += 1
                checkpoint_path.write_text(
                    json.dumps([r for r in rows if r.get('strategy') != '—'],
                               ensure_ascii=False),
                    encoding='utf-8',
                )
                summary = ' | '.join(
                    f"{r['strategy']}={r['oos_net_return_pct']:+.1f}%"
                    f"[{r['status']}, PF {r['profit_factor']:.2f}, {r['trades']}]"
                    for r in task_rows
                )
                print(
                    f'[{finished:02d}/{len(tasks):02d}] {symbol} {timeframe} '
                    f'({elapsed:5.1f}s) | {summary}',
                    flush=True,
                )
    except KeyboardInterrupt:
        print('\nПрервано. Чекпойнт сохранён, продолжение: --resume', flush=True)
        return 130

    meta = {
        'date': datetime.now().strftime('%Y-%m-%d %H:%M'),
        'git_hash': _git_hash(),
        'database': os.getenv('DATABASE_PATH', 'db.sqlite3'),
        'pairs': len({r.get('symbol') for r in rows if r.get('strategy') != '—'}),
        'runs': len([r for r in rows if r.get('strategy') != '—']),
        'windows': {tf: WINDOWS[tf] for tf in args.timeframes},
        'duration_sec': round(time.time() - t_all, 1),
    }

    md_path = out_base.with_suffix('.md')
    json_path = out_base.with_suffix('.json')
    md_path.write_text(render_markdown(rows, meta), encoding='utf-8')
    json_path.write_text(
        json.dumps({'meta': meta, 'aggregate': aggregate(rows), 'rows': rows},
                   ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    checkpoint_path.unlink(missing_ok=True)

    verdicts = aggregate(rows)
    passed = [a for a in verdicts if a['verdict']]
    print(
        f'\nГотово за {meta["duration_sec"]} с. Критерий прошли '
        f'{len(passed)} из {len(verdicts)} пар «стратегия + таймфрейм». '
        f'Отчёт: {md_path}',
        flush=True,
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
