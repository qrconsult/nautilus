"""Empirical historical base-rate statistics for LLM filter & Advisor.

Computes real historical win-rate, median return, MFE, and MAE for similar
market setups (direction + funding regime + optional 24h OI expansion) using
the deepest available history for the instrument in Nautilus DB.
"""

from __future__ import annotations

import bisect
import logging
import statistics
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Count
from django.utils import timezone

from apps.exchanges.models import TradingPair
from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.models import Candle
from apps.market_data.oi_admission import load_admitted_oi
from apps.market_data.quality import closed_candle_cutoff

logger = logging.getLogger(__name__)

TIMEFRAME_HOURS = {'15m': 0.25, '1h': 1.0, '4h': 4.0, '1d': 24.0}
HISTORICAL_FUNDING_LOOKBACK = 5000
HISTORICAL_OI_LOOKBACK = 5000


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return str(value)


def _funding_admission_diagnostics(admission) -> dict:
    return _json_safe({
        'pair_id': admission.pair_id,
        'trusted': admission.trusted,
        'derived_state': admission.derived_state,
        'reasons': list(admission.reasons),
        'reason_counts': dict(admission.reason_counts),
        'raw_rows': admission.raw_rows,
        'trusted_rows': admission.trusted_rows,
        'trusted_events': admission.trusted_events,
        'unique_events': admission.unique_events,
        'duplicates': admission.duplicates,
        'legacy_rows': admission.legacy_rows,
        'missing_observations': admission.missing_observations,
        'error_observations': admission.error_observations,
        'invalid_rows': admission.invalid_rows,
        'future_rows': admission.future_rows,
        'off_grid': admission.off_grid,
        'off_grid_rows': admission.off_grid_rows,
        'stale': admission.stale,
        'status_counts': dict(admission.status_counts),
        'expected_events': admission.expected_events,
        'missing_events': admission.missing_events,
        'coverage_pct': admission.coverage_pct,
        'gap_count': admission.gap_count,
        'gaps': list(admission.gaps),
        'intervals': list(admission.intervals),
        'interval_hours': admission.interval_hours,
        'max_age_hours': admission.max_age_hours,
        'funding_age_hours': admission.funding_age_hours,
        'last_event_timestamp': admission.last_event_timestamp,
        'lookback': admission.lookback,
    })


def _oi_admission_diagnostics(admission) -> dict:
    return _json_safe({
        'pair_id': admission.pair_id,
        'trusted': admission.trusted,
        'derived_state': admission.derived_state,
        'reasons': list(admission.reasons),
        'reason_counts': dict(admission.reason_counts),
        'raw_rows': admission.raw_rows,
        'trusted_rows': admission.trusted_rows,
        'trusted_events': admission.trusted_events,
        'unique_events': admission.unique_events,
        'duplicates': admission.duplicates,
        'legacy_rows': admission.legacy_rows,
        'missing_observations': admission.missing_observations,
        'error_observations': admission.error_observations,
        'invalid_rows': admission.invalid_rows,
        'future_events': admission.future_events,
        'future_collections': admission.future_collections,
        'off_grid': admission.off_grid,
        'off_grid_rows': admission.off_grid_rows,
        'stale': admission.stale,
        'status_counts': dict(admission.status_counts),
        'expected_events': admission.expected_events,
        'missing_events': admission.missing_events,
        'coverage_pct': admission.coverage_pct,
        'gap_count': admission.gap_count,
        'gaps': list(admission.gaps),
        'grid_policy_supplied': admission.grid_policy_supplied,
        'grid_step_hours': admission.grid_step_hours,
        'max_age_hours': admission.max_age_hours,
        'oi_age_hours': admission.oi_age_hours,
        'last_event_timestamp': admission.last_event_timestamp,
        'lookback': admission.lookback,
        'manual_research_only': admission.manual_research_only,
        'continuous_oi_claimed': admission.continuous_oi_claimed,
    })


def _early_unavailable() -> dict:
    return {
        'available': False,
        'sample_size': 0,
        'summary_line': '',
        'funding_state': 'NOT_EVALUATED',
        'funding_reasons': [],
        'funding_trusted': False,
        'funding_diagnostics': {},
        'oi_state': 'NOT_EVALUATED',
        'oi_reasons': [],
        'oi_trusted': False,
        'oi_diagnostics': {
            'manual_research_only': True,
            'continuous_oi_claimed': False,
        },
    }


def _classify_funding(rate_pct: float | None) -> tuple[str, float | None, float | None]:
    """Return (bucket_name, min_rate_decimal, max_rate_decimal)."""
    if rate_pct is None:
        return 'any', None, None
    if rate_pct >= 0.03:
        return 'high_positive (>=+0.03%)', 0.0003, None
    if rate_pct <= -0.02:
        return 'high_negative (<=-0.02%)', None, -0.0002
    if rate_pct >= 0.01:
        return 'mild_positive (+0.01%..+0.03%)', 0.0001, 0.0003
    if rate_pct <= -0.01:
        return 'mild_negative (-0.02%..-0.01%)', -0.0002, -0.0001
    return 'neutral (-0.01%..+0.01%)', -0.0001, 0.0001


def _classify_oi_delta(oi_delta_pct: float | None) -> tuple[str, float | None, float | None]:
    if oi_delta_pct is None:
        return 'any', None, None
    if oi_delta_pct >= 3.0:
        return 'expanding (>=+3%)', 3.0, None
    if oi_delta_pct <= -3.0:
        return 'contracting (<=-3%)', None, -3.0
    return 'flat (-3%..+3%)', -3.0, 3.0


class HistoricalStatsService:
    """Computes empirical base rates from stored candles, funding, and OI history."""

    MIN_SAMPLE_SIZE = 5

    @classmethod
    def _resolve_deepest_pair(cls, symbol_or_pair, timeframe: str = '1h') -> TradingPair | None:
        """Pick the TradingPair with the most historical candles for this symbol."""
        symbol = symbol_or_pair.symbol if isinstance(symbol_or_pair, TradingPair) else str(symbol_or_pair or '').strip()
        if not symbol:
            return None
        base = symbol.split('/')[0].upper()

        candidates = (
            TradingPair.objects
            .filter(symbol=symbol)
            .annotate(candle_count=Count('candles'))
            .order_by('-candle_count', 'id')
        )
        best = candidates.first()
        if best and best.candle_count > 0:
            return best

        # Fallback: match by base_asset (e.g. live pair symbol differs slightly from research pair)
        by_base = (
            TradingPair.objects
            .filter(base_asset__iexact=base)
            .annotate(candle_count=Count('candles'))
            .order_by('-candle_count', 'id')
            .first()
        )
        if by_base and by_base.candle_count > 0:
            return by_base
        return symbol_or_pair if isinstance(symbol_or_pair, TradingPair) else best

    @classmethod
    def compute_setup_base_rates(
        cls,
        symbol_or_pair,
        action: str,
        funding_rate_pct: float | None = None,
        oi_change_24h_pct: float | None = None,
        timeframe: str = '1h',
        horizon_hours: int = 24,
        now: datetime | None = None,
    ) -> dict:
        side_str = str(action or '').upper()
        if side_str not in ('LONG', 'SHORT'):
            return _early_unavailable()

        pair = cls._resolve_deepest_pair(symbol_or_pair, timeframe=timeframe)
        if not pair:
            return _early_unavailable()

        eval_time = now if now is not None else timezone.now()
        if isinstance(eval_time, datetime) and eval_time.tzinfo is not None:
            eval_time = eval_time.astimezone(dt_timezone.utc)
        candles = list(
            Candle.objects.filter(
                pair=pair,
                timeframe=timeframe,
                timestamp__lte=closed_candle_cutoff(timeframe, now=eval_time),
            ).order_by('timestamp').values_list('timestamp', 'open', 'high', 'low', 'close')
        )
        tf_h = TIMEFRAME_HOURS.get(timeframe, 1.0)
        horizon_bars = max(1, int(round(horizon_hours / tf_h)))
        if len(candles) < horizon_bars + 20:
            return _early_unavailable()

        funding_state = 'UNAVAILABLE'
        funding_reasons = ['READ_UNAVAILABLE']
        funding_trusted = False
        funding_diagnostics = {
            'pair_id': getattr(pair, 'pk', None),
            'trusted': False,
            'derived_state': 'UNAVAILABLE',
            'reasons': ['READ_UNAVAILABLE'],
            'reason_counts': {'READ_UNAVAILABLE': 1},
        }
        funding_ts = []
        funding_vals = []
        try:
            funding_admission = load_admitted_funding(
                pair,
                lookback=HISTORICAL_FUNDING_LOOKBACK,
                evaluation_time=eval_time,
            )
        except Exception as exc:
            logger.warning(
                "Historical funding admission failed for %s: %s",
                getattr(pair, 'symbol', pair), exc,
            )
        else:
            funding_state = funding_admission.derived_state
            funding_reasons = list(funding_admission.reasons)
            funding_trusted = bool(funding_admission.trusted)
            funding_diagnostics = _funding_admission_diagnostics(funding_admission)
            if funding_trusted:
                funding_ts = [point.event_timestamp for point in funding_admission.points]
                funding_vals = [float(point.rate) for point in funding_admission.points]

        oi_state = 'UNAVAILABLE'
        oi_reasons = ['READ_UNAVAILABLE']
        oi_trusted = False
        oi_diagnostics = {
            'pair_id': getattr(pair, 'pk', None),
            'trusted': False,
            'derived_state': 'UNAVAILABLE',
            'reasons': ['READ_UNAVAILABLE'],
            'reason_counts': {'READ_UNAVAILABLE': 1},
            'manual_research_only': True,
            'continuous_oi_claimed': False,
        }
        oi_ts = []
        oi_vals = []
        try:
            oi_admission = load_admitted_oi(
                pair,
                lookback=HISTORICAL_OI_LOOKBACK,
                evaluation_time=eval_time,
            )
        except Exception as exc:
            logger.warning(
                "Historical OI admission failed for %s: %s",
                getattr(pair, 'symbol', pair), exc,
            )
        else:
            oi_state = oi_admission.derived_state
            oi_reasons = list(oi_admission.reasons)
            oi_trusted = bool(oi_admission.trusted)
            oi_diagnostics = _oi_admission_diagnostics(oi_admission)
            if oi_trusted:
                for point in oi_admission.points:
                    raw = (
                        point.open_interest_usd
                        if point.open_interest_usd is not None
                        else point.open_interest
                    )
                    if raw is None:
                        continue
                    val = float(raw)
                    if val > 0:
                        oi_ts.append(point.event_timestamp)
                        oi_vals.append(val)

        f_label, f_min, f_max = _classify_funding(funding_rate_pct)
        oi_label, oi_min, oi_max = _classify_oi_delta(oi_change_24h_pct)
        use_funding = (f_min is not None or f_max is not None) and bool(funding_ts)
        use_oi = (oi_min is not None or oi_max is not None) and bool(oi_ts)

        side = 1 if side_str == 'LONG' else -1
        tf_delta = timedelta(hours=tf_h)

        def _collect(require_oi: bool) -> list[tuple[float, float, float]]:
            events: list[tuple[float, float, float]] = []
            next_allowed_i = 0
            limit_i = len(candles) - horizon_bars - 1
            for i in range(limit_i):
                if i < next_allowed_i:
                    continue
                bar_ts = candles[i][0]
                close_ts = bar_ts + tf_delta

                if use_funding:
                    f_idx = bisect.bisect_right(funding_ts, close_ts) - 1
                    if f_idx < 0:
                        continue
                    rate = funding_vals[f_idx]
                    if f_min is not None and rate < f_min:
                        continue
                    if f_max is not None and rate > f_max:
                        continue

                if require_oi and use_oi:
                    c_idx = bisect.bisect_right(oi_ts, close_ts) - 1
                    if c_idx < 0 or (close_ts - oi_ts[c_idx]).total_seconds() > 6 * 3600:
                        continue
                    p_target = oi_ts[c_idx] - timedelta(hours=24)
                    p_idx = bisect.bisect_right(oi_ts, p_target) - 1
                    if p_idx < 0 or abs((p_target - oi_ts[p_idx]).total_seconds()) > 6 * 3600:
                        continue
                    oi_delta = (oi_vals[c_idx] - oi_vals[p_idx]) / oi_vals[p_idx] * 100.0
                    if oi_min is not None and oi_delta < oi_min:
                        continue
                    if oi_max is not None and oi_delta > oi_max:
                        continue

                # Entry on next bar open (strictly no lookahead)
                entry = float(candles[i + 1][1])
                if entry <= 0:
                    continue
                future = candles[i + 1:i + 1 + horizon_bars]
                end_close = float(future[-1][4])
                highs = [float(b[2]) for b in future]
                lows = [float(b[3]) for b in future]

                ret_pct = (end_close - entry) / entry * 100.0 * side
                if side == 1:
                    mfe_pct = (max(highs) - entry) / entry * 100.0
                    mae_pct = (min(lows) - entry) / entry * 100.0
                else:
                    mfe_pct = (entry - min(lows)) / entry * 100.0
                    mae_pct = (entry - max(highs)) / entry * 100.0

                events.append((ret_pct, mfe_pct, mae_pct))
                next_allowed_i = i + horizon_bars
            return events

        # Try funding + OI first; if too few samples, fall back to funding-only bucket.
        used_oi_filter = use_oi
        events = _collect(require_oi=use_oi)
        if use_oi and len(events) < cls.MIN_SAMPLE_SIZE:
            fallback_events = _collect(require_oi=False)
            if len(fallback_events) >= cls.MIN_SAMPLE_SIZE:
                events = fallback_events
                used_oi_filter = False

        if len(events) < cls.MIN_SAMPLE_SIZE:
            return {
                'available': False,
                'symbol': pair.symbol,
                'sample_size': len(events),
                'summary_line': '',
                'funding_state': funding_state,
                'funding_reasons': funding_reasons,
                'funding_trusted': funding_trusted,
                'funding_diagnostics': funding_diagnostics,
                'oi_state': oi_state,
                'oi_reasons': oi_reasons,
                'oi_trusted': oi_trusted,
                'oi_diagnostics': oi_diagnostics,
            }

        rets = [e[0] for e in events]
        mfes = [e[1] for e in events]
        maes = [e[2] for e in events]
        wins = sum(1 for r in rets if r > 0)
        win_rate = wins / len(rets) * 100.0
        med_ret = statistics.median(rets)
        avg_ret = statistics.fmean(rets)
        med_mfe = statistics.median(mfes)
        med_mae = statistics.median(maes)

        start_str = candles[0][0].strftime('%Y-%m')
        end_str = candles[-1][0].strftime('%Y-%m')
        cond_parts = [f"funding {f_label}"] if use_funding else ["все бары"]
        if used_oi_filter:
            cond_parts.append(f"OI 24ч {oi_label}")
        cond_text = ", ".join(cond_parts)

        summary_line = (
            f"Историческая статистика ({pair.symbol}, {start_str}..{end_str}, "
            f"{side_str} при {cond_text}, N={len(events)} независимых сетапов): "
            f"win-rate за {horizon_hours}ч = {win_rate:.1f}%, "
            f"медиана = {med_ret:+.2f}% (среднее {avg_ret:+.2f}%), "
            f"медианный MFE = {med_mfe:+.2f}%, MAE = {med_mae:+.2f}%."
        )

        return {
            'available': True,
            'symbol': pair.symbol,
            'timeframe': timeframe,
            'horizon_hours': horizon_hours,
            'action': side_str,
            'data_start': start_str,
            'data_end': end_str,
            'total_bars': len(candles),
            'sample_size': len(events),
            'funding_bucket': f_label if use_funding else 'any',
            'funding_trusted': funding_trusted,
            'funding_state': funding_state,
            'funding_reasons': funding_reasons,
            'funding_diagnostics': funding_diagnostics,
            'oi_state': oi_state,
            'oi_reasons': oi_reasons,
            'oi_trusted': oi_trusted,
            'oi_diagnostics': oi_diagnostics,
            'oi_bucket': oi_label if used_oi_filter else 'any',
            'win_rate_pct': round(win_rate, 2),
            'median_return_pct': round(med_ret, 3),
            'avg_return_pct': round(avg_ret, 3),
            'median_mfe_pct': round(med_mfe, 3),
            'median_mae_pct': round(med_mae, 3),
            'summary_line': summary_line,
        }
