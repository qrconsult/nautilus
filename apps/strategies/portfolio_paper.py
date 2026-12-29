"""Portfolio-level PAPER (compute-on-read, no persistence, no migrations).

Virtual positions, trades, P&L and history are derived on demand from
strictly validated B2 observations (PortfolioMembership weights + obs-v2
StrategyReturnObservation 1h returns, inner-joined on exact UTC timestamps).
No real orders, no exchange calls, no database writes: paper state is never
stored. If paper-state persistence is needed later, it requires a separate
design and migration authorization.

Semantics (documented): the virtual deposit is allocated at the opening
boundary of the first common 1h bar, which is one hour before its closed-bar
timestamp, according to membership weights. The initial equity point uses
that same boundary and does not create an additional trade. Each closed bar
then compounds the weighted portfolio return at its own timestamp (constant-
weight virtual rebalance inside the simulation only — this never touches
real portfolios); the last bar is a virtual liquidation mark. Max drawdown is
computed on the equity curve, including the initial deposit.

PAPER_RESEARCH_SIMULATION (default, non-executable) is separate from
PAPER_LAUNCH_ELIGIBLE (requires EXECUTABLE_CONTINUOUS_ACCOUNT + full 720h).
A normalized-index snapshot is never launch evidence.
"""

import math
from datetime import timedelta
from decimal import Decimal

from apps.strategies.models import Portfolio
from apps.strategies.oos_contract import (
    CURVE_EXECUTABLE_ACCOUNT,
    CURVE_NORMALIZED_INDEX,
    PAPER_MODE_LAUNCH,
    PAPER_MODE_RESEARCH,
    TRUST_PAPER_LAUNCH,
    TRUST_PAPER_RESEARCH,
)
from apps.strategies.portfolio_alloc import (
    LOOKBACK_BARS,
    MIN_COMMON_OBSERVATIONS,
    InsufficientOverlapError,
    InvalidObservationError,
    aligned_b2_windows,
)

DEFAULT_DEPOSIT = Decimal('10000')


class PortfolioPaperError(ValueError):
    """Paper snapshot cannot be computed for the given portfolio."""


def portfolio_paper_snapshot(portfolio, deposit=DEFAULT_DEPOSIT,
                             lookback_bars=LOOKBACK_BARS, *,
                             now_utc=None, settings=None,
                             approved_protocols=None, paper_mode=None):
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
    ordered, windows, timestamps, rows = aligned_b2_windows(
        versions, lookback_bars=lookback_bars,
        now_utc=now_utc, settings=settings,
        approved_protocols=approved_protocols,
    )
    if len(rows) < MIN_COMMON_OBSERVATIONS:
        raise InsufficientOverlapError(
            f'only {len(rows)} common observations < {MIN_COMMON_OBSERVATIONS}'
        )
    order_index = {v.pk: i for i, v in enumerate(ordered)}
    membership_order = sorted(
        memberships, key=lambda m: order_index.get(m.strategy_version_id, 0)
    )
    semantics = {w.curve_semantics or CURVE_NORMALIZED_INDEX for w in windows}
    if len(semantics) > 1:
        raise PortfolioPaperError(
            'Mixed curve semantics across portfolio participants.'
        )
    curve_semantics = next(iter(semantics)) if semantics else (
        CURVE_NORMALIZED_INDEX)
    full_720 = (
        bool(windows)
        and all(w.full_720 for w in windows)
        and len(timestamps) == LOOKBACK_BARS
    )
    requested_mode = paper_mode or PAPER_MODE_RESEARCH
    if requested_mode == PAPER_MODE_LAUNCH:
        if curve_semantics != CURVE_EXECUTABLE_ACCOUNT:
            raise PortfolioPaperError(
                'PAPER_LAUNCH_ELIGIBLE requires '
                'EXECUTABLE_CONTINUOUS_ACCOUNT semantics; normalized return '
                'index is research-only and never launch evidence.'
            )
        if not full_720:
            raise PortfolioPaperError(
                'PAPER_LAUNCH_ELIGIBLE requires contiguous full 720h window.'
            )
        max_weight = Decimal(str(portfolio.const_weight_max))
        if Decimal(len(versions)) * max_weight < Decimal(1):
            raise PortfolioPaperError(
                'PAPER_LAUNCH_ELIGIBLE requires feasible participant count: '
                'N × const_weight_max >= 1.'
            )
        tier = TRUST_PAPER_LAUNCH
    else:
        requested_mode = PAPER_MODE_RESEARCH
        tier = TRUST_PAPER_RESEARCH
    launch_eligible = tier == TRUST_PAPER_LAUNCH
    executable = launch_eligible
    launch_evidence = launch_eligible

    weights = [float(m.weight_pct) / 100.0 for m in membership_order]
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
        for m, w in zip(membership_order, weights)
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
        'paper_mode': requested_mode,
        'tier': tier,
        'curve_semantics': curve_semantics,
        'full_720': full_720,
        'executable': executable,
        'launch_evidence': launch_evidence,
        'launch_eligible': launch_eligible,
    }


def portfolio_kpis(user=None):
    """Aggregate B2 portfolio KPIs for the overview page. Paper snapshots
    are best-effort: a portfolio with unusable paper data must never break
    the overview (fail-closed per portfolio, counted in paper_errors).

    Owner-scoped (M-10 Phase B1b, corrected):
    - user=None: trusted internal/global caller, returns all portfolios.
    - saved authenticated staff user: all portfolios (including legacy
      owner=NULL).
    - saved authenticated non-staff user: only portfolios with
      owner_id == user.id.
    - anonymous, unsaved, unauthenticated, non-model/spoofed, or invalid
      user: fail closed with zero KPI data (Portfolio.objects.none()).
      Strict validation: the user must be an actual instance of the
      configured user model with a non-None pk and is_authenticated=True
      before any staff/global branch is considered.
    """
    if user is None:
        # Trusted internal/global caller: explicit opt-in for all portfolios.
        portfolios = list(Portfolio.objects.all().order_by('id'))
    else:
        from django.contrib.auth import get_user_model
        User = get_user_model()
        # Strict fail-closed validation: the user must be an actual saved
        # model instance of the configured user model, authenticated, with
        # a non-None pk. Spoofed/non-model objects, anonymous users,
        # unsaved instances, and unauthenticated users all fail closed.
        is_valid_saved_user = (
            isinstance(user, User)
            and user.pk is not None
            and getattr(user, 'is_authenticated', False) is True
        )
        if not is_valid_saved_user:
            # Anonymous, unsaved, unauthenticated, non-model/spoofed,
            # or invalid user: fail closed with zero KPI data.
            portfolios = []
        elif user.is_staff:
            # Saved authenticated staff user: all portfolios including
            # legacy owner=NULL.
            portfolios = list(Portfolio.objects.all().order_by('id'))
        else:
            # Saved authenticated non-staff user: only their own portfolios.
            portfolios = list(
                Portfolio.objects.filter(owner_id=user.pk).order_by('id')
            )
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
