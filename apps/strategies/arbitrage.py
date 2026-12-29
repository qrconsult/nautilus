"""Cross-exchange public price & funding arbitrage scanner (zero API keys required)."""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Iterable

import ccxt

logger = logging.getLogger(__name__)

# Strict CCXT-like symbol validation: letters/digits and . _ / - with optional :suffix.
# Rejects < > & quotes backticks whitespace and all other characters.
# Bounded length: base symbol max 63 chars, suffix max 32 chars, total max 96.
_ARB_SYMBOL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._/-]{0,62}(:[A-Za-z0-9][A-Za-z0-9._/-]{0,31})?$')
_ARB_SYMBOL_MAX_LEN = 96


def validate_arb_symbol(symbol: str) -> str:
    """Validate and normalize a single arbitrage symbol.

    Accepts only normalized CCXT-like symbols: letters/digits and . _ / -
    with optional :suffix. Rejects < > & quotes backticks whitespace and
    all other characters. Raises ValueError on invalid input.
    """
    if not isinstance(symbol, str):
        raise ValueError(f"Symbol must be a string, got {type(symbol).__name__}")
    normalized = symbol.strip().upper()
    if not normalized:
        raise ValueError("Symbol must not be empty")
    if len(normalized) > _ARB_SYMBOL_MAX_LEN:
        raise ValueError(f"Symbol too long ({len(normalized)} chars, max {_ARB_SYMBOL_MAX_LEN})")
    if not _ARB_SYMBOL_RE.match(normalized):
        raise ValueError(f"Invalid symbol format: {symbol!r}")
    return normalized


def validate_arb_symbols(symbols: Iterable[str]) -> list[str]:
    """Validate a list of arbitrage symbols. Raises ValueError on any invalid symbol."""
    return [validate_arb_symbol(s) for s in symbols]

DEFAULT_ARB_EXCHANGES = (
    # `gate` — актуальный идентификатор Gate в ccxt (прежний `gateio` удалён).
    'bybit', 'binance', 'okx', 'bitget', 'gate', 'mexc',
)
DEFAULT_ARB_SYMBOLS = (
    'BTC/USDT:USDT',
    'ETH/USDT:USDT',
    'SOL/USDT:USDT',
    'BNB/USDT:USDT',
    'XRP/USDT:USDT',
    'DOGE/USDT:USDT',
)
DEFAULT_ROUND_TRIP_FEE_PCT = 0.10  # 0.05% taker buy + 0.05% taker sell
DEFAULT_MIN_NET_SPREAD_PCT = 0.15
DEFAULT_MIN_PROFIT_USD = 1.0
FALLBACK_FUNDING_INTERVAL_HOURS = 8
MIN_FUNDING_APR_PCT = 5.0
FUNDING_HOLD_DAYS = 30.0

# CCXT market metadata keys used by exchanges to describe the funding period.
_INTERVAL_KEYS = (
    'fundingIntervalHour',
    'fundingIntervalHours',
    'fundingRateInterval',
    'fundingRateIntervalHours',
    'fundingInterval',
    'intervalHours',
    'interval',
)


def _parse_interval_hours(value) -> int | None:
    """Parse a funding interval such as 8, '4h' or '1' into whole hours."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        hours = int(value)
    else:
        text = str(value).strip().lower()
        if text.endswith('h'):
            text = text[:-1].strip()
        if not text.isdigit():
            return None
        hours = int(text)
    if 1 <= hours <= 24 * 31:
        return hours
    return None


def _interval_from_mapping(mapping) -> int | None:
    if not isinstance(mapping, dict):
        return None
    for key in _INTERVAL_KEYS:
        hours = _parse_interval_hours(mapping.get(key))
        if hours:
            return hours
    return None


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

        market_intervals: dict[str, int] = {}
        try:
            markets = client.load_markets()
            if isinstance(markets, dict):
                for market_sym, market in markets.items():
                    info = market.get('info') if isinstance(market, dict) else None
                    hours = _interval_from_mapping(info) or _interval_from_mapping(market)
                    if hours:
                        market_intervals[market_sym] = hours
        except Exception as exc:
            logger.debug("Arbitrage markets unavailable for %s: %s", exchange_id, exc)

        funding_map: dict = {}
        funding_intervals: dict[str, int] = {}
        if getattr(client, 'has', {}).get('fetchFundingRates'):
            try:
                raw_fr = client.fetch_funding_rates(symbols)
                if isinstance(raw_fr, dict):
                    funding_map = raw_fr
                    for sym, entry in raw_fr.items():
                        hours = _interval_from_mapping(entry)
                        if hours:
                            funding_intervals[sym] = hours
            except Exception as exc:
                logger.debug("Arbitrage funding rates unavailable for %s: %s", exchange_id, exc)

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

            ticker_info = t.get('info') if isinstance(t.get('info'), dict) else None
            interval_hours = (
                funding_intervals.get(sym)
                or market_intervals.get(sym)
                or _interval_from_mapping(ticker_info)
            )

            out['quotes'][sym] = {
                'bid': float(bid),
                'ask': float(ask),
                'last': float(last) if last else float(bid),
                'funding_rate': fr_rate,
                'interval_hours': interval_hours,
            }
    except Exception as exc:
        out['error'] = str(exc)
        logger.warning("Arbitrage snapshot failed for %s: %s", exchange_id, exc)
    return out


class CrossExchangeArbitrageScanner:
    """Computes public cross-exchange price spreads and funding-rate spreads."""

    @staticmethod
    def _setting(settings, name: str, default: float) -> float:
        """Read a threshold from a settings model instance or a plain dict."""
        if settings is None:
            return float(default)
        value = settings.get(name, default) if isinstance(settings, dict) else getattr(settings, name, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    @classmethod
    def _thresholds(cls, settings, fee_round_trip_pct: float) -> tuple[float, float, float]:
        min_spread = max(0.0, cls._setting(settings, 'arb_min_net_spread_pct', DEFAULT_MIN_NET_SPREAD_PCT))
        min_profit = max(0.0, cls._setting(settings, 'arb_min_profit_usd', DEFAULT_MIN_PROFIT_USD))
        fee_pct = max(0.0, cls._setting(settings, 'arb_fee_round_trip_pct', fee_round_trip_pct))
        return min_spread, min_profit, fee_pct

    @staticmethod
    def _funding_interval(long_q: dict, short_q: dict) -> tuple[int, str]:
        """Prefer exchange-reported interval; otherwise mark an explicit 8h fallback."""
        for quote in (short_q, long_q):
            hours = _parse_interval_hours(quote.get('interval_hours'))
            if hours:
                return hours, 'exchange'
        return FALLBACK_FUNDING_INTERVAL_HOURS, 'fallback_8h'

    @classmethod
    def _funding_rows(
        cls,
        snapshots: dict,
        sym_list: list[str],
        ex_list: Iterable[str] | None = None,
        fee_pct: float = DEFAULT_ROUND_TRIP_FEE_PCT,
        notional: float = 1000.0,
        min_profit_usd: float = DEFAULT_MIN_PROFIT_USD,
        min_apr_pct: float = MIN_FUNDING_APR_PCT,
    ) -> list[dict]:
        """Build funding-spread rows; pure calculation, no network or DB access."""
        ex_names = list(dict.fromkeys(ex_list if ex_list is not None else snapshots.keys()))
        fee_pct = max(0.0, float(fee_pct))
        notional = max(10.0, float(notional or 1000.0))
        rows: list[dict] = []

        for sym in sym_list:
            fr_items = []
            for ex in ex_names:
                quote = (snapshots.get(ex) or {}).get(sym)
                if quote and quote.get('funding_rate') is not None:
                    fr_items.append((ex, quote))
            if len(fr_items) < 2:
                continue

            ordered = sorted(fr_items, key=lambda item: float(item[1]['funding_rate']))
            long_ex, long_q = ordered[0]
            short_ex, short_q = ordered[-1]
            if long_ex == short_ex:
                continue

            diff_pct = (float(short_q['funding_rate']) - float(long_q['funding_rate'])) * 100.0
            interval_hours, interval_source = cls._funding_interval(long_q, short_q)
            gross_apr_pct = diff_pct * (24.0 / interval_hours) * 365.0
            # Round-trip entry/exit fees amortised over a 30-day hold (~12 round trips/year).
            net_apr_pct = gross_apr_pct - (fee_pct * (365.0 / FUNDING_HOLD_DAYS))
            est_profit_usd = notional * (net_apr_pct / 100.0) * (FUNDING_HOLD_DAYS / 365.0)
            rows.append({
                'symbol': sym,
                'long_exchange': long_ex,
                'long_funding_pct': round(float(long_q['funding_rate']) * 100.0, 5),
                'short_exchange': short_ex,
                'short_funding_pct': round(float(short_q['funding_rate']) * 100.0, 5),
                'funding_diff_pct': round(diff_pct, 5),
                'interval_hours': interval_hours,
                'interval_source': interval_source,
                'gross_apr_pct': round(gross_apr_pct, 2),
                'net_apr_pct': round(net_apr_pct, 2),
                'est_profit_usd': round(est_profit_usd, 2),
                'actionable': net_apr_pct >= min_apr_pct and est_profit_usd >= min_profit_usd,
            })

        rows.sort(key=lambda row: row['net_apr_pct'], reverse=True)
        return rows

    @classmethod
    def scan(
        cls,
        exchanges: Iterable[str] = DEFAULT_ARB_EXCHANGES,
        symbols: Iterable[str] = DEFAULT_ARB_SYMBOLS,
        notional_usd: float = 1000.0,
        fee_round_trip_pct: float = DEFAULT_ROUND_TRIP_FEE_PCT,
        settings=None,
    ) -> dict:
        """Pure calculation: fetch quotes, compute opportunities, return payload.

        Persistence is the caller's responsibility (see ArbScan); this method
        never writes to the database so it can be used in read-only contexts.
        """
        ex_list = [str(e).strip().lower() for e in exchanges if str(e).strip()]
        # Validate symbols before any network call (_fetch_exchange_snapshot).
        sym_list = validate_arb_symbols(symbols)
        notional = max(10.0, float(notional_usd or 1000.0))
        min_spread_pct, min_profit_usd, fee_pct = cls._thresholds(settings, fee_round_trip_pct)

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
                    'actionable': net_pct >= min_spread_pct and est_profit >= min_profit_usd,
                })

        price_opportunities.sort(key=lambda r: r['net_spread_pct'], reverse=True)
        funding_opportunities = cls._funding_rows(
            snapshots, sym_list, ex_list,
            fee_pct=fee_pct,
            notional=notional,
            min_profit_usd=min_profit_usd,
        )

        now = datetime.now(timezone.utc)
        return {
            'exchanges': ex_list,
            'symbols': sym_list,
            'notional_usd': notional,
            'fee_round_trip_pct': round(fee_pct, 4),
            'min_net_spread_pct': round(min_spread_pct, 4),
            'min_profit_usd': round(min_profit_usd, 2),
            'price_opportunities': price_opportunities,
            'funding_opportunities': funding_opportunities,
            'exchange_errors': exchange_errors,
            'quotes_count': sum(len(v) for v in snapshots.values()),
            'scanned_at': now.strftime('%H:%M:%S UTC'),
            'created_at': now.isoformat(),
        }
