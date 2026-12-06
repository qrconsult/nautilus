"""Аудит математики рабочих связок без записи в базу.

Команда заново прогоняет walk-forward в памяти (`persist=False`), пересчитывает
DSR при трёх числах испытаний, бутстрэпит сделки и проверяет серии. Строка в
`BacktestResult` не создаётся и `ResearchGate` не вызывается: сам факт запуска
отчёта не должен сдвигать допуск стратегий к LIVE.
"""

import os
import sys
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.strategies.backtest import (
    BacktestEngine, _curve_returns,
)
from apps.strategies.dsr import (
    TRIALS_MULTIPLICITY, _deflated_sharpe, effective_dsr, quantize_dsr,
)
from apps.strategies.math_audit import (
    DEFAULT_ITERATIONS, DEFAULT_RISK_PCT, DEFAULT_TRIALS_CAMPAIGN,
    DEFAULT_TRIALS_COMBOS, bootstrap_trades, build_report, runs_test,
)
from apps.strategies.models import BacktestResult, SignalPlanLink

# Окна по умолчанию: используются, когда сохранённого результата нет
# или в нём нет дат фолдов.
DEFAULT_TRAIN_DAYS = 90
DEFAULT_TEST_DAYS = 30
DEFAULT_STEP_DAYS = 30

REPORT_PREFIX = 'MATH_AUDIT_'


def _parse_ts(value):
    """ISO-строка даты фолда в datetime; None, если поля нет или оно битое."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def fold_windows(fold_results):
    """Окна walk-forward из дат сохранённых фолдов.

    Модель не хранит train_days/test_days/step_days полями, поэтому они
    восстанавливаются из дат: движок сдвигает курсор ровно на step_days,
    значит шаг — разница train_start двух соседних фолдов. Если фолд один,
    шаг равен длине теста. Возвращает (train_days, test_days, step_days,
    from_result).
    """
    folds = list(fold_results or [])
    parsed = []
    for fold in folds:
        if not isinstance(fold, dict):
            continue
        train_start = _parse_ts(fold.get('train_start'))
        train_end = _parse_ts(fold.get('train_end'))
        test_start = _parse_ts(fold.get('test_start')) or train_end
        test_end = _parse_ts(fold.get('test_end'))
        if not (train_start and train_end and test_start and test_end):
            continue
        parsed.append((train_start, train_end, test_start, test_end))

    if not parsed:
        return DEFAULT_TRAIN_DAYS, DEFAULT_TEST_DAYS, DEFAULT_STEP_DAYS, False

    train_start, train_end, test_start, test_end = parsed[0]
    train_days = (train_end - train_start).days
    test_days = (test_end - test_start).days
    if len(parsed) >= 2:
        step_days = (parsed[1][0] - parsed[0][0]).days
    else:
        step_days = test_days

    # Битая разметка фолдов не должна давать нулевое или отрицательное окно.
    if min(train_days, test_days, step_days) <= 0:
        return DEFAULT_TRAIN_DAYS, DEFAULT_TEST_DAYS, DEFAULT_STEP_DAYS, False
    return train_days, test_days, step_days, True


def build_note(status, metrics, windows_from_result, extra_notes=None):
    """Пометка строки из статуса и метрик, а не из failure_reason.

    В режиме persist=False поле failure_reason всегда пустое (кроме ранних
    выходов INSUFFICIENT), поэтому опора на него дала бы пустые пометки
    у всех проблемных строк.
    """
    metrics = metrics or {}
    parts = []
    if status == 'PASSED':
        pass
    elif status == 'FAILED':
        net = float(metrics.get('net_return_pct', 0) or 0)
        trades = int(metrics.get('trades', 0) or 0)
        parts.append(f"OOS net ≤ 0: {net:.2f} %, сделок {trades}")
    elif status == 'INSUFFICIENT':
        trades = int(metrics.get('trades', 0) or 0)
        parts.append(f"недостаточно данных, сделок {trades}")
    else:
        parts.append(str(status))

    if not windows_from_result:
        parts.append('окна 90/30/30 по умолчанию')
    for extra in extra_notes or ():
        if extra:
            parts.append(extra)
    return '; '.join(parts)


class Command(BaseCommand):
    help = (
        "Аудит математики рабочих связок: DSR при трёх числах испытаний, "
        "бутстрэп сделок и проверка серий. В базу не пишет."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Ограничить число связок (по priority, id); по умолчанию все включённые',
        )
        parser.add_argument(
            '--iterations', type=int, default=DEFAULT_ITERATIONS,
            help=f'Пересборок бутстрэпа (default: {DEFAULT_ITERATIONS})',
        )
        parser.add_argument(
            '--trials-campaign', type=int, default=DEFAULT_TRIALS_CAMPAIGN,
            help=f'Испытаний одной кампании для DSR (default: {DEFAULT_TRIALS_CAMPAIGN})',
        )
        parser.add_argument(
            '--trials-combos', type=int, default=DEFAULT_TRIALS_COMBOS,
            help=f'Испытаний по всем комбинациям для DSR (default: {DEFAULT_TRIALS_COMBOS})',
        )
        parser.add_argument(
            '--risk-pct', type=float, default=DEFAULT_RISK_PCT,
            help=f'Риск на сделку для симуляции капитала (default: {DEFAULT_RISK_PCT:g})',
        )
        parser.add_argument(
            '--out', default=None,
            help='Путь отчёта; по умолчанию docs/MATH_AUDIT_<дата>.md в BASE_DIR',
        )

    def _resolve_out(self, out_path, report_date):
        if not out_path:
            out_path = os.path.join(
                'docs', f'{REPORT_PREFIX}{report_date}.md',
            )
        if not os.path.isabs(out_path):
            out_path = os.path.join(str(settings.BASE_DIR), out_path)
        return out_path

    def _audit_link(self, link, iterations, trials_campaign, trials_combos,
                    risk_pct=DEFAULT_RISK_PCT):
        """Строка отчёта по одной связке: прогон в памяти и все метрики."""
        stored = BacktestResult.objects.filter(
            pair=link.pair, strategy=link.strategy, timeframe=link.timeframe,
        ).order_by('-created_at').first()
        fold_results = (stored.fold_results if stored else []) or []
        train_days, test_days, step_days, from_result = fold_windows(fold_results)

        payload = BacktestEngine.run_walk_forward(
            link.pair,
            strategy=link.strategy,
            timeframe=link.timeframe,
            train_days=train_days,
            test_days=test_days,
            step_days=step_days,
            persist=False,
            # Без кривых DSR считать не из чего: combined_curve останется пустой.
            store_curves=True,
            # Риск передаётся явно: от него линейно зависят просадка и разорение,
            # и в отчёте должно стоять то же число, по которому считали.
            risk_pct=risk_pct,
        )

        metrics = payload.get('metrics') or {}
        trades = payload.get('combined_trades') or []
        returns = _curve_returns(payload.get('combined_curve') or [])

        if 'deflated_sharpe' in metrics:
            dsr_grid = float(metrics.get('deflated_sharpe') or 0.0)
        else:
            # Пустая метрика у INSUFFICIENT: штраф считаем по сетке прогона.
            n_grid = max(1, int(metrics.get('trials', 1) or 1))
            dsr_grid = _deflated_sharpe(returns, n_grid)

        dsr_campaign_raw = _deflated_sharpe(returns, trials_campaign)
        dsr_campaign_q = quantize_dsr(dsr_campaign_raw)
        dsr_combos_q = quantize_dsr(_deflated_sharpe(returns, trials_combos))
        stored_dsr = effective_dsr(stored)

        extra_notes = []
        if stored is not None and stored_dsr is None:
            extra_notes.append(f"в БД нет DSR(N={TRIALS_MULTIPLICITY}), требуется пересчёт")
        elif (
            stored is not None
            and stored_dsr is not None
            and trials_campaign == TRIALS_MULTIPLICITY
            and risk_pct == DEFAULT_RISK_PCT
            and stored.data_fingerprint
            and stored.data_fingerprint == payload.get('data_fingerprint')
            and dsr_campaign_q is not None
            and dsr_campaign_q != stored_dsr
        ):
            extra_notes.append(
                f"расхождение DSR с БД: БД={stored_dsr:.4f} vs расчёт={dsr_campaign_q:.4f}"
            )

        boot = bootstrap_trades(trades, risk_pct=risk_pct, iterations=iterations)
        wins = [(trade.get('pnl') or 0.0) > 0 for trade in trades]
        runs = runs_test(wins)

        status = payload.get('status') or 'INSUFFICIENT'
        return {
            'symbol': link.pair.symbol,
            'strategy': link.strategy,
            'timeframe': link.timeframe,
            'trades': int(metrics.get('trades', len(trades)) or 0),
            'status': status,
            'dsr_grid': dsr_grid,
            'dsr_campaign': float(dsr_campaign_q) if dsr_campaign_q is not None else dsr_campaign_raw,
            'dsr_combos': float(dsr_combos_q) if dsr_combos_q is not None else 0.0,
            'stored_dsr_multiplicity': float(stored_dsr) if stored_dsr is not None else None,
            'pf_p5': boot['pf_p5'],
            'pf_p50': boot['pf_p50'],
            'pf_p95': boot['pf_p95'],
            'dd_p95': boot['dd_p95'],
            'prob_pf_below_1': boot['prob_pf_below_1'],
            'prob_dd_above_20': boot['prob_dd_above_20'],
            'prob_ruin_50': boot['prob_ruin_50'],
            'runs_verdict': runs['verdict'],
            'note': build_note(status, metrics, from_result, extra_notes=extra_notes),
        }

    def handle(self, *args, **options):
        # Отчёт содержит «≤», «—» и кириллицу. На консоли Windows с cp1251/cp866
        # перенаправленный stdout падает с UnicodeEncodeError уже после записи
        # файла, поэтому непечатаемые символы заменяются, а не роняют команду.
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(errors='replace')

        links = (
            SignalPlanLink.objects
            .filter(is_enabled=True)
            .select_related('pair')
            .order_by('priority', 'id')
        )
        limit = options.get('limit')
        if limit is not None:
            if limit < 0:
                raise CommandError('--limit не может быть отрицательным.')
            links = links[:limit]

        iterations = options.get('iterations', DEFAULT_ITERATIONS)
        trials_campaign = options.get('trials_campaign', DEFAULT_TRIALS_CAMPAIGN)
        trials_combos = options.get('trials_combos', DEFAULT_TRIALS_COMBOS)
        risk_pct = options.get('risk_pct', DEFAULT_RISK_PCT)
        # Нулевые и отрицательные значения молча дают вырожденные метрики:
        # при iterations=0 бутстрэп возвращает пустой результат и строка
        # отчёта выглядит как настоящее измерение.
        if iterations <= 0:
            raise CommandError('--iterations должен быть положительным.')
        if trials_campaign <= 0:
            raise CommandError('--trials-campaign должен быть положительным.')
        if trials_combos <= 0:
            raise CommandError('--trials-combos должен быть положительным.')
        if risk_pct <= 0:
            raise CommandError('--risk-pct должен быть положительным.')
        report_date = datetime.now().date().isoformat()

        rows = [
            self._audit_link(
                link, iterations, trials_campaign, trials_combos, risk_pct,
            )
            for link in links
        ]

        report = build_report(rows, {
            'date': report_date,
            'iterations': iterations,
            'trials_campaign': trials_campaign,
            'trials_combos': trials_combos,
            'risk_pct': risk_pct,
        })

        out_path = self._resolve_out(options.get('out'), report_date)
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(report)

        self.stdout.write(report)
        self.stdout.write(f"Отчёт записан: {out_path}")
