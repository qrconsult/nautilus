"""Liquid bootstrap pool & 24h market snapshot over existing market_data tables."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, DerivativesMetric

LIQUID_PRIORITY_SYMBOLS: tuple[str, ...] = (
    'BTC/USDT:USDT',
    'ETH/USDT:USDT',
    'SOL/USDT:USDT',
    'XRP/USDT:USDT',
    'BNB/USDT:USDT',
    'LINK/USDT:USDT',
    'DOGE/USDT:USDT',
    'AVAX/USDT:USDT',
    'SUI/USDT:USDT',
    'NEAR/USDT:USDT',
    'AAVE/USDT:USDT',
    'BCH/USDT:USDT',
    'DOT/USDT:USDT',
)


def get_pair_market_snapshot(pair: TradingPair | None) -> dict:
    """Return latest price, 24h % change, 24h volume USD, OI USD, funding % and candle presence."""
    if pair is None:
        return {
            'mark_price': None,
            'change_24h_pct': None,
            'volume_24h_usd': None,
            'open_interest_usd': None,
            'funding_pct': None,
            'has_candles': False,
        }

    from apps.market_data.quality import fetch_closed_candles_tuples, fetch_latest_metric

    metric = fetch_latest_metric(pair)
    mark_price = float(metric.mark_price) if metric and metric.mark_price is not None else None
    funding_pct = float(metric.funding_rate * 100) if metric and metric.funding_rate is not None else None
    oi_usd = float(metric.open_interest) if metric and metric.open_interest is not None else None

    # Prefer 1h candles for 24h stats, fallback to 4h (fast tuple fetch, no ORM instantiation)
    candles = []
    for tf in ('1h', '4h'):
        rows = fetch_closed_candles_tuples(pair, tf, lookback=26, cutoff=None)
        if rows:
            candles = rows
            break

    has_candles = bool(candles)
    change_24h_pct = None
    volume_24h_usd = None

    if candles:
        latest_ts, _, _, _, latest_close, _ = candles[-1]
        if mark_price is None and latest_close > 0:
            mark_price = latest_close
        cutoff = latest_ts - timedelta(hours=24)
        recent_24h = [c for c in candles if c[0] >= cutoff]
        ref_candle = recent_24h[0] if recent_24h else candles[0]
        ref_price = ref_candle[1] or ref_candle[4] or 0.0
        if ref_price > 0 and latest_close > 0:
            change_24h_pct = round(((latest_close - ref_price) / ref_price) * 100.0, 2)
        vol_sum = sum((c[5] or 0.0) * (c[4] or 0.0) for c in recent_24h)
        if vol_sum > 0:
            volume_24h_usd = round(vol_sum, 2)

    return {
        'mark_price': mark_price,
        'change_24h_pct': change_24h_pct,
        'volume_24h_usd': volume_24h_usd,
        'open_interest_usd': oi_usd,
        'funding_pct': funding_pct,
        'has_candles': has_candles,
    }


def activate_liquid_pool(account: ExchangeAccount, limit: int = 8) -> list[TradingPair]:
    """Activate up to `limit` liquid pairs on `account`, prioritizing pairs with existing candles."""
    limit = max(1, min(int(limit or 8), 16))
    existing = {
        p.symbol: p
        for p in TradingPair.objects.filter(exchange=account)
        if '-' not in p.symbol and p.symbol.count('/') == 1
    }

    with_candles: list[TradingPair] = []
    without_candles: list[TradingPair] = []

    for sym in LIQUID_PRIORITY_SYMBOLS:
        pair = existing.get(sym)
        if pair is None:
            continue
        if Candle.objects.filter(pair=pair).exists():
            with_candles.append(pair)
        else:
            without_candles.append(pair)

    chosen = (with_candles + without_candles)[:limit]

    # Fallback: seed top-3 liquid perpetuals if account has none of them yet
    if not chosen:
        for sym in LIQUID_PRIORITY_SYMBOLS[:3]:
            pair, _ = TradingPair.objects.get_or_create(
                exchange=account,
                symbol=sym,
                defaults={
                    'base_asset': sym.split('/')[0],
                    'quote_asset': 'USDT',
                    'is_active': True,
                },
            )
            chosen.append(pair)

    for pair in chosen:
        if not pair.is_active:
            pair.is_active = True
            pair.save(update_fields=['is_active'])

    return chosen
