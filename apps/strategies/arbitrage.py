"""Cross-exchange public price & funding arbitrage scanner (zero API keys required)."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Iterable

import ccxt

logger = logging.getLogger(__name__)

DEFAULT_ARB_EXCHANGES = ('bybit', 'binance', 'okx', 'bitget', 'gateio', 'mexc')
DEFAULT_ARB_SYMBOLS = (
    'BTC/USDT:USDT',
    'ETH/USDT:USDT',
    'SOL/USDT:USDT',
    'BNB/USDT:USDT',
    'XRP/USDT:USDT',
    'DOGE/USDT:USDT',
)
DEFAULT_ROUND_TRIP_FEE_PCT = 0.10  # 0.05% taker buy + 0.05% taker sell


def _make_public_client(exchange_id: str):
    cls = getattr(ccxt, exchange_id, None)
    if cls is None:
        raise ValueError(f"Биржа '{exchange_id}' не найдена в CCXT.")
    return cls({
        'enableRateLimit': True,
        'timeout': 7000,
        'options': {'defaultType': 'swap'},
    })


def _fetch_exchange_snapshot(exchange_id: str, symbols: list[str]) -> dict:
    """Fetch public tickers & funding rates for one exchange with graceful isolation."""
    out = {'exchange': exchange_id, 'quotes': {}, 'error': None}
    try:
        client = _make_public_client(exchange_id)
        try:
            tickers = client.fetch_tickers(symbols)
        except Exception:
            tickers = {}
            for sym in symbols:
                try:
                    tickers[sym] = client.fetch_ticker(sym)
                except Exception:
                    continue

        funding_map = {}
        if getattr(client, 'has', {}).get('fetchFundingRates'):
            try:
                raw_fr = client.fetch_funding_rates(symbols)
                if isinstance(raw_fr, dict):
                    funding_map = raw_fr
            except Exception:
                funding_map = {}

        for sym in symbols:
            t = tickers.get(sym) if isinstance(tickers, dict) else None
            if not t:
                continue
            bid = t.get('bid') or t.get('last') or t.get('close')
            ask = t.get('ask') or t.get('last') or t.get('close')
            last = t.get('last') or t.get('close') or bid or ask
            if not bid or not ask or float(bid) <= 0 or float(ask) <= 0:
                continue

            fr_entry = funding_map.get(sym) if isinstance(funding_map, dict) else None
            fr_rate = None
            if isinstance(fr_entry, dict) and fr_entry.get('fundingRate') is not None:
                fr_rate = float(fr_entry['fundingRate'])
            elif isinstance(t.get('info'), dict) and t['info'].get('fundingRate') is not None:
                try:
                    fr_rate = float(t['info']['fundingRate'])
                except (TypeError, ValueError):
                    fr_rate = None

            out['quotes'][sym] = {
                'bid': float(bid),
                'ask': float(ask),
                'last': float(last) if last else float(bid),
                'funding_rate': fr_rate,
            }
    except Exception as exc:
        out['error'] = str(exc)
        logger.warning("Arbitrage snapshot failed for %s: %s", exchange_id, exc)
    return out


class CrossExchangeArbitrageScanner:
    """Computes public cross-exchange price spreads and funding-rate spreads."""

    _cached_scan: dict | None = None
    _cached_ts: float = 0.0

    @classmethod
    def get_cached_scan(cls, max_age_sec: int = 300) -> dict | None:
        if cls._cached_scan is None:
            return None
        if (time.monotonic() - cls._cached_ts) > max(1, int(max_age_sec)):
            return None
        return dict(cls._cached_scan)

    @classmethod
    def scan(
        cls,
        exchanges: Iterable[str] = DEFAULT_ARB_EXCHANGES,
        symbols: Iterable[str] = DEFAULT_ARB_SYMBOLS,
        notional_usd: float = 1000.0,
        fee_round_trip_pct: float = DEFAULT_ROUND_TRIP_FEE_PCT,
    ) -> dict:
        ex_list = [str(e).strip().lower() for e in exchanges if str(e).strip()]
        sym_list = [str(s).strip().upper() for s in symbols if str(s).strip()]
        notional = max(10.0, float(notional_usd or 1000.0))
        fee_pct = max(0.0, float(fee_round_trip_pct))

        snapshots: dict[str, dict] = {}
        exchange_errors: dict[str, str] = {}

        if ex_list and sym_list:
            with ThreadPoolExecutor(max_workers=min(6, len(ex_list))) as pool:
                futures = {
                    pool.submit(_fetch_exchange_snapshot, ex, sym_list): ex
                    for ex in ex_list
                }
                for fut in as_completed(futures):
                    snap = fut.result()
                    ex = snap['exchange']
                    snapshots[ex] = snap['quotes']
                    if snap['error']:
                        exchange_errors[ex] = snap['error']

        price_opportunities = []
        funding_opportunities = []

        for sym in sym_list:
            per_ex = []
            for ex in ex_list:
                q = (snapshots.get(ex) or {}).get(sym)
                if q:
                    per_ex.append((ex, q))
            if len(per_ex) < 2:
                continue

            # Best buy (lowest ask) vs best sell (highest bid)
            buy_ex, buy_q = min(per_ex, key=lambda item: item[1]['ask'])
            sell_ex, sell_q = max(per_ex, key=lambda item: item[1]['bid'])
            if buy_ex != sell_ex and buy_q['ask'] > 0:
                gross_pct = (sell_q['bid'] - buy_q['ask']) / buy_q['ask'] * 100.0
                net_pct = gross_pct - fee_pct
                est_profit = notional * (net_pct / 100.0)
                price_opportunities.append({
                    'symbol': sym,
                    'buy_exchange': buy_ex,
                    'buy_ask': round(buy_q['ask'], 6),
                    'sell_exchange': sell_ex,
                    'sell_bid': round(sell_q['bid'], 6),
                    'gross_spread_pct': round(gross_pct, 4),
                    'net_spread_pct': round(net_pct, 4),
                    'est_profit_usd': round(est_profit, 2),
                    'actionable': net_pct > 0,
                })

            # Funding arbitrage (Long lowest funding, Short highest funding)
            fr_items = [(ex, q) for ex, q in per_ex if q.get('funding_rate') is not None]
            if len(fr_items) >= 2:
                long_ex, long_q = min(fr_items, key=lambda item: item[1]['funding_rate'])
                short_ex, short_q = max(fr_items, key=lambda item: item[1]['funding_rate'])
                if long_ex != short_ex:
                    diff_8h_pct = (short_q['funding_rate'] - long_q['funding_rate']) * 100.0
                    gross_apr_pct = diff_8h_pct * 3.0 * 365.0
                    # Amortize round-trip entry/exit fees over a 30-day hold
                    net_apr_pct = gross_apr_pct - (fee_pct * 12.0)
                    funding_opportunities.append({
                        'symbol': sym,
                        'long_exchange': long_ex,
                        'long_funding_pct': round(long_q['funding_rate'] * 100.0, 5),
                        'short_exchange': short_ex,
                        'short_funding_pct': round(short_q['funding_rate'] * 100.0, 5),
                        'funding_diff_pct': round(diff_8h_pct, 5),
                        'gross_apr_pct': round(gross_apr_pct, 2),
                        'net_apr_pct': round(net_apr_pct, 2),
                        'actionable': net_apr_pct >= 5.0,
                    })

        price_opportunities.sort(key=lambda r: r['net_spread_pct'], reverse=True)
        funding_opportunities.sort(key=lambda r: r['net_apr_pct'], reverse=True)

        result = {
            'exchanges': ex_list,
            'symbols': sym_list,
            'notional_usd': notional,
            'fee_round_trip_pct': fee_pct,
            'price_opportunities': price_opportunities,
            'funding_opportunities': funding_opportunities,
            'exchange_errors': exchange_errors,
            'quotes_count': sum(len(v) for v in snapshots.values()),
            'scanned_at': datetime.now(timezone.utc).strftime('%H:%M:%S UTC'),
        }
        if result['quotes_count'] > 0:
            cls._cached_scan = dict(result)
            cls._cached_ts = time.monotonic()
        return result
