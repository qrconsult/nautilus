"""Research evidence for the signals desk. Never grants trading permission."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import cache
from math import isfinite

from django.db.models import F, OuterRef, Q, Subquery

from apps.accounts.models import SystemGlobalSettings
from apps.execution.models import SignalIdea, SignalReview, TradeProposal
from apps.execution.outcome_evaluator import SignalOutcomeEvaluator
from apps.market_data.models import Candle, DerivativesMetric
from apps.strategies.backtest import BacktestEngine, TIMEFRAME_MINUTES
from apps.strategies.gate import GateDecision, ResearchGate
from apps.strategies.models import RadarSnapshot, SignalPlanLink, SignalValidation
from apps.strategies.snapshots import RadarSnapshotService
from apps.execution.signal_validation import holding_bars


@cache
def _required_keys(strategy):
    # Use the grid only for the required keys, never to fill missing values.
    keys = frozenset(BacktestEngine._default_grid(strategy, has_oi=True)[0])
    return keys | {'step_r'} if strategy == 'trend_breakout' else keys


def _configuration(strategy, params):
    if not isinstance(params, dict):
        return None
    limit = params.get('max_hold_bars')
    if type(limit) is not int or limit <= 0:
        return None
    if strategy == 'studio_rules':
        recipe = params.get('config_hash')
        if isinstance(recipe, str) and recipe.strip():
            return recipe, limit
        return None

    if not _required_keys(strategy) <= params.keys():
        return None
    for key, value in params.items():
        if key == 'trend_filter':
            if type(value) is not bool:
                return None
        elif type(value) is not int and (type(value) is not float or not isfinite(value)):
            return None
    return params


def classify_signal(pair, signal: dict, result, settings) -> GateDecision:
    """Confirm only a fixed configuration supported by the latest matching run."""
    strategy = 'studio_rules' if signal.get('source') == 'studio' else signal.get('strategy')
    timeframe = signal.get('timeframe')
    if not isinstance(result, SignalValidation) or not result.pk or not pair.pk or settings is None:
        return GateDecision(False, 'Нет результата проверки или настроек исследования.')

    latest = SignalValidation.objects.filter(
        pair=pair, strategy=strategy, timeframe=timeframe,
    ).order_by('-created_at', '-pk').first()
    if latest is None or latest.pk != result.pk:
        return GateDecision(False, 'Нужен последний бэктест этой пары, стратегии и таймфрейма.')
    return _classify_latest(pair, signal, latest, settings)


def _classify_latest(pair, signal, latest, settings, now=None, **gate_options):
    strategy = 'studio_rules' if signal.get('source') == 'studio' else signal.get('strategy')
    timeframe = signal.get('timeframe')
    if (not timeframe or strategy not in (*ResearchGate.ALL_STRATEGIES, 'studio_rules')
            or signal.get('pair') != pair.symbol or signal.get('action') not in ('LONG', 'SHORT')):
        return GateDecision(False, 'Не подтверждены пара, направление, стратегия или таймфрейм.')
    if not latest:
        return GateDecision(False, 'Нет проверки этой пары, стратегии и таймфрейма.')
    if latest.status != 'PASSED':
        return GateDecision(False, latest.failure_reason or 'Последняя проверка вне выборки не пройдена.', latest)

    params = _configuration(strategy, signal.get('params'))
    if (params is None or params != _configuration(strategy, latest.params)
            or latest.params['max_hold_bars'] != holding_bars(timeframe)
            or signal.get('entry_type', 'MARKET') != 'MARKET'):
        return GateDecision(False, 'Не подтверждены параметры входа, выхода или лимит удержания.', latest)
    step_key = 'trailing_step_r' if strategy == 'studio_rules' else 'step_r'
    if (signal.get('step_r') != latest.params.get(step_key) and 'step_r' in signal
            or signal.get('max_hold_bars', latest.params['max_hold_bars']) != latest.params['max_hold_bars']):
        return GateDecision(False, 'Условия выхода сигнала расходятся с бэктестом.', latest)
    folds = latest.fold_results
    if (not isinstance(folds, list) or not folds or len(folds) != latest.folds
            or any(not isinstance(fold, dict) or _configuration(strategy, fold.get('params')) != params
                   for fold in folds)):
        return GateDecision(False, 'Нужна отдельная проверка фиксированных параметров на всех окнах.', latest)
    return ResearchGate.evaluate_evidence(latest, settings, now, **gate_options)


def latest_by_plan(model, pair_ids):
    latest = model.objects.filter(
        pair_id=OuterRef('pair_id'), strategy=OuterRef('strategy'), timeframe=OuterRef('timeframe'),
    ).order_by('-created_at', '-pk').values('pk')[:1]
    rows = model.objects.filter(pair_id__in=pair_ids, pk=Subquery(latest))
    return {(r.pair_id, r.strategy, r.timeframe): r for r in rows}


def _timestamp(value):
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _radar_signals(snap, now):
    freshness = timedelta(minutes=RadarSnapshotService.STALE_AFTER_MINUTES)
    if not now - freshness < snap.computed_at <= now:
        return
    payload = snap.scan_payload or {}
    top = {k: v for k, v in payload.items() if k not in ('links', 'evals_by_tf', 'tf_matrix', 'pifagor')}
    top.setdefault('action', snap.action)
    top.setdefault('timeframe', snap.timeframe)
    if snap.signal_at:
        top.setdefault('signal_at', snap.signal_at.isoformat())
    links = payload.get('links') or []
    scans = links if links else [top, *(payload.get('evals_by_tf') or {}).values()]
    for scan in scans:
        if not isinstance(scan, dict) or scan.get('action') not in ('LONG', 'SHORT'):
            continue
        stamp = _timestamp(scan.get('signal_at'))
        minutes = TIMEFRAME_MINUTES.get(scan.get('timeframe'))
        # signal_at is the opening time of the last closed candle.
        expiry = stamp + timedelta(minutes=2 * minutes) if stamp and minutes else snap.computed_at + freshness
        if scan.get('expires_at'):
            expiry = min(expiry, _timestamp(scan['expires_at']) or now)
        if expiry > now:
            yield dict(scan, radar_mode=snap.strategy_mode), expiry


def _complete(idea, strategy, now):
    sig = idea.signal
    if (not idea.signal_at or idea.signal_at > now or not idea.strategy
            or strategy not in (*ResearchGate.ALL_STRATEGIES, 'studio_rules')
            or sig.get('pair') != idea.pair.symbol or sig.get('action') != idea.side
            or not _configuration(strategy, sig.get('params'))
            or sig['params']['max_hold_bars'] != holding_bars(idea.timeframe)):
        return False
    try:
        entry, stop = float(sig['entry_price']), float(sig['stop_loss'])
        target = float(sig['take_profit']) if sig.get('take_profit') is not None else None
    except (KeyError, ValueError, TypeError, OverflowError):
        return False
    if target is None and strategy != 'studio_rules':
        return False
    if not all(isfinite(x) and x > 0 for x in (entry, stop, target) if x is not None):
        return False
    if idea.side == 'LONG':
        return stop < entry and (target is None or entry < target)
    return stop > entry and (target is None or entry > target)


def _idea_stats(outcomes):
    values = [r for r in outcomes if isinstance(r, (int, float))]
    n = len(values)
    return dict(total=len(outcomes), n=n, win_rate=sum(r > 0 for r in values) / n if n else None,
                mean_r=sum(values) / n if n else None, pending=outcomes.count('pending'),
                unfilled=outcomes.count('unfilled'), missing=outcomes.count('missing'),
                excluded=outcomes.count('excluded'))


def _idea_window(idea):
    sig = idea.signal
    studio = sig.get('source') == 'studio'
    strategy = 'studio_rules' if studio else idea.strategy
    if (not idea.comparable or sig.get('entry_type', 'MARKET') != 'MARKET'
            or sig.get('timeframe') != idea.timeframe or idea.side not in ('LONG', 'SHORT')
            or not _complete(idea, strategy, idea.created_at)):
        return None
    params = sig['params']
    step = sig.get('step_r') if studio else params.get('step_r')
    if (sig.get('step_r', step) != step
            or sig.get('max_hold_bars', params['max_hold_bars']) != params['max_hold_bars']):
        return None
    if strategy in ('trend_breakout', 'triple_supertrend', 'volatility_squeeze', 'studio_rules'):
        if type(step) not in (int, float) or not isfinite(step) or step <= 0:
            return None
    elif step:
        return None
    # Studio stores only a recipe hash. Without original validation we cannot
    # rule out unsupported DCA, Safety Trade or external veto conditions.
    if strategy == 'studio_rules' and (not studio or idea.original_group != 'passed'):
        return None
    period = timedelta(minutes=TIMEFRAME_MINUTES[idea.timeframe])
    if idea.signal_at + period > idea.created_at or idea.signal_at.timestamp() % period.total_seconds():
        return None
    # Both groups need an open strictly inside the original validity window.
    tf, minutes = {'15m': ('5m', 5), '1h': ('15m', 15)}.get(idea.timeframe, ('1h', 60))
    delta = timedelta(minutes=minutes)
    seen = idea.created_at.astimezone(timezone.utc)
    start = seen.replace(minute=seen.minute // minutes * minutes, second=0, microsecond=0) + delta
    return tf, delta, start, start + params['max_hold_bars'] * period


def _window_candles(ranges):
    """Merge overlapping periods, bounding both the history read and SQL parameters."""
    candles = defaultdict(dict)
    filters = []
    for (pair, tf), periods in ranges.items():
        merged = []
        for start, end in sorted(periods):
            if merged and start <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(end, merged[-1][1])
            else:
                merged.append((start, end))
        for left, right in merged:
            filters.append(Q(pair_id=pair, timeframe=tf, timestamp__gte=left, timestamp__lt=right))
    for offset in range(0, len(filters), 100):
        query = Q()
        for period in filters[offset:offset + 100]:
            query |= period
        rows = Candle.objects.filter(query).values_list(
            'pair_id', 'timeframe', 'timestamp', 'open', 'high', 'low', 'close',
        )
        for pair, tf, stamp, *prices in rows.iterator():
            candles[pair, tf][stamp] = tuple(map(float, prices))
    return candles


def summarize_ideas(ideas, *, now=None):
    """Use first snapshots with pair selected; never consult today's eligibility or positions."""
    now = now or datetime.now(timezone.utc)
    unique = {idea.pk: idea for idea in ideas if idea.created_at <= now}
    verdicts = {}
    reviews = SignalReview.objects.filter(
        idea_id__in=unique, user_id=F('idea__account__user_id'), answered_at__lte=now,
        requested_at__gte=F('idea__created_at'), requested_at__lte=F('answered_at'),
        verdict__in=('CONFIRM', 'WAIT', 'REJECT'),
    )
    for review in reviews.order_by('answered_at', 'pk').only('idea_id', 'answered_at', 'verdict'):
        verdicts.setdefault(review.idea_id, review)

    labels = {'passed': 'Прошли проверку', 'observed': 'Наблюдение', 'CONFIRM': 'AI: подтверждает',
              'WAIT': 'AI: ждать', 'REJECT': 'AI: отклоняет', 'unreviewed': 'Без вердикта до входа'}
    outcomes = {key: [] for key in labels}
    windows = {}
    ranges = defaultdict(list)
    supported = dict(Candle.TIMEFRAME_CHOICES)
    for pk, idea in unique.items():
        window = windows[pk] = _idea_window(idea)
        if window:
            tf, delta, start, end = window
            if tf in supported and start < idea.expires_at and start + delta <= now:
                closed_until = start + ((now - start) // delta) * delta
                ranges[idea.pair_id, tf].append((start, min(end, closed_until)))

    candles = _window_candles(ranges)
    for pk, idea in unique.items():
        window = windows[pk]
        if not window:
            outcomes[idea.original_group].append('excluded')
            continue
        tf, delta, start, _ = window
        result = 'unfilled'
        if start < idea.expires_at:
            result = 'missing' if tf not in supported else SignalOutcomeEvaluator.simulate_idea(
                idea.signal, start, delta, candles[idea.pair_id, tf], now,
            )
        outcomes[idea.original_group].append(result)
        review = verdicts.get(pk)
        key = review.verdict if review and review.answered_at < min(start, idea.expires_at) else 'unreviewed'
        outcomes[key].append(result)
    return {key: dict(label=labels[key], **_idea_stats(values)) for key, values in outcomes.items()}


def _snapshots(account, ideas):
    dates = {idea.signal_at for idea in ideas if idea.signal_at}
    undated = {idea.source_id for idea in ideas if not idea.signal_at}
    qs = SignalIdea.objects.filter(
        Q(signal_at__in=dates) | Q(signal_at__isnull=True, source_id__in=undated), account=account,
    ).select_related('pair')
    saved = {idea.identity: idea for idea in qs}
    missing = [idea for idea in ideas if idea.identity not in saved]
    if missing:
        SignalIdea.objects.bulk_create(missing, ignore_conflicts=True)
        saved = {idea.identity: idea for idea in qs.all()}
    return saved


def _same_levels(original, current):
    for field in ('entry_price', 'stop_loss', 'take_profit'):
        left, right = original.get(field), current.get(field)
        if left != right and (left is None or right is None or round(float(left), 8) != round(float(right), 8)):
            return False
    return True


def _same_plan(original, current):
    return (original.get('params') == current.get('params')
            and original.get('max_hold_bars') == current.get('max_hold_bars')
            and original.get('entry_type', 'MARKET') == current.get('entry_type', 'MARKET')
            and original.get('step_r') == current.get('step_r'))


def _same_terms(original, current):
    return _same_plan(original, current) and _same_levels(original, current)


def _current_candidates(account, proposals, radar_rows, now):
    candidates = {}

    def add(source, obj, signal, expires):
        if obj.account_id != account.pk or obj.pair.exchange_id != account.pk or expires <= now:
            return
        signal.setdefault('pair', obj.pair.symbol)
        side = obj.side if source == 'proposal' else signal['action']
        signal.setdefault('action', side)
        idea = SignalIdea(account=account, pair=obj.pair, source=source, source_id=obj.pk,
                          side=side, strategy=str(signal.get('strategy') or ''),
                          timeframe=str(signal.get('timeframe') or ''), signal=signal,
                          signal_at=_timestamp(signal.get('signal_at')), expires_at=expires)
        candidates.setdefault(idea.identity, (idea, obj if source == 'proposal' else None))

    for prop in proposals:
        if prop.status != 'PENDING':
            continue
        meta = prop.signal if isinstance(prop.signal, dict) else {}
        signal = dict(meta, entry_price=str(prop.entry_price), stop_loss=str(prop.stop_loss_price),
                      take_profit=str(prop.take_profit_price) if prop.take_profit_price is not None else None,
                      entry_type=prop.outcome_entry_type or meta.get('entry_type', 'MARKET'), reason=prop.reason)
        add('proposal', prop, signal, prop.expires_at)
    for snap in radar_rows:
        for signal, expires in _radar_signals(snap, now):
            add('radar', snap, signal, expires)
    return candidates


def build_signal_lists(account, proposals, radar_rows, now, *, settings=None):
    """Merge pending cards and fresh RadarSnapshot rows before display filtering."""
    candidates = _current_candidates(account, proposals, radar_rows, now)
    return _group_candidates(account, candidates, now, settings=settings)


def _group_candidates(account, candidates, now, *, settings=None, saved=None):
    groups = {'passed': [], 'observed': []}
    if not candidates:
        return groups

    settings = settings or SystemGlobalSettings.get_settings()
    pair_ids = {key[0] for key in candidates}
    results = latest_by_plan(SignalValidation, pair_ids)
    links = set(SignalPlanLink.objects.filter(pair_id__in=pair_ids, is_enabled=True)
                .values_list('pair_id', 'strategy', 'timeframe'))
    gate_options = {}
    for idea, prop in candidates.values():
        strategy = 'studio_rules' if idea.signal.get('source') == 'studio' else idea.strategy
        key = idea.pair_id, strategy, idea.timeframe
        if strategy == 'studio_rules' and not gate_options:
            from apps.strategies.studio import StrategyStudioService
            gate_options['active_studio'] = StrategyStudioService.get_active_strategy() or {}
        idea.comparable = _complete(idea, strategy, now)
        decision = _classify_latest(idea.pair, idea.signal, results.get(key), settings, now, **gate_options)
        reason = decision.reason
        if not idea.signal_at:
            reason = 'Нет времени исходного сигнала.'
        elif not idea.comparable and decision.allowed:
            reason = 'Не подтверждены исходные уровни или время сигнала.'
        if not prop:
            prefix = 'Вне рабочего набора.' if key not in links else 'Радар без карточки.'
            reason = f'{prefix} {reason}'
        passed = prop and prop.mode == 'MANUAL' and idea.comparable and decision.allowed
        if prop and prop.mode != 'MANUAL':
            reason = 'Заявка другого режима. В ручных сигналах доступно только наблюдение.'
        idea.original_group = 'passed' if passed else 'observed'
        idea.reason = reason

    if saved is None:
        saved = _snapshots(account, [idea for idea, _ in candidates.values()])
    for key, (idea, prop) in candidates.items():
        original = saved[key]
        if original.expires_at <= now:
            continue
        group, reason = idea.original_group, idea.reason
        if group == 'passed' and (not original.comparable or not _same_terms(original.signal, idea.signal)):
            group, reason = 'observed', 'Условия карточки отличаются от исходного снимка.'
        groups[group].append({'idea': original, 'obj': prop, 'reason': reason})
    return groups


def attach_latest_reviews(rows, user):
    latest = SignalReview.objects.filter(user=user, idea_id=OuterRef('idea_id')).order_by('-answered_at', '-pk')
    reviews = SignalReview.objects.filter(idea_id__in=[r['idea'].pk for r in rows],
                                          pk=Subquery(latest.values('pk')[:1])).defer('answer')
    by_idea = {review.idea_id: review for review in reviews}
    for row in rows:
        row['review'] = by_idea.get(row['idea'].pk)


def _daily_pifagor(rows, now):
    result = {'status': 'missing'}
    for row in rows:
        data = (row.scan_payload or {}).get('pifagor')
        if not isinstance(data, dict) or data.get('timeframe') != '1d' or not data.get('bars'):
            continue
        stamp = _timestamp(data.get('last_candle_at'))
        if not stamp:
            continue
        times = {'computed_at': row.computed_at.isoformat(), 'last_candle_at': stamp.isoformat()}
        if (row.computed_at <= now - timedelta(minutes=RadarSnapshotService.STALE_AFTER_MINUTES)
                or stamp + timedelta(days=1) > row.computed_at or stamp <= now - timedelta(days=2)):
            if result['status'] == 'missing':
                result = {'status': 'stale', **times}
            continue
        return {**data, **times, 'status': 'fresh'}
    return result


def _review_quote(pair, radar, now):
    """Use the desk freshness window. A radar observation has no known tick time."""
    cutoff = now - timedelta(minutes=RadarSnapshotService.STALE_AFTER_MINUTES)
    metric = DerivativesMetric.objects.filter(
        pair=pair, timestamp__lte=now, mark_price__gt=0,
    ).order_by('-timestamp').first()
    if metric and metric.timestamp > cutoff:
        return metric.mark_price, metric.timestamp, None, 'metric', 'fresh'
    for row in radar:
        if cutoff < row.computed_at <= now and row.mark_price and row.mark_price > 0:
            return row.mark_price, None, row.computed_at, 'radar', 'tick_time_unknown'
    stale = metric or any(row.mark_price and row.mark_price > 0 and row.computed_at <= cutoff for row in radar)
    return None, None, None, '', 'stale' if stale else 'missing'


def review_snapshot(idea, now):
    """Match current desk identity without creating ideas or rerunning any strategy."""
    scope = dict(account_id=idea.account_id, pair_id=idea.pair_id)
    proposals = TradeProposal.objects.filter(**scope, status='PENDING', expires_at__gt=now).select_related('pair')
    radar = list(RadarSnapshot.objects.filter(**scope, computed_at__lte=now).select_related('pair')
                 .order_by('-computed_at', '-pk'))
    current = _current_candidates(idea.account, proposals, radar if idea.pair.is_active else [], now)
    match = current.get(idea.identity)
    radar_repriced = False
    try:
        changed = bool(match and not _same_terms(idea.signal, match[0].signal))
        # A dated radar scan recomputes levels at the current mark. A proposal
        # with the same identity still represents fixed execution terms.
        if (changed and idea.signal_at and idea.source == match[0].source == 'radar'
                and _same_plan(idea.signal, match[0].signal)):
            radar_repriced = True
            changed = False
    except (ValueError, TypeError, OverflowError):
        changed = True
    current_tab = None
    if match and idea.expires_at > now:
        current_tab = 'observed'
        if not changed and match[1]:
            groups = _group_candidates(idea.account, {idea.identity: match}, now, saved={idea.identity: idea})
            if groups['passed']:
                current_tab = 'passed'
    price, price_at, radar_at, price_source, price_status = _review_quote(idea.pair, radar, now)
    entry = idea.signal.get('entry_price')
    try:
        change = (float(price) / float(entry) - 1) * 100
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        change = None
    return {
        'available': bool(current_tab and not changed), 'changed': changed, 'current_tab': current_tab,
        'radar_repriced': radar_repriced,
        'expired': idea.expires_at <= now, 'price': price, 'price_at': price_at, 'change': change,
        'price_source': price_source, 'price_status': price_status, 'radar_snapshot_at': radar_at,
        'facts': {
            'idea_id': idea.pk, 'pair': idea.pair.symbol, 'side': idea.side, 'strategy': idea.strategy,
            'timeframe': idea.timeframe, 'signal_at': idea.signal_at, 'expires_at': idea.expires_at,
            'original_group': idea.original_group, 'original_reason': idea.reason,
            'original': {k: idea.signal.get(k) for k in ('entry_type', 'entry_price', 'stop_loss',
                         'take_profit', 'step_r', 'params', 'reason', 'source', 'radar_mode')},
            'requested_at': now, 'mark_price': price, 'price_at': price_at, 'price_source': price_source,
            'radar_repriced': radar_repriced, 'change_from_entry_pct': change,
            'price_status': price_status, 'radar_snapshot_at': radar_at.isoformat() if radar_at else None,
            'pifagor': _daily_pifagor(radar, now),
        },
    }


def manual_card_passes(proposal, settings, now):
    """Recheck the locked MANUAL proposal and its original terms before confirmation."""
    return proposal.mode == 'MANUAL' and bool(build_signal_lists(
        proposal.account, [proposal], [], now, settings=settings,
    )['passed'])
