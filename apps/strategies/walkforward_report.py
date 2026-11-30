"""Сводка массового walk-forward: чистая арифметика и вёрстка отчёта.

Живёт отдельно от скрипта прогона, потому что цифрам вердикта доверяет
пользователь, а доверие проверяется тестами, а не глазами.

Главное правило: профит-фактор по пулу считается по сделкам, а не
усреднением готовых PF по парам. Иначе пара с тремя сделками весила бы
столько же, сколько пара с тремястами, и «хорошая» стратегия могла бы
выехать на случайности.
"""

from __future__ import annotations

import statistics

# Критерий пользователя для реальных денег.
USER_MIN_TRADES = 100
USER_MIN_PROFIT_FACTOR = 1.2
USER_MAX_DRAWDOWN_PCT = 20.0

# Совпадает с движком: PF без единого проигрыша — не бесконечность.
MAX_PROFIT_FACTOR = 99.0

_NOT_COUNTED = ('INSUFFICIENT', 'ERROR')


def _num(value, digits: int = 2) -> str:
    """Число в русской записи: 1,23 вместо 1.23."""
    if value is None:
        return '—'
    return f'{float(value):.{digits}f}'.replace('.', ',')


def is_counted(row: dict) -> bool:
    """Связка участвует в статистике (данных хватило и ошибки не было)."""
    return str(row.get('status') or '').upper() not in _NOT_COUNTED


def pooled_profit_factor(rows: list[dict]) -> float:
    """Профит-фактор по пулу: сумма выигрышей / модуль суммы проигрышей."""
    gross_win = sum(float(r.get('gross_win_pct') or 0.0) for r in rows)
    gross_loss = abs(sum(float(r.get('gross_loss_pct') or 0.0) for r in rows))
    if gross_loss > 0:
        return gross_win / gross_loss
    if gross_win > 0:
        return MAX_PROFIT_FACTOR
    return 0.0


def median_or_none(values) -> float | None:
    clean = [float(v) for v in values if v is not None]
    return statistics.median(clean) if clean else None


def passes_criterion(
    row: dict,
    *,
    min_trades: int = USER_MIN_TRADES,
    min_pf: float = USER_MIN_PROFIT_FACTOR,
    max_dd: float = USER_MAX_DRAWDOWN_PCT,
) -> bool:
    """Одна связка (пара + стратегия + ТФ) проходит критерий пользователя."""
    if not is_counted(row):
        return False
    return (
        int(row.get('trades') or 0) >= min_trades
        and float(row.get('profit_factor') or 0.0) > min_pf
        and float(row.get('oos_max_drawdown_pct') or 0.0) <= max_dd
    )


def aggregate(
    rows: list[dict],
    *,
    min_trades: int = USER_MIN_TRADES,
    min_pf: float = USER_MIN_PROFIT_FACTOR,
    max_dd: float = USER_MAX_DRAWDOWN_PCT,
) -> list[dict]:
    """Сводка по парам «стратегия + таймфрейм».

    Медианная просадка идёт в вердикт, худшая показывается рядом: одна
    разогнанная пара не должна ни улучшать, ни ухудшать картину пула.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        if not is_counted(row):
            continue
        groups.setdefault((row.get('strategy'), row.get('timeframe')), []).append(row)

    out: list[dict] = []
    for (strategy, timeframe), sub in sorted(groups.items()):
        trades = sum(int(r.get('trades') or 0) for r in sub)
        pf = pooled_profit_factor(sub)
        median_dd = median_or_none([r.get('oos_max_drawdown_pct') for r in sub])
        out.append({
            'strategy': strategy,
            'timeframe': timeframe,
            'connections': len(sub),
            'trades': trades,
            'profit_factor': pf,
            'median_oos_net_pct': median_or_none([r.get('oos_net_return_pct') for r in sub]),
            'median_dd_pct': median_dd,
            'worst_dd_pct': max(float(r.get('oos_max_drawdown_pct') or 0.0) for r in sub),
            'positive_connections': sum(
                1 for r in sub if float(r.get('oos_net_return_pct') or 0.0) > 0
            ),
            'passed_connections': sum(
                1 for r in sub
                if passes_criterion(r, min_trades=min_trades, min_pf=min_pf, max_dd=max_dd)
            ),
            'verdict': (
                trades >= min_trades
                and pf > min_pf
                and (median_dd or 0.0) <= max_dd
            ),
        })
    return out


def _pf(value: float) -> str:
    text = _num(value, 2)
    return f'{text}*' if value >= MAX_PROFIT_FACTOR else text


def render_markdown(rows: list[dict], meta: dict) -> str:
    """Отчёт для чтения человеком. Цифры — из переданных строк, без догадок."""
    windows = meta.get('windows') or {}
    counted = [r for r in rows if is_counted(r)]
    passed = [r for r in counted if passes_criterion(r)]
    agg = aggregate(rows)
    verdict_ok = [a for a in agg if a['verdict']]
    doomed = [
        r for r in counted
        if int(r.get('trades') or 0) >= USER_MIN_TRADES
        and float(r.get('oos_net_return_pct') or 0.0) < 0
    ]
    skipped = [r for r in rows if not is_counted(r)]

    lines = [
        '# Массовый walk-forward по всем парам с историей',
        '',
        f"- Дата: {meta.get('date', '—')}",
        f"- Код: `{meta.get('git_hash', '—')}`",
        f"- База: `{meta.get('database', '—')}`",
        f"- Пар: **{meta.get('pairs', '—')}**, прогонов: **{meta.get('runs', len(rows))}**, "
        f"участвуют в статистике: **{len(counted)}**",
        f"- Время прогона: {_num(meta.get('duration_sec'), 0)} с",
        '- Критерий: сделок ≥ '
        f"{USER_MIN_TRADES}, профит-фактор > {_num(USER_MIN_PROFIT_FACTOR, 1)}, "
        f"просадка ≤ {_num(USER_MAX_DRAWDOWN_PCT, 0)} %",
        '- Профит-фактор по стратегии считается по сделкам '
        '(сумма выигрышей / модуль суммы проигрышей), а не средним PF по парам.',
        '',
        'Окна: ' + ', '.join(
            f'`{tf}` {w[0]}/{w[1]}/{w[2]} дн.' for tf, w in windows.items()
        ),
        '',
        '## Вердикт по критерию',
        '',
        '| Стратегия | ТФ | Связок | Сделок | PF | Медианная просадка | Худшая просадка | Вердикт |',
        '|---|---|---:|---:|---:|---:|---:|---|',
    ]
    for a in agg:
        lines.append(
            f"| `{a['strategy']}` | `{a['timeframe']}` | {a['connections']} | "
            f"{a['trades']} | {_pf(a['profit_factor'])} | "
            f"{_num(a['median_dd_pct'], 1)} % | {_num(a['worst_dd_pct'], 1)} % | "
            f"{'прошло' if a['verdict'] else 'не прошло'} |"
        )

    lines += [
        '',
        f"Прошли критерий: **{len(verdict_ok)} из {len(agg)}** пар "
        f"«стратегия + таймфрейм». Связок, прошедших критерий по отдельной паре: "
        f"**{len(passed)} из {len(counted)}**.",
        '',
        '## Связки, прошедшие критерий (сделок ≥ '
        f'{USER_MIN_TRADES}, PF > {_num(USER_MIN_PROFIT_FACTOR, 1)}, '
        f'просадка ≤ {_num(USER_MAX_DRAWDOWN_PCT, 0)} %)',
        '',
    ]
    if passed:
        lines += [
            '| Пара | Стратегия | ТФ | Сделок | PF | OOS % | Просадка |',
            '|---|---|---|---:|---:|---:|---:|',
        ]
        for r in sorted(passed, key=lambda r: -float(r.get('profit_factor') or 0)):
            lines.append(
                f"| {r.get('symbol')} | `{r.get('strategy')}` | `{r.get('timeframe')}` | "
                f"{r.get('trades')} | {_pf(float(r.get('profit_factor') or 0))} | "
                f"{_num(r.get('oos_net_return_pct'), 1)} | "
                f"{_num(r.get('oos_max_drawdown_pct'), 1)} % |"
            )
    else:
        lines.append('Ни одна связка критерий не прошла.')

    lines += [
        '',
        f'## Убыточные связки со ≥ {USER_MIN_TRADES} сделок',
        '',
        'Их не нужно возвращать в работу без новой причины.',
        '',
    ]
    if doomed:
        lines += ['| Пара | Стратегия | ТФ | Сделок | PF | OOS % |', '|---|---|---|---:|---:|---:|']
        for r in sorted(doomed, key=lambda r: float(r.get('oos_net_return_pct') or 0))[:40]:
            lines.append(
                f"| {r.get('symbol')} | `{r.get('strategy')}` | `{r.get('timeframe')}` | "
                f"{r.get('trades')} | {_pf(float(r.get('profit_factor') or 0))} | "
                f"{_num(r.get('oos_net_return_pct'), 1)} |"
            )
    else:
        lines.append('Нет: убыточных связок с достаточным числом сделок не нашлось.')

    if skipped:
        lines += [
            '',
            '## Не хватило данных или ошибка',
            '',
            '| Пара | Стратегия | ТФ | Статус | Причина |',
            '|---|---|---|---|---|',
        ]
        for r in skipped[:60]:
            reason = str(r.get('failure_reason') or r.get('error') or '').replace('|', '/')[:120]
            lines.append(
                f"| {r.get('symbol')} | `{r.get('strategy')}` | `{r.get('timeframe')}` | "
                f"{r.get('status')} | {reason} |"
            )

    lines += [
        '',
        '## Что это значит',
        '',
        '- Walk-forward снижает риск самообмана, но не убирает его: '
        'рынок впереди может вести себя иначе, чем в истории.',
        f'- {USER_MIN_TRADES} сделок — минимум для вердикта, а не гарантия прибыли.',
        '- Звёздочка у PF значит, что проигрышных сделок не было совсем: '
        'цифру нельзя читать как «так и будет».',
        '',
    ]
    return '\n'.join(lines)
