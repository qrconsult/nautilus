"""Honest per-path performance accounting for PAPER and Testnet.

The allocator must not infer edge from a single winning trade or from raw
balance changes. This module reports closed-trade PnL, fees, funding and
maximum drawdown separately for directional, carry and market-making.
"""

from dataclasses import asdict, dataclass, field
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.execution.models import Position
from apps.strategies.models import CarryPosition

ZERO = Decimal('0')
PATH_DIRECTIONAL = 'DIRECTIONAL'
PATH_CARRY = 'CARRY'
PATH_MARKET_MAKING = 'MARKET_MAKING'


@dataclass
class PathStats:
    path: str
    trades: int = 0
    wins: int = 0
    open_trades: int = 0
    net_pnl: Decimal = ZERO
    gross_pnl: Decimal = ZERO
    fees: Decimal = ZERO
    funding: Decimal = ZERO
    max_drawdown_usd: Decimal = ZERO
    win_rate_pct: Decimal = ZERO
    profit_factor: Decimal | None = None
    last_closed_at: object | None = None
    _trades: list[tuple] = field(default_factory=list, repr=False, compare=False)

    def as_dict(self) -> dict:
        data = asdict(self)
        data.pop('_trades', None)
        for key, value in data.items():
            if isinstance(value, Decimal):
                data[key] = float(value)
            elif hasattr(value, 'isoformat'):
                data[key] = value.isoformat()
        return data


def _max_drawdown(pnls: list[Decimal]) -> Decimal:
    cumulative = ZERO
    peak = ZERO
    worst = ZERO
    for pnl in pnls:
        cumulative += pnl
        peak = max(peak, cumulative)
        worst = max(worst, peak - cumulative)
    return worst


def _summarize(path: str, rows: list[dict], open_trades: int) -> PathStats:
    stats = PathStats(path=path, open_trades=open_trades)
    stats.trades = len(rows)
    if not rows:
        return stats

    stats.wins = sum(1 for row in rows if row['net'] > 0)
    stats.net_pnl = sum((row['net'] for row in rows), ZERO)
    stats.gross_pnl = sum((row['gross'] for row in rows), ZERO)
    stats.fees = sum((row['fees'] for row in rows), ZERO)
    stats.funding = sum((row['funding'] for row in rows), ZERO)
    stats.max_drawdown_usd = _max_drawdown([row['net'] for row in rows])
    stats._trades = [
        (row['closed_at'], row['net']) for row in rows if row['closed_at'] is not None
    ]
    stats.win_rate_pct = (
        Decimal(stats.wins) / Decimal(stats.trades) * Decimal('100')
        if stats.trades else ZERO
    )
    gross_profit = sum((row['net'] for row in rows if row['net'] > 0), ZERO)
    gross_loss = abs(sum((row['net'] for row in rows if row['net'] < 0), ZERO))
    stats.profit_factor = (
        gross_profit / gross_loss if gross_loss > 0 else None
    )
    stats.last_closed_at = max(
        (row['closed_at'] for row in rows if row['closed_at'] is not None),
        default=None,
    )
    return stats


def _directional_stats(account, since, mode: str) -> PathStats:
    qs = Position.objects.filter(
        account=account, mode=mode, status='CLOSED',
    ).prefetch_related('orders')
    if since is not None:
        qs = qs.filter(closed_at__gte=since)
    positions = list(qs.order_by('closed_at'))

    rows = []
    for pos in positions:
        fees = sum(
            ((order.fee or ZERO) for order in pos.orders.all()), ZERO,
        )
        funding = Decimal(str(pos.funding_paid or 0))
        net = Decimal(str(pos.realized_pnl or 0))
        rows.append({
            'net': net,
            'gross': net + fees - funding,
            'fees': fees,
            'funding': funding,
            'closed_at': pos.closed_at,
        })
    open_trades = Position.objects.filter(
        account=account, mode=mode, status='OPEN',
    ).count()
    return _summarize(PATH_DIRECTIONAL, rows, open_trades)


def _carry_stats(account, since, mode: str) -> PathStats:
    qs = CarryPosition.objects.filter(
        account=account, mode=mode, status='CLOSED',
    )
    if since is not None:
        qs = qs.filter(closed_at__gte=since)
    positions = list(qs.order_by('closed_at'))

    rows = []
    for pos in positions:
        fees = Decimal(str(pos.fees_paid or 0))
        funding = Decimal(str(pos.funding_received or 0))
        net = Decimal(str(pos.realized_pnl or 0))
        rows.append({
            'net': net,
            'gross': net + fees - funding,
            'fees': fees,
            'funding': funding,
            'closed_at': pos.closed_at,
        })
    open_trades = CarryPosition.objects.filter(
        account=account, mode=mode, status='OPEN',
    ).count()
    return _summarize(PATH_CARRY, rows, open_trades)


def build_report(account, days: int = 30, mode: str = 'PAPER') -> list[PathStats]:
    mode = (mode or 'PAPER').upper()
    if mode not in ('PAPER', 'LIVE'):
        raise ValueError('mode must be PAPER or LIVE')
    since = timezone.now() - timedelta(days=days) if days and days > 0 else None
    return [
        _directional_stats(account, since, mode),
        _carry_stats(account, since, mode),
        PathStats(path=PATH_MARKET_MAKING, open_trades=0),
    ]


def totals(report: list[PathStats]) -> PathStats:
    open_trades = sum(stats.open_trades for stats in report)
    total = PathStats(path='TOTAL', open_trades=open_trades)
    total.trades = sum(s.trades for s in report)
    total.wins = sum(s.wins for s in report)
    total.net_pnl = sum((s.net_pnl for s in report), ZERO)
    total.gross_pnl = sum((s.gross_pnl for s in report), ZERO)
    total.fees = sum((s.fees for s in report), ZERO)
    total.funding = sum((s.funding for s in report), ZERO)

    # A portfolio drawdown is not the maximum of independent path drawdowns.
    # Merge all trades by close time before computing peak-to-trough.
    total._trades = sorted(
        (trade for stats in report for trade in stats._trades),
        key=lambda item: item[0],
    )
    total.max_drawdown_usd = _max_drawdown([net for _, net in total._trades])
    total.win_rate_pct = (
        Decimal(total.wins) / Decimal(total.trades) * Decimal('100')
        if total.trades else ZERO
    )
    gross_profit = sum((net for _, net in total._trades if net > 0), ZERO)
    gross_loss = abs(sum((net for _, net in total._trades if net < 0), ZERO))
    total.profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
    total.last_closed_at = total._trades[-1][0] if total._trades else None
    return total
