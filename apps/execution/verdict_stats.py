"""Статистика исходов: живая с фильтром вердикта и теневая сводка.

Живая статистика связки считает сделки, которые реально были. Вердикт ИИ
торговлю не блокирует, поэтому отклонённые карточки остаются в архиве — их
нужно уметь вычесть, чтобы оператор видел, что было бы без фильтра.

Теневое сравнение — другой вопрос: там сравниваются две группы, которые ИИ
решил. Карточки без вердикта и с UNAVAILABLE в него не входят, иначе
«одобренные» разбавились бы тем, что модель не видела, и разница показала бы
не качество фильтра, а разницу между «отклонёнными» и «всеми остальными».
"""

from django.db.models import Count

from apps.decision.models import SignalVerdict
from apps.execution.models import TradeProposal
from apps.execution.outcome_evaluator import FINAL_OUTCOME_STATUSES

# Минимум завершённых отклонённых сделок, ниже которого вывод о фильтре не даётся.
SHADOW_MIN_TRADES = 30
# Минимум решённых вердиктов, ниже которого доля отказов не считается тревогой.
SHADOW_ALARM_MIN_DECIDED = 10

# Допустимые значения verdict_filter. Неизвестное значение — ошибка вызова,
# а не молча выключенная фильтрация.
VALID_VERDICT_FILTERS = ('exclude_reject', 'only_reject', 'only_approve')

EMPTY_BUCKET = {
    'count': 0, 'wins': 0, 'losses': 0, 'breakeven': 0,
    'total_pnl': 0.0, 'total_r': 0.0,
    'gross_win': 0.0, 'gross_loss': 0.0,
}


def count_outcomes(account, *, verdict_filter: str = 'exclude_reject') -> dict:
    """Считает оценённые сделки по связкам счёта.

    Ключ — (символ пары, стратегия, таймфрейм), значения — число сделок и
    разбивка по исходам. Дубли карточек, отказы риска и ошибки исполнения
    не считаются: это не сделки, а мусор в архиве. Прогресс набора нужно
    считать по сделкам, иначе оператор увидит «100 сделок» там, где их 40.
    """
    if verdict_filter not in VALID_VERDICT_FILTERS:
        raise ValueError(f"Неизвестный фильтр вердикта: {verdict_filter!r}")
    counts: dict = {}
    rows = (
        TradeProposal.objects.filter(
            account=account,
            outcome_is_final=True,
            outcome_status__in=FINAL_OUTCOME_STATUSES,
            outcome_pnl_usd__isnull=False,
        )
        .exclude(outcome_failure_reason__in=('DUPLICATE', 'INVALID_RISK', 'EXEC_ERROR'))
        .values_list(
            'pair__symbol', 'signal', 'outcome_pnl_usd', 'outcome_r',
            'ai_verdict__decision',
        )
    )
    for symbol, sig, pnl, r_value, decision in rows:
        if verdict_filter == 'exclude_reject' and decision == 'REJECT':
            continue
        if verdict_filter == 'only_reject' and decision != 'REJECT':
            continue
        if verdict_filter == 'only_approve' and decision != 'APPROVE':
            continue
        payload = sig if isinstance(sig, dict) else {}
        strategy = str(payload.get('strategy') or 'unknown')
        timeframe = str(payload.get('timeframe') or '')
        bucket = counts.setdefault((symbol, strategy, timeframe), dict(EMPTY_BUCKET))
        bucket['count'] += 1
        value = float(pnl or 0)
        bucket['total_pnl'] += value
        bucket['total_r'] += float(r_value or 0)
        if (r_value or 0) > 0:
            bucket['wins'] += 1
        elif (r_value or 0) < 0:
            bucket['losses'] += 1
        else:
            bucket['breakeven'] += 1
        if value > 0:
            bucket['gross_win'] += value
        elif value < 0:
            bucket['gross_loss'] += abs(value)
    return counts


def profit_factor(bucket: dict):
    """Профит-фактор по бакету. None, если убытков ещё не было.

    Пока убытков нет, делить не на что: «бесконечность» на экране читалась
    бы как отличный результат по одной-двум сделкам.
    """
    gross_loss = float(bucket.get('gross_loss') or 0)
    if gross_loss <= 0:
        return None
    return round(float(bucket.get('gross_win') or 0) / gross_loss, 2)


def verdict_counts(account) -> dict:
    """Сколько карточек ИИ одобрил, отклонил и не смог оценить."""
    counts = {'APPROVE': 0, 'REJECT': 0, 'UNAVAILABLE': 0}
    rows = (
        SignalVerdict.objects.filter(account=account)
        .values('decision')
        .annotate(n=Count('id'))
    )
    for row in rows:
        decision = row.get('decision')
        if decision in counts:
            counts[decision] = int(row.get('n') or 0)
    return counts


def _merge_buckets(buckets) -> dict:
    """Почленное сложение бакетов: сумма денег, а не среднее коэффициентов."""
    merged = dict(EMPTY_BUCKET)
    for bucket in buckets:
        for field in merged:
            merged[field] += bucket.get(field) or 0
    return merged


def _rejected_totals(account) -> dict:
    """Отклонённые карточки по связкам, включая незавершённые, кроме мусорных.

    Это не то же число, что count_outcomes: там только сделки с завершённым
    исходом. На экране нужны оба — «отклонено: 50, завершено: 12» читается
    однозначно, а одно «12» рядом с «живых сделок: 3» вводит в заблуждение.

    Ключ берётся из карточки — так же, как в count_outcomes, — а не из
    денормализованных pair_symbol/strategy/timeframe вердикта. Иначе у карточки
    с битым signal ключи расходятся: в сигнале нет таймфрейма, а в вердикте он
    настоящий, и rejected_total читается нулём. Согласовывать отдельные поля
    бессмысленно: ключ составляется из трёх, и достаточно расхождения в одном.

    values('proposal__signal') группирует по всему JSON целиком, поэтому две
    карточки одной связки с разными прочими ключами сигнала приходят разными
    строками. Слияние идёт через накопление, а не присваивание.

    Дубли, отказы риска и ошибки исполнения исключены — те же три причины,
    что и в count_outcomes. Оператор видит на экране «отклонено N · завершено
    M», и разница обязана означать ровно «ещё не завершились». Эти карточки
    не станут сделками никогда: они не попадут ни в профит-фактор, ни в
    завершённые. Если их считать, разница читается как «ещё в работе» и
    подмешивает к ней то, что не закроется вовсе. outcome_failure_reason —
    не NULL, а пустая строка по умолчанию, поэтому exclude(...__in=...) не
    выбрасывает карточки без причины.
    """
    totals: dict = {}
    rows = (
        SignalVerdict.objects.filter(account=account, decision='REJECT')
        .exclude(proposal__outcome_failure_reason__in=('DUPLICATE', 'INVALID_RISK', 'EXEC_ERROR'))
        .values('proposal__pair__symbol', 'proposal__signal')
        .annotate(n=Count('id'))
    )
    for row in rows:
        payload = row.get('proposal__signal')
        payload = payload if isinstance(payload, dict) else {}
        key = (
            row.get('proposal__pair__symbol') or '',
            str(payload.get('strategy') or 'unknown'),
            str(payload.get('timeframe') or ''),
        )
        totals[key] = totals.get(key, 0) + int(row.get('n') or 0)
    return totals


def shadow_summary(account) -> dict:
    """Теневая сводка: что было бы, если слушать только ИИ."""
    rejected = count_outcomes(account, verdict_filter='only_reject')
    approved = count_outcomes(account, verdict_filter='only_approve')
    rejected_totals = _rejected_totals(account)
    verdicts = verdict_counts(account)

    per_link: dict = {}
    # Ключи — объединение трёх источников. rejected/approved содержат только
    # завершённые сделки, поэтому связка, где ИИ отклонил карточки, но ни одна
    # ещё не закрылась, есть только в rejected_totals. Без третьего слагаемого
    # она исчезла бы из сводки вместе с «отклонено 50 · завершено 0».
    keys = (
        list(rejected)
        + [k for k in approved if k not in rejected]
        + [k for k in rejected_totals if k not in rejected and k not in approved]
    )
    for key in keys:
        bucket = rejected.get(key) or {}
        per_link[key] = {
            'rejected': int(bucket.get('count') or 0),
            'rejected_total': int(rejected_totals.get(key) or 0),
            'pf': profit_factor(bucket) if bucket else None,
        }

    rejected_finished = sum(int(b.get('count') or 0) for b in rejected.values())
    approved_finished = sum(int(b.get('count') or 0) for b in approved.values())
    rejected_pf = profit_factor(_merge_buckets(rejected.values()))
    approved_pf = profit_factor(_merge_buckets(approved.values()))

    decided = int(verdicts.get('APPROVE') or 0) + int(verdicts.get('REJECT') or 0)
    reject_share = round(int(verdicts.get('REJECT') or 0) / decided, 2) if decided else 0.0
    alarm = decided >= SHADOW_ALARM_MIN_DECIDED and reject_share > 0.5

    ready = rejected_finished >= SHADOW_MIN_TRADES
    if not ready:
        verdict_text = (
            f"Тень: {rejected_finished} из {SHADOW_MIN_TRADES} отклонённых сделок завершено. "
            f"Данных для вывода о фильтре пока нет."
        )
        verdict_tone = 'muted'
    elif rejected_pf is None:
        # У отклонённых нет ни одной убыточной сделки: фильтр отбрасывает
        # только прибыль. Это худший случай, а не неопределённость.
        verdict_text = "Фильтр отклоняет только прибыльные сделки: убыточных среди отклонённых нет."
        verdict_tone = 'bad'
    elif rejected_pf > 1.2:
        verdict_text = (
            f"Фильтр отклоняет прибыльные сделки: профит-фактор отклонённых {rejected_pf}. "
            f"Он режет заработок."
        )
        verdict_tone = 'bad'
    elif approved_pf is None:
        verdict_text = "Сравнение невозможно: среди одобренных ещё нет убыточных сделок."
        verdict_tone = 'muted'
    elif rejected_pf < 1.0 and approved_pf >= 1.2:
        verdict_text = (
            f"Фильтр помогает: отклонённые PF {rejected_pf} против одобренных {approved_pf}."
        )
        verdict_tone = 'good'
    else:
        verdict_text = (
            f"Разница между группами не выражена: отклонённые PF {rejected_pf}, "
            f"одобренные PF {approved_pf}."
        )
        verdict_tone = 'warn'

    total = {
        'rejected_finished': rejected_finished,
        'approved_finished': approved_finished,
        'rejected_pf': rejected_pf,
        'approved_pf': approved_pf,
        'ready': ready,
        'verdict_text': verdict_text,
        'verdict_tone': verdict_tone,
        'reject_share': reject_share,
        'alarm': alarm,
    }
    return {'per_link': per_link, 'total': total}


def empty_shadow_summary() -> dict:
    """Пустая сводка: ровно та форма, что shadow_summary даёт на пустом наборе.

    Нужна, когда расчёт падает: шаблон читает ключи `total` без проверок, и
    страница /signals/ обязана отрисоваться, а не отдать 500. Совпадение формы
    с пустым расчётом закреплено тестом — расхождение не пройдёт молча.
    """
    return {
        'per_link': {},
        'total': {
            'rejected_finished': 0,
            'approved_finished': 0,
            'rejected_pf': None,
            'approved_pf': None,
            'ready': False,
            'verdict_text': (
                f"Тень: 0 из {SHADOW_MIN_TRADES} отклонённых сделок завершено. "
                f"Данных для вывода о фильтре пока нет."
            ),
            'verdict_tone': 'muted',
            'reject_share': 0.0,
            'alarm': False,
        },
    }
