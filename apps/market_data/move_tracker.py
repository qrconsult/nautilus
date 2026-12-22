"""Public quote observations only. No broker, advisor or execution imports."""
from datetime import timedelta
from decimal import Decimal
from math import log

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from .models import MoveEvent, MoveScan

WINDOW = 1800
MAX_GAP = 90
NOTIONAL = 100


def spread(q):
    return 200 * (q['ask'] - q['bid']) / (q['ask'] + q['bid'])


def match_control(target, quotes, blocked):
    matches = []
    for symbol, q in quotes.items():
        if symbol in blocked or q['turnover'] <= 0 or target['turnover'] <= 0:
            continue
        ratio = q['turnover'] / target['turnover']
        gap = abs(spread(q) - spread(target))
        if .5 <= ratio <= 2 and gap <= .1:
            matches.append((abs(log(ratio)) + gap * 10, symbol))
    return min(matches)[1] if matches else ''


def advance(state, quote, ts, start):
    if state.get('status'):
        return
    elapsed = ts - start
    last = state.get('last', start)
    if ts <= last:
        return
    if ts-last > MAX_GAP:
        state['gap'] = True
    if elapsed <= WINDOW and quote:
        state['last'] = ts
        if 'entry' not in state:
            if elapsed > MAX_GAP:
                state['status'] = 'missing'
                return
            if quote['ask_usd'] < NOTIONAL:
                state['status'] = 'thin'
                return
            state['entry'] = quote['ask']
            state['entry_at'] = ts
        value = 100 * (quote['bid'] / state['entry'] - 1)
        state['drawdown'] = min(state.get('drawdown', 0), value)
        if quote['bid_usd'] < NOTIONAL * quote['bid'] / state['entry']:
            state['thin_exit'] = True
        else:
            state['peak'] = max(state.get('peak', value), value)
            if Decimal(str(quote['bid'])) >= Decimal(str(state['entry'])) * Decimal('1.05'):
                state.setdefault('hit_seconds', round(elapsed))
    if elapsed >= WINDOW:
        incomplete = (state.get('gap') or 'entry' not in state or
                      start + WINDOW - state.get('last', start) > MAX_GAP)
        if 'hit_seconds' in state:
            state['status'] = 'hit'
        elif incomplete:
            state['status'] = 'missing'
        else:
            state['status'] = 'thin' if state.get('thin_exit') else 'miss'


@transaction.atomic
def record(account, snapshot, now):
    ts, quotes = snapshot['ts'], snapshot['quotes']
    if not quotes or not 0 <= now.timestamp()-ts <= 55:
        raise ValueError('Missing, stale or future Bybit snapshot')
    current = MoveScan.objects.filter(account=account).first()
    if current and ts <= current.snapshot['ts']:
        return
    events = MoveEvent.objects.filter(account=account)
    blocked = set(events.filter(alerted_at__gte=now-timedelta(seconds=WINDOW)).values_list('symbol', flat=True))
    for event in events.filter(finished=False):
        start = event.alerted_at.timestamp()
        advance(event.observation, quotes.get(event.symbol), ts, start)
        if event.control_symbol:
            advance(event.control, quotes.get(event.control_symbol), ts, start)
        event.finished = bool(event.observation.get('status') and
                              (not event.control_symbol or event.control.get('status')))
        event.save(update_fields=['observation', 'control', 'finished'])
    unavailable = blocked | {a['symbol'] for a in snapshot['alerts']} | {'BTC/USDT:USDT', 'ETH/USDT:USDT'}
    for alert in snapshot['alerts']:
        symbol = alert['symbol']
        if symbol in blocked or symbol not in quotes:
            continue
        q = quotes[symbol]
        control = match_control(q, quotes, unavailable)
        unavailable.add(control)
        blocked.add(symbol)
        events.create(account=account, symbol=symbol, stage=alert['stage'], alerted_at=now,
                      control_symbol=control, evidence={**alert, 'spread': spread(q), 'quote': q,
                                                        'control_quote': quotes.get(control)})
    MoveScan.objects.update_or_create(account=account, defaults={'snapshot': snapshot, 'seen_at': now})
    # Историю радара не удаляем: события с недостатком ликвидности — часть
    # выборки для оценки качества обнаружения и исполнения.


def run_moves():
    from .moves import scan
    account = ExchangeAccount.objects.filter(pk=1, exchange_id='bybit', is_active=True).first()
    settings = SystemGlobalSettings.objects.order_by('pk').first()
    if not account or not settings or settings.execution_mode != 'SIGNALS':
        return
    symbols = set(TradingPair.objects.filter(exchange=account, is_active=True,
                                             symbol__endswith='/USDT:USDT').values_list('symbol', flat=True))
    previous = MoveScan.objects.filter(account=account).first()
    data = scan(symbols, previous.snapshot if previous else {})
    record(account, data, timezone.now())


def panel(account):
    if account.pk != 1 or account.exchange_id != 'bybit':
        return None
    current = MoveScan.objects.filter(account=account).first()
    if not current:
        return {'waiting': True}
    data = current.snapshot
    events = list(MoveEvent.objects.filter(account=account).order_by('-alerted_at', '-pk')[:500])
    groups = []
    for stage, title in [('early', 'Необычная активность'), ('impulse', 'Импульс начался')]:
        group = [e for e in events if e.stage == stage]
        paired = [e for e in group if e.finished and e.observation.get('status') in ('hit', 'miss')
                  and e.control.get('status') in ('hit', 'miss')]
        groups.append(dict(title=title, total=len(group), paired=len(paired),
                           hits=sum(e.observation['status'] == 'hit' for e in paired),
                           control_hits=sum(e.control['status'] == 'hit' for e in paired),
                           misses=sum(e.observation.get('status') == 'miss' for e in group),
                           missing=sum(e.observation.get('status') == 'missing' for e in group),
                           thin=sum(e.observation.get('status') == 'thin' for e in group)))
    return dict(seen_at=current.seen_at, stale=timezone.now()-current.seen_at > timedelta(seconds=MAX_GAP),
                count=len(data['quotes']), checked=data['checked'], errors=data['errors'],
                groups=groups, events=events[:20])
