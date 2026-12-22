from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from math import isfinite
from typing import Iterable

from django.db.models import Q
from django.utils import timezone

from apps.execution.models import Position, TradeProposal
from apps.market_data.quality import (
    _active_cache,
    evaluation_cache,
    fetch_closed_candles_tuples,
)
from apps.strategies.backtest import TIMEFRAME_MINUTES

HORIZON_HOURS = {
    '15m': 24,
    '1h': 48,
    '4h': 96,
    '12h': 144,
    '1d': 240,
}
DEFAULT_HORIZON_HOURS = 72
NO_DATA_AGE_THRESHOLD = timedelta(hours=6)
MARKET_ENTRY_MAX_DEV = 0.005
BREAKEVEN_R_THRESHOLD = 0.25

FINAL_OUTCOME_STATUSES = frozenset({
    'TP_HIT',
    'SL_HIT',
    'TRAILING_PROFIT',
    'BREAKEVEN',
    'TIME_EXIT_WIN',
    'TIME_EXIT_LOSS',
})

_DISQUALIFYING_ERROR_MARKERS = (
    'stop-loss',
    'стоп пробит',
    'цель take-profit уже достигнута',
    'цель уже достигнута',
    '75%+',
)

_OUTCOME_UPDATE_FIELDS = [
    'outcome_status',
    'outcome_mode',
    'outcome_is_final',
    'outcome_pnl_usd',
    'outcome_pnl_pct',
    'outcome_r',
    'outcome_exit_price',
    'outcome_mfe_r',
    'outcome_mae_r',
    'outcome_bars_checked',
    'outcome_evaluated_at',
    'outcome_failure_reason',
]


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, dt_timezone.utc)
    return dt


def _dec4(val: float | None) -> Decimal | None:
    if val is None:
        return None
    return Decimal(f"{val:.4f}")


def _dec8(val: float | None) -> Decimal | None:
    if val is None:
        return None
    return Decimal(f"{val:.8f}")


class SignalOutcomeEvaluator:
    """Conservative post-mortem evaluator for archived and live TradeProposals."""

    TAKER_FEE = 0.0005
    SLIPPAGE = 0.0005

    @classmethod
    def evaluate_proposal(
        cls,
        proposal: TradeProposal,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> TradeProposal:
        """Evaluate a single TradeProposal and persist outcome fields to the DB."""
        if proposal.outcome_is_final and not force:
            return proposal

        eval_now = _aware(now or timezone.now())
        cache_ctx = nullcontext() if _active_cache() is not None else evaluation_cache()

        with cache_ctx:
            if proposal.status == 'FAILED':
                cls._apply_result(
                    proposal,
                    status='',
                    mode='',
                    is_final=True,
                    evaluated_at=eval_now,
                )
                return proposal

            if proposal.status == 'CONFIRMED':
                if cls._evaluate_confirmed(proposal, eval_now):
                    return proposal

            cls._evaluate_simulated(proposal, eval_now)
            return proposal

    @classmethod
    def evaluate_account(
        cls,
        account,
        *,
        limit: int | None = None,
        force_all: bool = False,
        include_no_data: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """Batch-evaluate non-final proposals for an account inside a shared candle cache.

        По умолчанию оцениваются все незавершённые записи. Ограничение по
        количеству оставляло бы старые сигналы без исхода навсегда.
        """
        eval_now = _aware(now or timezone.now())
        qs = (
            TradeProposal.objects.filter(account=account)
            .exclude(status='PENDING')
            .select_related('pair', 'position')
            .order_by('-created_at')
        )
        if not force_all:
            if include_no_data:
                qs = qs.filter(Q(outcome_is_final=False) | Q(outcome_status='NO_DATA'))
            else:
                qs = qs.filter(outcome_is_final=False)

        proposals = list(qs if limit is None else qs[:limit])
        checked = 0
        finalized = 0
        statuses: dict[str, int] = {}

        with evaluation_cache():
            for prop in proposals:
                should_force = force_all or (include_no_data and prop.outcome_status == 'NO_DATA')
                cls.evaluate_proposal(prop, now=eval_now, force=should_force)
                checked += 1
                if prop.outcome_is_final:
                    finalized += 1
                key = prop.outcome_status or 'NONE'
                statuses[key] = statuses.get(key, 0) + 1

        return {
            'checked': checked,
            'finalized': finalized,
            'statuses': statuses,
        }

    @classmethod
    def summarize(cls, proposals: Iterable[TradeProposal]) -> dict:
        """Aggregate strict KPIs over finalized proposals in FINAL_OUTCOME_STATUSES."""
        items = list(proposals)
        tracking_count = 0
        not_filled_count = 0
        no_data_count = 0
        rejected_risk_count = 0
        exec_error_count = 0
        duplicate_count = 0
        finalized: list[TradeProposal] = []

        for p in items:
            reason = getattr(p, 'outcome_failure_reason', '') or ''
            if reason == 'DUPLICATE':
                # Дубль карточки — не сигнал: он не должен попадать ни в
                # PnL, ни в винрейт, ни в «Не состоялось».
                duplicate_count += 1
                continue
            if reason == 'INVALID_RISK':
                rejected_risk_count += 1
            elif reason == 'EXEC_ERROR':
                exec_error_count += 1
            st = p.outcome_status or ''
            if st in ('TRACKING', 'LIVE_POSITION'):
                tracking_count += 1
            elif st == 'NOT_FILLED':
                # Отклонённые риском и ошибки исполнения показываются в
                # отдельных счётчиках и не дублируются в «Не состоялось».
                if reason not in ('INVALID_RISK', 'EXEC_ERROR'):
                    not_filled_count += 1
            elif st == 'NO_DATA':
                no_data_count += 1
            elif p.outcome_is_final and st in FINAL_OUTCOME_STATUSES and p.outcome_pnl_usd is not None:
                finalized.append(p)

        overall = cls._aggregate_bucket(finalized)
        by_strat_buckets: dict[str, list[TradeProposal]] = {}
        for p in finalized:
            sig = p.signal if isinstance(p.signal, dict) else {}
            strat = str(sig.get('strategy') or 'unknown')
            by_strat_buckets.setdefault(strat, []).append(p)

        by_strategy = {}
        for strat, bucket in by_strat_buckets.items():
            agg = cls._aggregate_bucket(bucket)
            by_strategy[strat] = {
                'strategy': strat,
                'count': agg['evaluated_count'],
                'wins': agg['wins_count'],
                'losses': agg['losses_count'],
                'breakeven': agg['breakeven_count'],
                'win_rate_pct': agg['win_rate_pct'],
                'avg_r': agg['avg_r'],
                'total_pnl_usd': agg['total_pnl_usd'],
                'profit_factor': agg['profit_factor'],
                'profit_factor_label': agg['profit_factor_label'],
            }

        return {
            'total_archived': len(items),
            'evaluated_count': overall['evaluated_count'],
            'wins_count': overall['wins_count'],
            'losses_count': overall['losses_count'],
            'breakeven_count': overall['breakeven_count'],
            'tracking_count': tracking_count,
            'not_filled_count': not_filled_count,
            'no_data_count': no_data_count,
            'rejected_risk_count': rejected_risk_count,
            'exec_error_count': exec_error_count,
            'duplicate_count': duplicate_count,
            'win_rate_pct': overall['win_rate_pct'],
            'avg_r': overall['avg_r'],
            'total_pnl_usd': overall['total_pnl_usd'],
            'profit_factor': overall['profit_factor'],
            'profit_factor_label': overall['profit_factor_label'],
            'by_strategy': by_strategy,
        }

    @classmethod
    def _aggregate_bucket(cls, finalized: list[TradeProposal]) -> dict:
        wins = 0
        losses = 0
        breakeven = 0
        total_pnl = 0.0
        gross_profit = 0.0
        gross_loss = 0.0
        r_values: list[float] = []

        for p in finalized:
            pnl = float(p.outcome_pnl_usd)
            total_pnl += pnl
            if pnl > 0:
                gross_profit += pnl
            elif pnl < 0:
                gross_loss += abs(pnl)

            if p.outcome_r is not None:
                r_values.append(float(p.outcome_r))

            if p.outcome_status == 'BREAKEVEN':
                breakeven += 1
            elif pnl > 0:
                wins += 1
            else:
                losses += 1

        decisive = wins + losses
        win_rate_pct = round(wins / decisive * 100.0, 1) if decisive > 0 else None
        avg_r = round(sum(r_values) / len(r_values), 2) if r_values else None
        raw_profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
        profit_factor = round(raw_profit_factor, 2) if raw_profit_factor is not None else None

        return {
            'evaluated_count': len(finalized),
            'wins_count': wins,
            'losses_count': losses,
            'breakeven_count': breakeven,
            'win_rate_pct': win_rate_pct,
            'avg_r': avg_r,
            'total_pnl_usd': round(total_pnl, 2),
            'profit_factor': profit_factor,
            # «0,00» читается как «убытков нет», хотя это может быть 0,003.
            # Подпись считается по неокруглённому значению.
            'profit_factor_label': (
                None if raw_profit_factor is None
                else ('< 0,01' if 0 < raw_profit_factor < 0.01
                      else f'{raw_profit_factor:.2f}'.replace('.', ','))
            ),
        }

    @classmethod
    def _evaluate_confirmed(cls, proposal: TradeProposal, eval_now: datetime) -> bool:
        pos = proposal.position
        linked_newly = False
        if pos is None:
            ref_dt = _aware(proposal.decided_at or proposal.created_at)
            if ref_dt is not None:
                window = timedelta(minutes=2)
                candidates = list(
                    Position.objects.filter(
                        account=proposal.account,
                        pair=proposal.pair,
                        side=proposal.side,
                        mode__in=('MANUAL', proposal.mode),
                        opened_at__gte=ref_dt - window,
                        opened_at__lte=ref_dt + window,
                    )
                )
                if candidates:
                    pos = min(
                        candidates,
                        key=lambda c: abs((_aware(c.opened_at) - ref_dt).total_seconds()),
                    )
                    proposal.position = pos
                    linked_newly = True

        if pos is None:
            return False

        entry = float(pos.entry_price or proposal.entry_price or 0)
        init_stop = float(
            pos.initial_stop_price or pos.stop_loss_price or proposal.stop_loss_price or 0
        )
        size_base = float(pos.size or 0)
        notional = entry * size_base if (entry > 0 and size_base > 0) else float(proposal.size_usd or 0)
        risk_usd = (
            notional * abs(entry - init_stop) / entry
            if (entry > 0 and init_stop > 0 and notional > 0 and entry != init_stop)
            else 0.0
        )

        extra_fields = ['position'] if linked_newly else None

        if pos.status == 'OPEN':
            pnl = float(pos.unrealized_pnl or 0)
            pnl_pct = (pnl / notional * 100.0) if notional > 0 else 0.0
            r_val = (pnl / risk_usd) if risk_usd > 0 else None
            cls._apply_result(
                proposal,
                status='LIVE_POSITION',
                mode='ACTUAL',
                is_final=False,
                pnl_usd=pnl,
                pnl_pct=pnl_pct,
                r_val=r_val,
                evaluated_at=eval_now,
                extra_fields=extra_fields,
            )
            return True

        realized = float(pos.realized_pnl or 0)
        exit_px = float(pos.exit_price) if pos.exit_price is not None else None
        pnl_pct = (realized / notional * 100.0) if notional > 0 else 0.0
        r_val = (realized / risk_usd) if risk_usd > 0 else None
        closed_status = cls._classify_closed_position(pos, entry, init_stop, exit_px, realized, r_val)

        cls._apply_result(
            proposal,
            status=closed_status,
            mode='ACTUAL',
            is_final=True,
            pnl_usd=realized,
            pnl_pct=pnl_pct,
            r_val=r_val,
            exit_price=exit_px,
            evaluated_at=eval_now,
            extra_fields=extra_fields,
        )
        return True

    @classmethod
    def _classify_closed_position(
        cls,
        pos: Position,
        entry: float,
        init_stop: float,
        exit_px: float | None,
        realized: float,
        r_val: float | None,
    ) -> str:
        is_long = pos.side == 'LONG'
        tp = float(pos.take_profit_price) if pos.take_profit_price else 0.0
        cur_stop = float(pos.stop_loss_price) if pos.stop_loss_price else 0.0

        if tp > 0 and exit_px is not None and realized > 0:
            tp_hit = (exit_px >= tp * 0.999) if is_long else (exit_px <= tp * 1.001)
            if tp_hit:
                return 'TP_HIT'

        if init_stop > 0 and exit_px is not None and realized <= 0:
            sl_hit = (exit_px <= init_stop * 1.001) if is_long else (exit_px >= init_stop * 0.999)
            if sl_hit:
                return 'SL_HIT'

        stop_moved_to_be = False
        if entry > 0 and init_stop > 0 and cur_stop > 0 and abs(entry - init_stop) > 1e-12:
            moved_toward_entry = (
                (cur_stop > init_stop + 1e-12) if is_long else (cur_stop < init_stop - 1e-12)
            )
            near_or_past_entry = (
                abs(cur_stop - entry) <= BREAKEVEN_R_THRESHOLD * abs(entry - init_stop)
                or ((cur_stop >= entry) if is_long else (cur_stop <= entry))
            )
            stop_moved_to_be = moved_toward_entry and near_or_past_entry

        if stop_moved_to_be and r_val is not None and abs(r_val) < BREAKEVEN_R_THRESHOLD:
            return 'BREAKEVEN'

        if realized > 0:
            if cur_stop > 0 and init_stop > 0 and abs(cur_stop - init_stop) > 1e-12:
                stop_in_profit = (cur_stop >= entry) if is_long else (cur_stop <= entry)
                if stop_in_profit:
                    return 'TRAILING_PROFIT'
            return 'TIME_EXIT_WIN'

        if r_val is not None and r_val <= -0.8:
            return 'SL_HIT'
        return 'TIME_EXIT_LOSS'

    @classmethod
    def _evaluate_simulated(cls, proposal: TradeProposal, eval_now: datetime) -> None:
        entry = float(proposal.entry_price or 0)
        stop = float(proposal.stop_loss_price or 0)
        size_usd = float(proposal.size_usd or 0)
        tp = float(proposal.take_profit_price) if proposal.take_profit_price is not None else None
        if tp is not None and tp <= 0:
            tp = None

        is_long = proposal.side == 'LONG'
        invalid_risk = (
            entry <= 0
            or stop <= 0
            or size_usd <= 0
            or abs(entry - stop) <= 1e-12
            or (is_long and stop >= entry)
            or (not is_long and stop <= entry)
        )
        has_exec_error = cls._has_disqualifying_error(proposal.execution_error)
        if invalid_risk or has_exec_error:
            cls._apply_result(
                proposal,
                status='NOT_FILLED',
                mode='SIMULATED',
                is_final=True,
                pnl_usd=0.0,
                pnl_pct=0.0,
                r_val=0.0,
                evaluated_at=eval_now,
                failure_reason='INVALID_RISK' if invalid_risk else 'EXEC_ERROR',
            )
            return

        sig = proposal.signal if isinstance(proposal.signal, dict) else {}
        sig_tf = str(sig.get('timeframe') or '1h')
        horizon_hours = HORIZON_HOURS.get(sig_tf, DEFAULT_HORIZON_HOURS)
        created_at = _aware(proposal.created_at)
        expires_at = _aware(proposal.expires_at)
        horizon_end = created_at + timedelta(hours=horizon_hours)

        bars, tf_delta = cls._load_simulation_bars(
            proposal.pair, created_at, expires_at, horizon_end, eval_now,
        )
        sim_bars = [b for b in bars if _aware(b[0]) < horizon_end]
        entry_bars = [
            (idx, b)
            for idx, b in enumerate(sim_bars)
            if _aware(b[0]) + tf_delta > created_at and _aware(b[0]) <= expires_at
        ]

        if not entry_bars:
            has_post_expiry_bars = any(_aware(b[0]) + tf_delta >= expires_at for b in bars)
            if eval_now - created_at <= NO_DATA_AGE_THRESHOLD or not has_post_expiry_bars:
                cls._apply_result(
                    proposal,
                    status='TRACKING',
                    mode='SIMULATED',
                    is_final=False,
                    evaluated_at=eval_now,
                )
            else:
                cls._apply_result(
                    proposal,
                    status='NO_DATA',
                    mode='SIMULATED',
                    is_final=True,
                    evaluated_at=eval_now,
                )
            return

        first_bar = entry_bars[0][1]
        first_open = float(first_bar[1])
        entry_type = cls._classify_entry_type(proposal, entry_bars)
        is_market = entry_type == 'MARKET'
        market_fill = cls._market_fill(first_open, is_long) if is_market else None

        # Для MARKET проверяем и сырое открытие, и fill со slippage: проверка
        # только по fill fail-open, когда открытие уже за стопом, но slippage
        # поднимает fill обратно выше стопа (например open=94.97 при stop=95).
        gap_prices = (first_open, market_fill) if is_market else (first_open,)
        gap_beyond_sl = any((p <= stop) for p in gap_prices) if is_long else any((p >= stop) for p in gap_prices)
        gap_beyond_tp = tp is not None and (
            any((p >= tp) for p in gap_prices) if is_long else any((p <= tp) for p in gap_prices)
        )
        if gap_beyond_sl or gap_beyond_tp:
            cls._apply_result(
                proposal,
                status='NOT_FILLED',
                mode='SIMULATED',
                is_final=True,
                pnl_usd=0.0,
                pnl_pct=0.0,
                r_val=0.0,
                bars_checked=1,
                evaluated_at=eval_now,
                failure_reason='GAP',
            )
            return

        if is_market:
            # Slippage применяется один раз внутри _simulate_post_entry; та же цена
            # передаётся как эффективный entry для риска, R, MFE/MAE и трейлинга.
            raw_fill = first_open
            fill_pos = entry_bars[0][0]
            effective_entry = market_fill
        else:
            raw_fill, fill_pos = cls._find_entry_fill(entry_bars, entry, is_long)
            if raw_fill is None or fill_pos is None:
                reached_expiry = eval_now > expires_at
                cls._apply_result(
                    proposal,
                    status='NOT_FILLED' if reached_expiry else 'TRACKING',
                    mode='SIMULATED',
                    is_final=reached_expiry,
                    pnl_usd=0.0 if reached_expiry else None,
                    pnl_pct=0.0 if reached_expiry else None,
                    r_val=0.0 if reached_expiry else None,
                    bars_checked=len(entry_bars),
                    evaluated_at=eval_now,
                    failure_reason='PRICE_NOT_REACHED' if reached_expiry else '',
                )
                return
            effective_entry = entry

        cls._simulate_post_entry(
            proposal=proposal,
            sim_bars=sim_bars,
            fill_pos=fill_pos,
            raw_fill=raw_fill,
            entry=effective_entry,
            stop=stop,
            tp=tp,
            size_usd=size_usd,
            is_long=is_long,
            sig=sig,
            horizon_end=horizon_end,
            eval_now=eval_now,
            tf_delta=tf_delta,
        )

    @classmethod
    def _has_disqualifying_error(cls, error_text: str) -> bool:
        if not error_text:
            return False
        low = error_text.lower()
        return any(marker in low for marker in _DISQUALIFYING_ERROR_MARKERS)

    @classmethod
    def _exit_metrics(cls, raw_exit, fill_price, size_usd, risk_usd, is_long, *, fee_on_turnover=False):
        exit_px = raw_exit * (1.0 - cls.SLIPPAGE if is_long else 1.0 + cls.SLIPPAGE)
        qty = size_usd / fill_price
        gross = (exit_px - fill_price) * qty if is_long else (fill_price - exit_px) * qty
        # Existing proposal outcomes use two fees on the initial notional.
        turnover = size_usd + qty * exit_px if fee_on_turnover else size_usd * 2.0
        net_pnl = gross - turnover * cls.TAKER_FEE
        return exit_px, net_pnl, (net_pnl / size_usd) * 100.0, net_pnl / risk_usd

    @classmethod
    def simulate_idea(cls, signal, start, delta, candles, now):
        """Closed fine bars from a fixed MARKET open. Return net R or exclusion state."""
        long = signal['action'] == 'LONG'
        direction = 1 if long else -1
        entry, stop = float(signal['entry_price']), float(signal['stop_loss'])
        target = float(signal['take_profit']) if signal.get('take_profit') is not None else None
        params = signal['params']
        step = signal.get('step_r') if signal.get('source') == 'studio' else params.get('step_r')
        period = timedelta(minutes=TIMEFRAME_MINUTES[signal['timeframe']]) // delta
        count = params['max_hold_bars'] * period
        best_r = 0.0
        for i in range(count):
            stamp = start + i * delta
            if stamp + delta > now:
                return 'pending'
            bar = candles.get(stamp)
            if bar is None:
                return 'missing'
            op, high, low, close = bar
            if not (0 < low <= min(op, close) <= max(op, close) <= high and isfinite(high)):
                return 'missing'
            if i == 0:
                fill = cls._market_fill(op, long)
                risk = direction * (fill - stop)
                if (abs(op - entry) / entry > MARKET_ENTRY_MAX_DEV or risk <= 0
                        or direction * (op - stop) <= 0
                        or target is not None and direction * (target - fill) <= 0):
                    return 'unfilled'
            # Stop wins ambiguous bars; adverse gaps execute at the open.
            stop_hit = low <= stop if long else high >= stop
            if stop_hit:
                raw_exit = min(op, stop) if long else max(op, stop)
            elif target is not None and (high >= target if long else low <= target):
                raw_exit = target
            elif i + 1 == count:
                raw_exit = close
            else:
                if step:
                    best_r = max(best_r, direction * ((high if long else low) - fill) / risk)
                    if (i + 1) % period == 0 and best_r >= step:
                        stop = fill + direction * (int(best_r // step) - 1) * step * risk
                continue
            return cls._exit_metrics(raw_exit, fill, 1.0, risk / fill, long, fee_on_turnover=True)[3]

    @classmethod
    def _market_fill(cls, open_price: float, is_long: bool) -> float:
        """Цена рыночного входа: открытие следующей свечи со slippage в сторону сделки."""
        return open_price * (1.0 + cls.SLIPPAGE if is_long else 1.0 - cls.SLIPPAGE)

    @classmethod
    def _classify_entry_type(cls, proposal: TradeProposal, entry_bars: list) -> str:
        """Тип входа: поле БД → signal → эвристика по первой entry-свече."""
        explicit = str(getattr(proposal, 'outcome_entry_type', '') or '').strip().upper()
        if explicit in ('MARKET', 'LIMIT'):
            return explicit

        sig = proposal.signal if isinstance(proposal.signal, dict) else {}
        from_signal = str(sig.get('entry_type') or '').strip().upper()
        if from_signal in ('MARKET', 'LIMIT'):
            return from_signal

        if not entry_bars:
            return 'MARKET'

        first = entry_bars[0]
        is_indexed = (
            isinstance(first, tuple)
            and len(first) == 2
            and isinstance(first[0], int)
            and isinstance(first[1], tuple)
        )
        bar = first[1] if is_indexed else first
        try:
            open_price = float(bar[1])
            entry_price = float(proposal.entry_price or 0)
        except (TypeError, ValueError, IndexError):
            return 'MARKET'
        if entry_price > 0 and abs(open_price - entry_price) / entry_price <= MARKET_ENTRY_MAX_DEV:
            return 'MARKET'
        return 'LIMIT'

    @classmethod
    def _load_simulation_bars(
        cls,
        pair,
        created_at: datetime,
        expires_at: datetime,
        horizon_end: datetime,
        eval_now: datetime,
    ) -> tuple[list[tuple], timedelta]:
        win_end = min(expires_at, horizon_end)
        target_end = min(eval_now, horizon_end) - timedelta(hours=2)

        tf15_delta = timedelta(minutes=TIMEFRAME_MINUTES['15m'])
        raw_15m = fetch_closed_candles_tuples(pair, '15m', lookback=1000, cutoff=eval_now)
        bars_15m = [b for b in raw_15m if _aware(b[0]) + tf15_delta <= eval_now]
        has_15m = any(
            _aware(b[0]) + tf15_delta > created_at and _aware(b[0]) <= win_end
            for b in bars_15m
        )
        sim_15m = [b for b in bars_15m if _aware(b[0]) < horizon_end]
        last_15m_close = (_aware(sim_15m[-1][0]) + tf15_delta) if (has_15m and sim_15m) else None
        if has_15m and last_15m_close is not None and last_15m_close >= target_end:
            return bars_15m, tf15_delta

        tf1h_delta = timedelta(minutes=TIMEFRAME_MINUTES['1h'])
        raw_1h = fetch_closed_candles_tuples(pair, '1h', lookback=1000, cutoff=eval_now)
        bars_1h = [b for b in raw_1h if _aware(b[0]) + tf1h_delta <= eval_now]
        if has_15m and last_15m_close is not None:
            has_1h = any(
                _aware(b[0]) + tf1h_delta > created_at and _aware(b[0]) <= win_end
                for b in bars_1h
            )
            sim_1h = [b for b in bars_1h if _aware(b[0]) < horizon_end]
            last_1h_close = (_aware(sim_1h[-1][0]) + tf1h_delta) if (has_1h and sim_1h) else None
            if last_1h_close is not None and last_1h_close > last_15m_close:
                return bars_1h, tf1h_delta
            return bars_15m, tf15_delta

        return bars_1h, tf1h_delta

    @classmethod
    def _find_entry_fill(
        cls,
        entry_bars: list[tuple[int, tuple]],
        entry: float,
        is_long: bool,
    ) -> tuple[float | None, int | None]:
        for offset, (idx, bar) in enumerate(entry_bars):
            _, b_open, b_high, b_low, _, _ = bar
            if b_low <= entry <= b_high:
                return entry, idx
            if offset == 0 and abs(b_open - entry) / entry <= MARKET_ENTRY_MAX_DEV:
                raw_fill = max(entry, b_open) if is_long else min(entry, b_open)
                return raw_fill, idx
        return None, None

    @classmethod
    def _simulate_post_entry(
        cls,
        *,
        proposal: TradeProposal,
        sim_bars: list[tuple],
        fill_pos: int,
        raw_fill: float,
        entry: float,
        stop: float,
        tp: float | None,
        size_usd: float,
        is_long: bool,
        sig: dict,
        horizon_end: datetime,
        eval_now: datetime,
        tf_delta: timedelta,
    ) -> None:
        fill_price = cls._market_fill(raw_fill, is_long)
        risk_price = abs(entry - stop)
        risk_usd = size_usd * risk_price / entry

        strategy = str(sig.get('strategy') or '').strip()
        trailing_enabled = strategy != 'mean_reversion'
        raw_step = sig.get('step_r')
        step_r = float(raw_step) if raw_step not in (None, '', 0, '0') else 1.0
        if step_r <= 0:
            step_r = 1.0

        def compute_exit_metrics(raw_exit: float) -> tuple[float, float, float, float]:
            return cls._exit_metrics(raw_exit, fill_price, size_usd, risk_usd, is_long)

        # Conservative SL check on the remainder of the entry bar itself.
        _, _, fill_high, fill_low, _, _ = sim_bars[fill_pos]
        entry_bar_sl_hit = (fill_low <= stop) if is_long else (fill_high >= stop)
        if entry_bar_sl_hit:
            r_low_fill = (
                ((fill_low - entry) / risk_price)
                if is_long
                else ((entry - fill_high) / risk_price)
            )
            exit_px, net_pnl, pnl_pct, r_val = compute_exit_metrics(stop)
            cls._apply_result(
                proposal,
                status='SL_HIT',
                mode='SIMULATED',
                is_final=True,
                pnl_usd=net_pnl,
                pnl_pct=pnl_pct,
                r_val=r_val,
                exit_price=exit_px,
                mfe_r=0.0,
                mae_r=min(0.0, r_low_fill),
                bars_checked=1,
                evaluated_at=eval_now,
            )
            return

        active_stop = stop
        stop_moved = False
        mfe_r = 0.0
        mae_r = 0.0
        bars_checked = 1

        for bar in sim_bars[fill_pos + 1:]:
            bars_checked += 1
            _, b_open, b_high, b_low, _, _ = bar

            r_high = ((b_high - entry) / risk_price) if is_long else ((entry - b_low) / risk_price)
            r_low = ((b_low - entry) / risk_price) if is_long else ((entry - b_high) / risk_price)
            mfe_r = max(mfe_r, r_high)
            mae_r = min(mae_r, r_low)

            # Worst-case intra-bar order: check active_stop strictly BEFORE TP.
            stop_hit = (b_low <= active_stop) if is_long else (b_high >= active_stop)
            if stop_hit:
                raw_exit = min(b_open, active_stop) if is_long else max(b_open, active_stop)
                exit_px, net_pnl, pnl_pct, r_val = compute_exit_metrics(raw_exit)
                if not stop_moved:
                    exit_status = 'SL_HIT'
                elif (
                    (abs(active_stop - entry) <= 1e-12 and abs(raw_exit - active_stop) <= 1e-12)
                    or (abs(r_val) < BREAKEVEN_R_THRESHOLD and net_pnl <= 0)
                ):
                    exit_status = 'BREAKEVEN'
                elif net_pnl > 0:
                    exit_status = 'TRAILING_PROFIT'
                else:
                    exit_status = 'SL_HIT'

                cls._apply_result(
                    proposal,
                    status=exit_status,
                    mode='SIMULATED',
                    is_final=True,
                    pnl_usd=net_pnl,
                    pnl_pct=pnl_pct,
                    r_val=r_val,
                    exit_price=exit_px,
                    mfe_r=mfe_r,
                    mae_r=mae_r,
                    bars_checked=bars_checked,
                    evaluated_at=eval_now,
                )
                return

            if tp is not None and tp > 0:
                tp_hit = (b_high >= tp) if is_long else (b_low <= tp)
                if tp_hit:
                    exit_px, net_pnl, pnl_pct, r_val = compute_exit_metrics(tp)
                    cls._apply_result(
                        proposal,
                        status='TP_HIT',
                        mode='SIMULATED',
                        is_final=True,
                        pnl_usd=net_pnl,
                        pnl_pct=pnl_pct,
                        r_val=r_val,
                        exit_price=exit_px,
                        mfe_r=mfe_r,
                        mae_r=mae_r,
                        bars_checked=bars_checked,
                        evaluated_at=eval_now,
                    )
                    return

            # Advance trailing stop only AFTER bar close (no intra-bar lookahead).
            if trailing_enabled and r_high >= step_r:
                k = int((r_high + 1e-9) // step_r)
                if k >= 1:
                    offset = 0.0 if k == 1 else (k - 1) * step_r * risk_price
                    candidate = (entry + offset) if is_long else (entry - offset)
                    if (is_long and candidate > active_stop) or (not is_long and candidate < active_stop):
                        active_stop = candidate
                        stop_moved = True

        last_close = float(sim_bars[-1][4])
        exit_px, net_pnl, pnl_pct, r_val = compute_exit_metrics(last_close)

        last_bar_close = _aware(sim_bars[-1][0]) + tf_delta
        horizon_complete = (
            eval_now >= horizon_end
            and last_bar_close >= horizon_end - timedelta(hours=2)
        )
        if horizon_complete:
            time_status = 'TIME_EXIT_WIN' if net_pnl > 0 else 'TIME_EXIT_LOSS'
            cls._apply_result(
                proposal,
                status=time_status,
                mode='SIMULATED',
                is_final=True,
                pnl_usd=net_pnl,
                pnl_pct=pnl_pct,
                r_val=r_val,
                exit_price=exit_px,
                mfe_r=mfe_r,
                mae_r=mae_r,
                bars_checked=bars_checked,
                evaluated_at=eval_now,
            )
        else:
            cls._apply_result(
                proposal,
                status='TRACKING',
                mode='SIMULATED',
                is_final=False,
                pnl_usd=net_pnl,
                pnl_pct=pnl_pct,
                r_val=r_val,
                exit_price=None,
                mfe_r=mfe_r,
                mae_r=mae_r,
                bars_checked=bars_checked,
                evaluated_at=eval_now,
            )

    @classmethod
    def _apply_result(
        cls,
        proposal: TradeProposal,
        *,
        status: str,
        mode: str,
        is_final: bool,
        evaluated_at: datetime,
        pnl_usd: float | None = None,
        pnl_pct: float | None = None,
        r_val: float | None = None,
        exit_price: float | None = None,
        mfe_r: float | None = None,
        mae_r: float | None = None,
        bars_checked: int = 0,
        extra_fields: list[str] | None = None,
        failure_reason: str = '',
    ) -> None:
        proposal.outcome_failure_reason = failure_reason
        proposal.outcome_status = status
        proposal.outcome_mode = mode
        proposal.outcome_is_final = is_final
        proposal.outcome_pnl_usd = _dec4(pnl_usd)
        proposal.outcome_pnl_pct = round(pnl_pct, 4) if pnl_pct is not None else None
        proposal.outcome_r = round(r_val, 4) if r_val is not None else None
        proposal.outcome_exit_price = _dec8(exit_price)
        proposal.outcome_mfe_r = round(mfe_r, 4) if mfe_r is not None else None
        proposal.outcome_mae_r = round(mae_r, 4) if mae_r is not None else None
        proposal.outcome_bars_checked = bars_checked
        proposal.outcome_evaluated_at = evaluated_at

        fields = list(_OUTCOME_UPDATE_FIELDS)
        if extra_fields:
            fields.extend(extra_fields)
        proposal.save(update_fields=fields)
