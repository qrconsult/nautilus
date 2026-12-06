"""Аудит математики стратегии: бутстрэп по закрытым сделкам.

Модуль считает только числа: ни моделей, ни базы, ни импортов из backtest.
Так его можно проверять через SimpleTestCase и вызывать из management-команды.

R сделки берётся как pnl / risk_usd, а не return_pct / 100: notional мог быть
урезан плечом или лимитом доли капитала, и return_pct меряется от notional,
тогда как risk_usd — это деньги, реально стоящие под стопом.
"""

import math
import random
from datetime import date

from apps.strategies.dsr import TRIALS_MULTIPLICITY

DEFAULT_RISK_PCT = 1.0
DEFAULT_ITERATIONS = 1000
DEFAULT_SEED = 20261204

# Число испытаний для DSR, если отчёт собран без явных значений:
# 776 — весь перебор одной кампании, 12416 — все перебранные комбинации.
DEFAULT_TRIALS_CAMPAIGN = TRIALS_MULTIPLICITY
DEFAULT_TRIALS_COMBOS = 12416

# Меньше двух сделок — выборка не описывает распределение.
MIN_TRADES = 2

# Прибыльных сделок нет либо убыточных нет: профит-фактор не определён.
PF_CAP = 99.0
PF_BREAKEVEN = 1.0

# Разорение — капитал просел вдвое от стартового.
RUIN_EQUITY = 0.5

# Порог, выше которого просадка считается неприемлемой.
DD_ALERT_PCT = 20.0

# Проверка серий осмысленна, когда в каждой группе хотя бы по 10 наблюдений.
MIN_RUNS_SIDE = 10

# Двусторонний порог значимости 5 %: 1,96 сигмы.
RUNS_Z_CRITICAL = 1.96

RESULT_KEYS = (
    'iterations', 'pf_p5', 'pf_p50', 'pf_p95', 'dd_p95',
    'prob_pf_below_1', 'prob_dd_above_20', 'prob_ruin_50', 'sample',
)


def _r_multiples(trades):
    """R-мультипликаторы пригодных сделок; сделки без риска отбрасываются."""
    multiples = []
    for trade in trades or []:
        risk_usd = trade.get('risk_usd') or 0.0
        if risk_usd <= 0:
            continue
        pnl = trade.get('pnl') or 0.0
        multiples.append(pnl / risk_usd)
    return multiples


def _profit_factor(multiples):
    """Сумма плюсов делить на модуль суммы минусов, с краевыми случаями."""
    gains = 0.0
    losses = 0.0
    for r in multiples:
        if r > 0:
            gains += r
        elif r < 0:
            losses -= r
    if losses <= 0.0:
        return PF_CAP if gains > 0.0 else 0.0
    return gains / losses


def _percentile(ordered, q):
    """Процентиль по отсортированному списку с линейной интерполяцией."""
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = q * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def _simulate(multiples, risk_pct):
    """Прогон кривой капитала: (максимальная просадка в процентах, капитал)."""
    step = risk_pct / 100.0
    equity = 1.0
    peak = 1.0
    worst = 0.0
    for r in multiples:
        equity *= 1.0 + step * r
        if equity > peak:
            peak = equity
        drawdown = (peak - equity) / peak * 100.0
        if drawdown > worst:
            worst = drawdown
    return worst, equity


def _empty_result(sample):
    """Полный набор ключей с нулями: вызывающему не нужен разбор KeyError."""
    result = {key: 0.0 for key in RESULT_KEYS}
    result['iterations'] = 0
    result['sample'] = sample
    return result


def _share(count, total):
    return round(count / total, 6)


def bootstrap_trades(trades, risk_pct=DEFAULT_RISK_PCT,
                     iterations=DEFAULT_ITERATIONS, seed=DEFAULT_SEED):
    """Бутстрэп с возвращением по сделкам: интервал PF и распределение просадки.

    Возвращает словарь с ключами iterations, pf_p5, pf_p50, pf_p95, dd_p95,
    prob_pf_below_1, prob_dd_above_20, prob_ruin_50, sample.
    """
    multiples = _r_multiples(trades)
    sample = len(multiples)
    if sample < MIN_TRADES:
        # sample: 0 здесь означает «пригодных сделок меньше двух», а не сбой прогона.
        return _empty_result(0)
    if iterations <= 0:
        return _empty_result(sample)

    rng = random.Random(seed)
    factors = []
    drawdowns = []
    ruin = 0
    deep_drawdown = 0
    below_breakeven = 0

    for _ in range(iterations):
        picked = [rng.choice(multiples) for _ in range(sample)]
        factor = _profit_factor(picked)
        drawdown, final_equity = _simulate(picked, risk_pct)
        factors.append(factor)
        drawdowns.append(drawdown)
        if factor < PF_BREAKEVEN:
            below_breakeven += 1
        if drawdown > DD_ALERT_PCT:
            deep_drawdown += 1
        if final_equity <= RUIN_EQUITY:
            ruin += 1

    factors.sort()
    drawdowns.sort()
    return {
        'iterations': iterations,
        'pf_p5': round(_percentile(factors, 0.05), 6),
        'pf_p50': round(_percentile(factors, 0.50), 6),
        'pf_p95': round(_percentile(factors, 0.95), 6),
        'dd_p95': round(_percentile(drawdowns, 0.95), 6),
        'prob_pf_below_1': _share(below_breakeven, iterations),
        'prob_dd_above_20': _share(deep_drawdown, iterations),
        'prob_ruin_50': _share(ruin, iterations),
        'sample': sample,
    }


def _runs_count(series):
    """Число серий: подряд идущие одинаковые исходы считаются одной серией."""
    runs = 0
    previous = None
    for outcome in series:
        if outcome != previous:
            runs += 1
            previous = outcome
    return runs


def _insufficient_runs():
    """Полный набор ключей на малой выборке: вызывающий не ловит KeyError."""
    return {
        'runs': 0,
        'expected': 0.0,
        'z': 0.0,
        'p_value': 0.0,
        'verdict': 'insufficient',
    }


def runs_test(wins):
    """Проверка серий Вальда-Вольфовица по хронологии побед и поражений.

    Отвечает на вопрос, которого не задаёт профит-фактор: укладываются ли
    серии убытков в ожидание при данной доле побед. Слишком мало серий —
    убытки идут блоками, значит режим стратегии сменился; слишком много —
    исходы чередуются чаще случайного, что обычно означает переобучение.

    Возвращает словарь с ключами runs, expected, z, p_value, verdict;
    verdict — одно из normal, too_many, too_few, insufficient.
    """
    series = list(wins or [])
    wins_count = sum(1 for outcome in series if outcome)
    losses_count = len(series) - wins_count
    if wins_count < MIN_RUNS_SIDE or losses_count < MIN_RUNS_SIDE:
        return _insufficient_runs()

    total = wins_count + losses_count
    runs = _runs_count(series)
    product = 2.0 * wins_count * losses_count
    expected = product / total + 1.0
    variance = product * (product - total) / (total ** 2 * (total - 1))
    if variance <= 0.0:
        # Вырожденная выборка: знаменатель z не определён.
        return _insufficient_runs()

    z = (runs - expected) / math.sqrt(variance)
    # Двустороннее p: math.erfc(|z| / sqrt(2)) = 2 * (1 - Phi(|z|)).
    # Не округляем: у сильно скошенных серий p уходит далеко за 1e-6.
    p_value = math.erfc(abs(z) / math.sqrt(2.0))

    if z > RUNS_Z_CRITICAL:
        verdict = 'too_many'
    elif z < -RUNS_Z_CRITICAL:
        verdict = 'too_few'
    else:
        verdict = 'normal'

    return {
        'runs': runs,
        'expected': round(expected, 6),
        'z': round(z, 6),
        'p_value': p_value,
        'verdict': verdict,
    }


# Подписи вердиктов проверки серий для отчёта.
RUNS_VERDICT_LABELS = {
    'normal': 'норма',
    'too_many': 'слишком много',
    'too_few': 'слишком мало',
    'insufficient': 'мало данных',
}

REPORT_COLUMNS = (
    'Пара', 'Стратегия', 'ТФ', 'Сделок', 'Статус',
    'DSR сетка', 'DSR кампания', 'DSR комбинации',
    'PF p5', 'PF p50', 'PF p95', 'Просадка p95, %',
    'P(PF<1)', 'P(DD>20%)', 'P(разорение)', 'Серии', 'Примечание',
)


def _cell(value):
    """Текст ячейки без символа трубы: иначе развалится разметка таблицы."""
    return str(value).replace('|', '\\|').replace('\n', ' ')


def _format_row(row):
    """Одна строка Markdown-таблицы с фиксированным числом знаков."""
    verdict = row.get('runs_verdict', '')
    cells = (
        row.get('symbol', ''),
        row.get('strategy', ''),
        row.get('timeframe', ''),
        int(row.get('trades', 0) or 0),
        row.get('status', ''),
        f"{float(row.get('dsr_grid', 0.0) or 0.0):.4f}",
        f"{float(row.get('dsr_campaign', 0.0) or 0.0):.4f}",
        f"{float(row.get('dsr_combos', 0.0) or 0.0):.4f}",
        f"{float(row.get('pf_p5', 0.0) or 0.0):.4f}",
        f"{float(row.get('pf_p50', 0.0) or 0.0):.4f}",
        f"{float(row.get('pf_p95', 0.0) or 0.0):.4f}",
        f"{float(row.get('dd_p95', 0.0) or 0.0):.2f}",
        f"{float(row.get('prob_pf_below_1', 0.0) or 0.0):.4f}",
        f"{float(row.get('prob_dd_above_20', 0.0) or 0.0):.4f}",
        f"{float(row.get('prob_ruin_50', 0.0) or 0.0):.4f}",
        RUNS_VERDICT_LABELS.get(verdict, verdict),
        row.get('note', ''),
    )
    return '| ' + ' | '.join(_cell(cell) for cell in cells) + ' |'


def _how_to_read(iterations, trials_campaign, trials_combos, risk_pct):
    """Раздел «Как читать»: что означают три DSR и интервал бутстрэпа."""
    return [
        '## Как читать',
        '',
        '### DSR',
        '',
        'DSR (Deflated Sharpe Ratio) — вероятность того, что доходность стратегии',
        'не случайная удача, с поправкой на число перебранных вариантов. Три',
        'колонки отличаются только числом испытаний:',
        '',
        '- **DSR сетка** — штраф за перебор параметров одной сетки. Считается по',
        '  склеенной OOS-кривой, но с числом испытаний, равным размеру сетки.',
        '  Самый мягкий: он не учитывает, что стратегию выбирали из многих.',
        f'- **DSR кампания** — штраф за весь перебор одной кампании '
        f'({trials_campaign} испытаний).',
        '  Основной ориентир при оценке.',
        '- **DSR комбинации** — штраф за все перебранные пары, стратегии и',
        f'  таймфреймы ({trials_combos} испытаний). Самый строгий.',
        '',
        'Чем ближе значение к 1, тем меньше шанс, что результат объясняется',
        'подбором. Значение ниже 0.95 означает, что на таком числе испытаний',
        'стратегия статистически неотличима от случайной.',
        '',
        '### Интервал профит-фактора',
        '',
        f'Бутстрэп {iterations} раз пересобирает историю сделок случайной выборкой',
        'с возвращением и каждый раз считает профит-фактор заново.',
        '**PF p5–p95** — диапазон, в который попадает профит-фактор в 90 %',
        'пересборок. Если нижняя граница ниже 1, на другой похожей истории',
        'стратегия может оказаться убыточной.',
        '',
        'Профит-фактор здесь считается в R, то есть как `pnl / risk_usd`, а не',
        'как `return_pct`. Это разные величины: `return_pct` меряется от объёма',
        'позиции, который урезается плечом и лимитом доли капитала, а R — от',
        'денег, реально стоящих под стопом. С PF из таблицы кампании эти числа',
        'несопоставимы напрямую; сравнивать с критерием «PF > 1.2» можно только',
        'одно и то же число.',
        '',
        '### Просадка и вероятности',
        '',
        f'Кривая капитала строится при риске {risk_pct:g} % на сделку: капитал',
        'умножается на `1 + risk_pct / 100 * R` по каждой пересобранной сделке.',
        'От этой величины линейно зависит и просадка, и вероятность разорения —',
        'при другом риске числа будут другими. Это же значение используется и в',
        'самом прогоне walk-forward, поэтому при нестандартном риске меняются не',
        'только симуляция, но и набор сделок.',
        '',
        '- **Просадка p95** — просадка, которую пересборки не превышают в 95 %',
        '  случаев.',
        '- **P(PF<1)** — доля пересборок с профит-фактором ниже 1.',
        '- **P(DD>20%)** — доля пересборок с просадкой глубже 20 %.',
        '- **P(разорение)** — доля пересборок, где ИТОГОВЫЙ капитал после всех',
        '  сделок оказался вдвое ниже стартового. Провал ниже половины с',
        '  последующим восстановлением разорением не считается.',
        '- **Серии** — проверка Вальда-Вольфовица: укладываются ли серии прибылей',
        '  и убытков в случайное чередование. «слишком мало» — убытки идут',
        '  блоками, «слишком много» — исходы чередуются чаще случайного.',
        '',
    ]


def _caveats(risk_pct):
    """Раздел «Оговорки»: что бутстрэп и DSR принципиально не видят."""
    return [
        '## Оговорки',
        '',
        '- **Просадка p95 — нижняя граница реальной просадки.** Бутстрэп',
        '  пересобирает только закрытые сделки и не видит, насколько глубоко цена',
        '  уходила против открытой позиции. Внутридневные провалы и просадки',
        '  незакрытых сделок в оценку не попадают, поэтому фактическая просадка',
        '  будет не меньше.',
        f'- **Просадка и разорение посчитаны при риске {risk_pct:g} % на сделку.**',
        '  Это модельное допущение отчёта, а не текущая настройка системы: при',
        '  другом риске просадка масштабируется, а вероятность разорения меняется',
        '  нелинейно.',
        '- **PF в отчёте и PF в таблице кампании — разные величины.** Здесь PF',
        '  считается по R (`pnl / risk_usd`), в кампании — по `return_pct`.',
        '  Расхождение на рабочих связках достигает десятков процентов, поэтому',
        '  сравнивать их между собой нельзя.',
        '- DSR считается по OOS-кривой капитала: чем короче история, тем грубее',
        '  оценка.',
        '- Бутстрэп предполагает независимость сделок и не моделирует серии',
        '  убытков, поэтому реальный риск разорения может быть выше расчётного.',
        '- Отчёт не пишет в базу и не меняет допуск стратегий к LIVE.',
        '',
    ]


def build_report(rows, meta):
    """Markdown-отчёт аудита: заголовок, методика, таблица строк, оговорки."""
    meta = meta or {}
    rows = list(rows or [])
    report_date = meta.get('date') or date.today().isoformat()
    iterations = meta.get('iterations', DEFAULT_ITERATIONS)
    trials_campaign = meta.get('trials_campaign', DEFAULT_TRIALS_CAMPAIGN)
    trials_combos = meta.get('trials_combos', DEFAULT_TRIALS_COMBOS)
    risk_pct = meta.get('risk_pct', DEFAULT_RISK_PCT)

    lines = [
        '# Аудит математики стратегий',
        '',
        f"Дата: {report_date}",
        '',
        f"- Пересборок бутстрэпа: {iterations}",
        f"- Испытаний в кампании: {trials_campaign}",
        f"- Испытаний по всем комбинациям: {trials_combos}",
        f"- Риск на сделку в прогоне и симуляции: {risk_pct:g} %",
        '',
    ]
    lines.extend(_how_to_read(iterations, trials_campaign, trials_combos, risk_pct))

    lines.extend(['## Таблица', ''])
    if rows:
        lines.append('| ' + ' | '.join(REPORT_COLUMNS) + ' |')
        lines.append('|' + '---|' * len(REPORT_COLUMNS))
        lines.extend(_format_row(row) for row in rows)
    else:
        lines.append('Нет данных.')
    lines.append('')

    lines.extend(_caveats(risk_pct))
    return '\n'.join(lines)
