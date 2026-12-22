"""Stateless experimental screen for Bybit linear USDT perpetuals."""

import math
import time
from statistics import median

import requests


_INVALID = (KeyError, TypeError, ValueError, IndexError, ArithmeticError)
_FAILED = (*_INVALID, requests.RequestException)
_SUFFIX = '/USDT:USDT'


def _number(value, *, zero=False):
    number = float(value)
    if not math.isfinite(number) or number < 0 or (not zero and number == 0):
        raise ValueError('Invalid market value')
    return number


def _get(session, deadline, endpoint, **params):
    if time.monotonic() >= deadline:
        raise requests.Timeout('Scan budget exhausted')
    response = session.get(
        f'https://api.bybit.com/v5/market/{endpoint}', params={'category': 'linear', **params},
        timeout=(2, 3), allow_redirects=False,
    )
    response.raise_for_status()
    data = response.json()
    ts = _number(data['time']) / 1000
    result = data['result']
    if (data['retCode'] != 0 or abs(time.time() - ts) > 10 or not isinstance(result, dict)
            or result.get('category', 'linear') != 'linear'):
        raise ValueError('Invalid or stale Bybit response')
    return ts, result


def _quote(row):
    bid, ask = _number(row['bid1Price']), _number(row['ask1Price'])
    if ask <= bid:
        raise ValueError('Crossed quote')
    return {
        'bid': bid, 'ask': ask,
        'bid_usd': _number(bid * _number(row['bid1Size'])),
        'ask_usd': _number(ask * _number(row['ask1Size'])),
        'turnover': _number(row['turnover24h'], zero=True),
        'oi': _number(row['openInterest'], zero=True),
    }


def _shortlist(ts, quotes, previous):
    try:
        elapsed = ts - _number(previous['ts'])
        old = previous['quotes']
    except _INVALID:
        return []
    if not 30 <= elapsed <= 90 or not isinstance(old, dict):
        return []
    candidates = []
    for symbol, q in quotes.items():
        if not 0 < q['turnover'] <= 20_000_000 or not q['oi']:
            continue
        if round(q['ask'] / q['bid'], 12) > 1.003:
            continue
        try:
            change = _number(q['bid'] / _number(old[symbol]['bid']))
            oi = _number(q['oi'] / _number(old[symbol]['oi']))
        except _INVALID:
            continue
        if change >= 1.003 or (change > 1 and oi >= 1.005):
            candidates.append((change, symbol, oi, elapsed))
    return sorted(candidates, reverse=True)[:6]


def _volume(result, market, ts):
    if result['symbol'] != market:
        raise ValueError('Wrong candle symbol')
    bars = {int(row[0]): row for row in result['list']}
    if len(bars) != len(result['list']):
        raise ValueError('Duplicate candle')
    end = int(ts // 60) * 60000
    closed = [bars[end - i * 60000] for i in range(1, 22)]
    volumes = [_number(row[5], zero=True) for row in closed]
    baseline = median(volumes[1:])
    if baseline and volumes[0] >= 3 * baseline and _number(closed[0][6], zero=True) >= 1000:
        return volumes[0], baseline


def _flow(result, market, ts):
    seen = set()
    total = bought = 0.0
    for row in result['list']:
        age = ts - _number(row['time']) / 1000
        if not 0 <= age < 60 or row.get('isBlockTrade'):
            continue
        if row['symbol'] != market or row['side'] not in ('Buy', 'Sell') or not row['execId']:
            raise ValueError('Invalid trade')
        if row['execId'] in seen:
            continue
        seen.add(row['execId'])
        amount = _number(row['price']) * _number(row['size'])
        total += amount
        if row['side'] == 'Buy':
            bought += amount
    if len(seen) >= 10 and _number(total) >= 500 and bought / total >= 0.65:
        return len(seen), bought / total


def _check(session, deadline, market, ts, candidate):
    change, symbol, oi, elapsed = candidate
    _, candles = _get(session, deadline, 'kline', symbol=market, interval='1', limit=23)
    volume = _volume(candles, market, ts)
    if not volume:
        return
    _, trades = _get(session, deadline, 'recent-trade', symbol=market, limit=1000)
    flow = _flow(trades, market, ts)
    if not flow:
        return
    now, book = _get(session, deadline, 'orderbook', symbol=market, limit=200)
    if book['s'] != market or abs(now - _number(book['ts']) / 1000) > 5:
        raise ValueError('Invalid order book')
    bid, ask = _number(book['b'][0][0]), _number(book['a'][0][0])
    _number(book['a'][0][1])
    if ask <= bid or round(ask / bid, 12) > 1.003:
        return
    depth = 0.0
    last = math.inf
    for price, size in book['b']:
        price = _number(price)
        if price >= last:
            raise ValueError('Unordered bids')
        last = price
        if price < bid * 0.995:
            break
        depth += price * _number(size)
    count, share = flow
    return {
        'symbol': symbol, 'stage': 'impulse' if change >= 1.01 else 'early',
        'depth_usd': _number(depth),
        'reason': (
            f'За {elapsed:.0f} с цена bid {change - 1:+.2%}, открытый интерес {oi - 1:+.2%}. '
            f'Объём закрытой минуты {volume[0]:.6g} против медианы {volume[1]:.6g} за 20 мин. '
            f'Агрессивные покупки: {share:.0%} оборота ({count} сделок за последние 60 с, '
            f'выборка до 1000). Спред {ask / bid - 1:.2%}, заявки на покупку в пределах '
            f'0,5% от bid: {depth:.2f} USDT.'
        ),
    }


def scan(symbols: set[str], previous: dict) -> dict:
    """Return a single exchange snapshot and independently confirmed candidates."""
    out = {'ts': 0.0, 'quotes': {}, 'alerts': [], 'checked': 0, 'errors': 0}
    markets = {s.removesuffix(_SUFFIX) + 'USDT': s for s in symbols if s.endswith(_SUFFIX)}
    deadline = time.monotonic() + 35
    with requests.Session() as session:
        session.trust_env = False  # Never read .netrc credentials.
        try:
            ts, result = _get(session, deadline, 'tickers')
            if not isinstance(result['list'], list) or not result['list']:
                raise ValueError('Missing tickers')
        except _FAILED:
            out['errors'] = 1
            return out
        out['ts'] = ts
        for row in result['list']:
            try:
                symbol = markets.get(row['symbol'])
                if symbol:
                    out['quotes'][symbol] = _quote(row)
            except _INVALID:
                out['errors'] += 1
        for candidate in _shortlist(ts, out['quotes'], previous):
            if time.monotonic() >= deadline:
                out['errors'] += 1
                break
            out['checked'] += 1
            market = candidate[1].removesuffix(_SUFFIX) + 'USDT'
            try:
                alert = _check(session, deadline, market, ts, candidate)
                if alert:
                    out['alerts'].append(alert)
            except _FAILED:
                out['errors'] += 1
    return out
