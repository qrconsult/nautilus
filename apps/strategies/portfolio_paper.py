"""Portfolio-level PAPER (compute-on-read, no persistence, no migrations).

Virtual positions, trades, P&L and history are derived on demand from
accepted B2 data (PortfolioMembership weights + StrategyReturnObservation
1h returns, inner-joined on exact UTC timestamps). No real orders, no
exchange calls, no database writes: paper state is never stored. If
paper-state persistence is needed later, it requires a separate design and
migration authorization.

Simulation semantics (documented): the virtual deposit is allocated at the
opening boundary of the first common 1h bar, which is one hour before its
closed-bar timestamp, according to membership weights. The initial equity
point uses that same boundary and does not create an additional trade. Each
closed bar then compounds the weighted portfolio return at its own timestamp
(constant-weight virtual rebalance inside the simulation only — this never
touches real portfolios); the last bar is a virtual liquidation mark. Max
drawdown is computed on the equity curve, including the initial deposit.
"""

import math
from datetime import timedelta
from decimal import Decimal

from apps.strategies.models import Portfolio
from apps.strategies.portfolio_alloc import (
    LOOKBACK_BARS,
    MIN_COMMON_OBSERVATIONS,
    InsufficientOverlapError,
    InvalidObservationError,
    aligned_observation_matrix,
)

DEFAULT_DEPOSIT = Decimal('10000')


class PortfolioPaperError(ValueError):
    """Paper snapshot cannot be computed for the given portfolio."""


def portfolio_paper_snapshot(portfolio, deposit=DEFAULT_DEPOSIT,
                             lookback_bars=LOOKBACK_BARS):
    """Compute a virtual paper snapshot for a portfolio. Read-only."""
    memberships = list(
        portfolio.memberships.select_related('strategy_version__strategy')
        .order_by('id')
    )
    if not memberships:
        raise PortfolioPaperError(
            'Portfolio has no memberships: nothing to simulate.'
        )
    memberships.sort(
        key=lambda m: (
            m.strategy_version.strategy.key,
            m.strategy_version.version_number,
        )
    )
    versions = [m.strategy_version for m in memberships]
    _, rows, timestamps = aligned_observation_matrix(
        versions, lookback_bars, with_timestamps=True
    )
    if len(rows) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(rows)} common observations < {MIN_COMMON_OBSERVATIONS}'
        )
    weights = [float(m.weight_pct) / 100.0 for m in memberships]
    deposit_f = float(deposit)
    if deposit_f <= 0:
        raise PortfolioPaperError('deposit must be positive')

    equity = deposit_f
    peak = deposit_f
    max_drawdown = 0.0
    initial_ts = timestamps[0] - timedelta(hours=1)
    curve = [{
        'timestamp': initial_ts.isoformat(),
        'equity': round(deposit_f, 6),
    }]
    for ts, row in zip(timestamps, rows):
        values = [float(v) for v in row]
        if not all(math.isfinite(v) for v in values):
            raise InvalidObservationError('NaN/inf in return observations')
        portfolio_return = sum(w * v for w, v in zip(weights, values))
        equity *= 1.0 + portfolio_return
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100.0)
        curve.append({'timestamp': ts.isoformat(), 'equity': round(equity, 6)})

    end_equity = equity
    total_pnl = end_equity - deposit_f
    positions = [
        {
            'strategy_key': m.strategy_version.strategy.key,
            'version_number': m.strategy_version.version_number,
            'weight_pct': str(m.weight_pct),
            'virtual_value': round(w * end_equity, 6),
            'unrealized_pnl': round(w * end_equity - w * deposit_f, 6),
        }
        for m, w in zip(memberships, weights)
    ]
    trades = [
        {
            'type': 'ENTRY',
            'timestamp': initial_ts.isoformat(),
            'detail': 'virtual allocation of deposit by membership weights',
        },
        {
            'type': 'EXIT_MARK',
            'timestamp': timestamps[-1].isoformat(),
            'detail': 'virtual liquidation mark (no real order)',
        },
    ]
    metrics = {
        'deposit': str(deposit),
        'start_equity': round(deposit_f, 6),
        'end_equity': round(end_equity, 6),
        'total_pnl': round(total_pnl, 6),
        'total_pnl_pct': round(total_pnl / deposit_f * 100.0, 6),
        'max_drawdown_pct': round(max_drawdown, 6),
        'periods': len(rows),
        'start': initial_ts.isoformat(),
        'end': timestamps[-1].isoformat(),
    }
    return {
        'portfolio_id': portfolio.pk,
        'positions': positions,
        'trades': trades,
        'equity_curve': curve,
        'metrics': metrics,
    }


def portfolio_kpis():
    """Aggregate B2 portfolio KPIs for the overview page. Paper snapshots
    are best-effort: a portfolio with unusable paper data must never break
    the overview (fail-closed per portfolio, counted in paper_errors)."""
    portfolios = list(Portfolio.objects.all().order_by('id'))
    allocated = 0
    total_allocated = Decimal(0)
    paper_equity = 0.0
    paper_pnl = 0.0
    paper_max_drawdown = 0.0
    paper_errors = 0
    for portfolio in portfolios:
        if not portfolio.memberships.exists():
            continue
        allocated += 1
        total_allocated += portfolio.total_allocated_pct
        try:
            metrics = portfolio_paper_snapshot(portfolio)['metrics']
            paper_equity += metrics['end_equity']
            paper_pnl += metrics['total_pnl']
            paper_max_drawdown = max(
                paper_max_drawdown, metrics['max_drawdown_pct']
            )
        except Exception:  # noqa: BLE001 - overview must stay available
            paper_errors += 1
    return {
        'portfolios_count': len(portfolios),
        'allocated_count': allocated,
        'total_allocated_pct': total_allocated,
        'paper_equity': round(paper_equity, 2),
        'paper_pnl': round(paper_pnl, 2),
        'paper_max_drawdown_pct': round(paper_max_drawdown, 2),
        'paper_errors': paper_errors,
    }
