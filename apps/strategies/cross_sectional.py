"""Cross-sectional momentum (dollar-neutral long top-K / short bottom-K) portfolio engine.

Ranks a universe of crypto perpetuals (e.g. 24 loaded coins) on volatility-adjusted
momentum, filters extreme adverse funding, and rebalances periodically with realistic
taker fees, slippage, and settled funding accruals. Strictly zero lookahead.
"""

from __future__ import annotations

import bisect
import math
import statistics
from dataclasses import dataclass
from datetime import timedelta

from apps.exchanges.models import TradingPair
from apps.market_data.models import Candle, FundingHistory
from apps.market_data.quality import closed_candle_cutoff


@dataclass(frozen=True)
class AssetSeries:
    symbol: str
    ts: list
    opens: list[float]
    closes: list[float]
    funding_ts: list
    funding_rates: list[float]


class CrossSectionalMomentumEngine:
    """Multi-asset market-neutral momentum backtester and live ranker."""

    TAKER_FEE = 0.0005
    SLIPPAGE = 0.0002

    @classmethod
    def load_universe(
        cls,
        pairs: list[TradingPair],
        timeframe: str = '1d',
        min_bars: int = 120,
    ) -> dict[str, AssetSeries]:
        cutoff = closed_candle_cutoff(timeframe)
        universe: dict[str, AssetSeries] = {}
        for pair in pairs:
            rows = list(
                Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__lte=cutoff)
                .order_by('timestamp')
                .values_list('timestamp', 'open', 'close')
            )
            if len(rows) < min_bars:
                continue
            f_rows = list(
                FundingHistory.objects.filter(pair=pair)
                .order_by('timestamp')
                .values_list('timestamp', 'rate')
            )
            universe[pair.symbol] = AssetSeries(
                symbol=pair.symbol,
                ts=[r[0] for r in rows],
                opens=[float(r[1]) for r in rows],
                closes=[float(r[2]) for r in rows],
                funding_ts=[r[0] for r in f_rows],
                funding_rates=[float(r[1]) for r in f_rows],
            )
        return universe

    @staticmethod
    def _latest_funding(series: AssetSeries, ts) -> float:
        if not series.funding_ts:
            return 0.0
        idx = bisect.bisect_right(series.funding_ts, ts) - 1
        return series.funding_rates[idx] if idx >= 0 else 0.0

    @staticmethod
    def _period_funding_sum(series: AssetSeries, start_ts, end_ts) -> float:
        if not series.funding_ts:
            return 0.0
        left = bisect.bisect_right(series.funding_ts, start_ts)
        right = bisect.bisect_right(series.funding_ts, end_ts)
        if left >= right:
            return 0.0
        return sum(series.funding_rates[left:right])

    @classmethod
    def rank_at_timestamp(
        cls,
        universe: dict[str, AssetSeries],
        ts,
        lookback_bars: int = 14,
        max_funding_long: float = 0.0008,
        min_funding_short: float = -0.0008,
    ) -> list[dict]:
        """Score every coin available at `ts` using strictly past closed bars."""
        scored: list[dict] = []
        for sym, ser in universe.items():
            idx = bisect.bisect_right(ser.ts, ts) - 1
            if idx < lookback_bars or ser.ts[idx] != ts:
                continue
            window = ser.closes[idx - lookback_bars:idx + 1]
            if window[0] <= 0 or window[-1] <= 0:
                continue
            raw_ret = (window[-1] / window[0]) - 1.0
            step_rets = [
                (window[j] / window[j - 1]) - 1.0
                for j in range(1, len(window))
                if window[j - 1] > 0
            ]
            vol = statistics.pstdev(step_rets) if len(step_rets) > 1 else 0.0
            score = raw_ret / max(vol, 0.005)
            fr = cls._latest_funding(ser, ts)
            scored.append({
                'symbol': sym,
                'score': score,
                'return_pct': raw_ret * 100.0,
                'vol_pct': vol * 100.0,
                'funding_rate': fr,
                'long_ok': fr <= max_funding_long,
                'short_ok': fr >= min_funding_short,
            })
        scored.sort(key=lambda r: r['score'], reverse=True)
        return scored

    @classmethod
    def get_live_ranking(
        cls,
        lookback_bars: int = 14,
        top_k: int = 3,
        timeframe: str = '1d',
        max_funding_long: float = 0.0008,
        min_funding_short: float = -0.0008,
    ) -> dict:
        """Fast live ranking on the latest closed bar across loaded research pairs."""
        from django.db.models import Count

        cutoff = closed_candle_cutoff(timeframe)
        candidates = (
            TradingPair.objects
            .filter(exchange__name__startswith='Research')
            .annotate(c=Count('candles'))
            .filter(c__gte=lookback_bars + 2)
            .order_by('symbol', '-c')
        )
        by_sym: dict[str, TradingPair] = {}
        for p in candidates:
            if p.symbol not in by_sym:
                by_sym[p.symbol] = p

        scored: list[dict] = []
        latest_ts = None
        need = lookback_bars + 2

        for sym, pair in sorted(by_sym.items()):
            rows = list(
                Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__lte=cutoff)
                .order_by('-timestamp')
                .values_list('timestamp', 'close')[:need]
            )
            if len(rows) <= lookback_bars:
                continue
            rows.reverse()
            bar_ts = rows[-1][0]
            if latest_ts is None or bar_ts > latest_ts:
                latest_ts = bar_ts

            window = [float(r[1]) for r in rows[-(lookback_bars + 1):]]
            if window[0] <= 0 or window[-1] <= 0:
                continue
            raw_ret = (window[-1] / window[0]) - 1.0
            step_rets = [
                (window[j] / window[j - 1]) - 1.0
                for j in range(1, len(window))
                if window[j - 1] > 0
            ]
            vol = statistics.pstdev(step_rets) if len(step_rets) > 1 else 0.0
            score = raw_ret / max(vol, 0.005)

            last_f = (
                FundingHistory.objects.filter(pair=pair, timestamp__lte=bar_ts)
                .order_by('-timestamp')
                .values_list('rate', flat=True)
                .first()
            )
            fr = float(last_f) if last_f is not None else 0.0
            scored.append({
                'symbol': sym,
                'score': round(score, 2),
                'return_pct': round(raw_ret * 100.0, 2),
                'vol_pct': round(vol * 100.0, 2),
                'funding_pct': round(fr * 100.0, 4),
                'long_ok': fr <= max_funding_long,
                'short_ok': fr >= min_funding_short,
            })

        scored.sort(key=lambda r: r['score'], reverse=True)
        longs = [r for r in scored if r['long_ok']][:top_k]
        long_syms = {r['symbol'] for r in longs}
        shorts = [r for r in reversed(scored) if r['short_ok'] and r['symbol'] not in long_syms][:top_k]

        return {
            'available': len(scored) >= top_k * 2,
            'as_of': latest_ts,
            'timeframe': timeframe,
            'lookback_bars': lookback_bars,
            'top_k': top_k,
            'universe_size': len(scored),
            'longs': longs,
            'shorts': shorts,
        }

    @classmethod
    def simulate(
        cls,
        universe: dict[str, AssetSeries],
        lookback_bars: int = 14,
        rebalance_bars: int = 7,
        top_k: int = 3,
        gross_leverage: float = 1.0,
        initial_equity: float = 10000.0,
        max_funding_long: float = 0.0008,
        min_funding_short: float = -0.0008,
    ) -> dict:
        """Simulate dollar-neutral long top-K / short bottom-K portfolio with fees & funding."""
        if len(universe) < top_k * 2:
            return {'curve': [], 'periods': [], 'metrics': {}}

        all_ts = sorted({ts for ser in universe.values() for ts in ser.ts})
        # Map (symbol -> {ts: index}) for O(1) lookup
        ts_idx_map = {
            sym: {t: i for i, t in enumerate(ser.ts)}
            for sym, ser in universe.items()
        }

        equity = float(initial_equity)
        curve: list[tuple[object, float]] = []
        periods: list[dict] = []
        prev_weights: dict[str, float] = {}
        total_fees = 0.0
        total_funding = 0.0

        # Step through rebalance dates; enter at t+1 open (zero lookahead)
        i = lookback_bars
        while i + rebalance_bars + 1 < len(all_ts):
            signal_ts = all_ts[i]
            entry_ts = all_ts[i + 1]
            exit_ts = all_ts[i + 1 + rebalance_bars]

            ranked = cls.rank_at_timestamp(
                universe, signal_ts, lookback_bars=lookback_bars,
                max_funding_long=max_funding_long, min_funding_short=min_funding_short,
            )
            # Keep only coins that also have valid entry_ts & exit_ts bars
            tradable = [
                r for r in ranked
                if entry_ts in ts_idx_map[r['symbol']] and exit_ts in ts_idx_map[r['symbol']]
            ]
            longs = [r for r in tradable if r['long_ok']][:top_k]
            long_syms = {r['symbol'] for r in longs}
            shorts = [r for r in reversed(tradable) if r['short_ok'] and r['symbol'] not in long_syms][:top_k]

            if len(longs) < top_k or len(shorts) < top_k:
                i += rebalance_bars
                continue

            # Equal weight per leg: sum(|w|) == gross_leverage, sum(w) == 0 (dollar-neutral)
            leg_weight = (gross_leverage / 2.0) / top_k
            new_weights: dict[str, float] = {}
            for r in longs:
                new_weights[r['symbol']] = +leg_weight
            for r in shorts:
                new_weights[r['symbol']] = -leg_weight

            # Turnover cost on weight changes
            all_syms = set(prev_weights) | set(new_weights)
            turnover = sum(abs(new_weights.get(s, 0.0) - prev_weights.get(s, 0.0)) for s in all_syms)
            fee_pct = turnover * (cls.TAKER_FEE + cls.SLIPPAGE)

            gross_ret = 0.0
            funding_ret = 0.0
            for sym, w in new_weights.items():
                ser = universe[sym]
                e_idx = ts_idx_map[sym][entry_ts]
                x_idx = ts_idx_map[sym][exit_ts]
                entry_p = ser.opens[e_idx]
                exit_p = ser.opens[x_idx]
                if entry_p <= 0:
                    continue
                asset_ret = (exit_p / entry_p) - 1.0
                gross_ret += w * asset_ret
                # Funding: long pays positive funding, short receives positive funding
                f_sum = cls._period_funding_sum(ser, entry_ts, exit_ts)
                funding_ret += -w * f_sum

            net_ret = gross_ret + funding_ret - fee_pct
            fee_usd = equity * fee_pct
            funding_usd = equity * funding_ret
            equity *= (1.0 + net_ret)
            total_fees += fee_usd
            total_funding += funding_usd

            curve.append((exit_ts, equity))
            periods.append({
                'signal_ts': signal_ts.isoformat(),
                'entry_ts': entry_ts.isoformat(),
                'exit_ts': exit_ts.isoformat(),
                'longs': [r['symbol'] for r in longs],
                'shorts': [r['symbol'] for r in shorts],
                'gross_return_pct': round(gross_ret * 100.0, 4),
                'funding_pct': round(funding_ret * 100.0, 4),
                'fee_pct': round(fee_pct * 100.0, 4),
                'net_return_pct': round(net_ret * 100.0, 4),
                'equity': round(equity, 2),
            })
            prev_weights = new_weights
            i += rebalance_bars

        if not periods:
            return {'curve': [], 'periods': [], 'metrics': {}}

        rets = [p['net_return_pct'] / 100.0 for p in periods]
        wins = sum(1 for r in rets if r > 0)
        mean_r = statistics.fmean(rets)
        std_r = statistics.pstdev(rets) if len(rets) > 1 else 0.0
        periods_per_year = 365.0 / max(1, rebalance_bars)
        sharpe = (mean_r / std_r * math.sqrt(periods_per_year)) if std_r > 0 else 0.0

        peak = initial_equity
        max_dd = 0.0
        for _, val in curve:
            peak = max(peak, val)
            if peak > 0:
                max_dd = max(max_dd, (peak - val) / peak * 100.0)

        net_total = (equity / initial_equity - 1.0) * 100.0
        # Compute correlation to BTC if present
        btc_corr = None
        if 'BTC/USDT:USDT' in universe:
            btc = universe['BTC/USDT:USDT']
            btc_map = ts_idx_map['BTC/USDT:USDT']
            btc_rets = []
            port_rets = []
            for p in periods:
                from datetime import datetime
                e_ts = datetime.fromisoformat(p['entry_ts'])
                x_ts = datetime.fromisoformat(p['exit_ts'])
                if e_ts in btc_map and x_ts in btc_map:
                    ep = btc.opens[btc_map[e_ts]]
                    xp = btc.opens[btc_map[x_ts]]
                    if ep > 0:
                        btc_rets.append((xp / ep) - 1.0)
                        port_rets.append(p['net_return_pct'] / 100.0)
            if len(btc_rets) >= 5:
                mb = statistics.fmean(btc_rets)
                mp = statistics.fmean(port_rets)
                sb = statistics.pstdev(btc_rets)
                sp = statistics.pstdev(port_rets)
                if sb > 0 and sp > 0:
                    cov = statistics.fmean((b - mb) * (pr - mp) for b, pr in zip(btc_rets, port_rets))
                    btc_corr = round(cov / (sb * sp), 3)

        metrics = {
            'universe_size': len(universe),
            'lookback_bars': lookback_bars,
            'rebalance_bars': rebalance_bars,
            'top_k': top_k,
            'gross_leverage': gross_leverage,
            'periods': len(periods),
            'net_return_pct': round(net_total, 2),
            'max_drawdown_pct': round(max_dd, 2),
            'sharpe': round(sharpe, 2),
            'win_rate_pct': round(wins / len(periods) * 100.0, 1),
            'fees_paid_usd': round(total_fees, 2),
            'funding_net_usd': round(total_funding, 2),
            'btc_correlation': btc_corr,
            'final_equity': round(equity, 2),
        }
        return {'curve': curve, 'periods': periods, 'metrics': metrics}
