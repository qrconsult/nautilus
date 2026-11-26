import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.utils import timezone

from apps.execution.models import Order, Position
from apps.strategies.models import CarryPosition
from apps.strategies.performance import (
    PATH_CARRY,
    PATH_DIRECTIONAL,
    build_report,
    totals,
)
from apps.strategies.tests import ResearchTestBase


class PerformanceReportTests(ResearchTestBase):
    def _directional(self, net, fee, funding, closed_at=None, mode='PAPER'):
        pos = Position.objects.create(
            account=self.account, pair=self.pair, mode=mode, status='CLOSED',
            side='LONG', entry_price=Decimal('100'), size=Decimal('1'),
            realized_pnl=Decimal(str(net)), funding_paid=Decimal(str(funding)),
            closed_at=closed_at or timezone.now(),
        )
        Order.objects.create(
            position=pos, order_type='MARKET', side='LONG', status='FILLED',
            price=Decimal('100'), amount=Decimal('1'), fee=Decimal(str(fee)),
        )
        return pos

    def _carry(self, net, fee, funding, closed_at=None, mode='PAPER'):
        return CarryPosition.objects.create(
            account=self.account, pair=self.pair, mode=mode, status='CLOSED',
            spot_symbol='BTC/USDT', perp_symbol='BTC/USDT:USDT',
            spot_qty=Decimal('0.01'), perp_qty=Decimal('0.01'),
            spot_entry_price=Decimal('100'), perp_entry_price=Decimal('100'),
            spot_current_price=Decimal('101'), perp_current_price=Decimal('101'),
            spot_exit_price=Decimal('101'), perp_exit_price=Decimal('101'),
            capital_usd=Decimal('1000'), leverage=Decimal('2'),
            fees_paid=Decimal(str(fee)), funding_received=Decimal(str(funding)),
            realized_pnl=Decimal(str(net)),
            closed_at=closed_at or timezone.now(),
        )

    def test_directional_and_carry_stats_include_costs(self):
        now = timezone.now()
        self._directional(10, '0.2', '-1', closed_at=now - timedelta(hours=2))
        self._directional(-5, '0.1', '0.5', closed_at=now - timedelta(hours=1))
        self._carry(2, '0.3', '0.8')

        report = build_report(self.account, days=30)
        by_path = {stats.path: stats for stats in report}

        directional = by_path[PATH_DIRECTIONAL]
        self.assertEqual(directional.trades, 2)
        self.assertEqual(directional.wins, 1)
        self.assertEqual(directional.net_pnl, Decimal('5'))
        self.assertEqual(directional.fees, Decimal('0.3'))
        self.assertEqual(directional.funding, Decimal('-0.5'))
        self.assertEqual(directional.gross_pnl, Decimal('5.8'))
        self.assertEqual(directional.max_drawdown_usd, Decimal('5'))
        self.assertEqual(directional.profit_factor, Decimal('2'))
        self.assertEqual(directional.win_rate_pct, Decimal('50'))

        carry = by_path[PATH_CARRY]
        self.assertEqual(carry.trades, 1)
        self.assertEqual(carry.net_pnl, Decimal('2'))
        self.assertEqual(carry.gross_pnl, Decimal('1.5'))

        total = totals(report)
        self.assertEqual(total.trades, 3)
        self.assertEqual(total.wins, 2)
        self.assertEqual(total.net_pnl, Decimal('7'))
        self.assertEqual(total.fees, Decimal('0.6'))
        self.assertEqual(total.funding, Decimal('0.3'))

    def test_total_drawdown_merges_paths_by_close_time(self):
        now = timezone.now()
        self._directional(10, '0', '0', closed_at=now - timedelta(hours=4))
        self._carry(5, '0', '0', closed_at=now - timedelta(hours=3))
        self._carry(-20, '0', '0', closed_at=now - timedelta(hours=2))
        self._directional(-5, '0', '0', closed_at=now - timedelta(hours=1))

        total = totals(build_report(self.account, days=30))
        # +10, +5, -20, -5 -> peak 15, trough -10, drawdown 25.
        # max(path drawdowns) would be 20 and would understate the portfolio.
        self.assertEqual(total.max_drawdown_usd, Decimal('25'))

    def test_mode_and_days_filter(self):
        now = timezone.now()
        self._directional(100, '0', '0', closed_at=now - timedelta(days=10))
        self._directional(999, '0', '0', closed_at=now, mode='LIVE')
        self._carry(888, '0', '0', mode='LIVE')

        paper = build_report(self.account, days=1, mode='PAPER')
        directional = next(s for s in paper if s.path == PATH_DIRECTIONAL)
        carry = next(s for s in paper if s.path == PATH_CARRY)
        self.assertEqual(directional.trades, 0)
        self.assertEqual(carry.trades, 0)

        live = build_report(self.account, days=1, mode='LIVE')
        self.assertEqual(next(s for s in live if s.path == PATH_DIRECTIONAL).net_pnl, Decimal('999'))
        self.assertEqual(next(s for s in live if s.path == PATH_CARRY).net_pnl, Decimal('888'))

    def test_open_positions_are_counted_not_treated_as_pnl(self):
        Position.objects.create(
            account=self.account, pair=self.pair, mode='PAPER', status='OPEN',
            side='LONG', entry_price=Decimal('100'), size=Decimal('1'),
            unrealized_pnl=Decimal('50'),
        )
        report = build_report(self.account, days=30)
        directional = next(s for s in report if s.path == PATH_DIRECTIONAL)
        self.assertEqual(directional.open_trades, 1)
        self.assertEqual(directional.net_pnl, Decimal('0'))

    def test_json_command_output(self):
        self._directional(3, '0.1', '0')
        out = StringIO()
        call_command(
            'performance_report', account=self.account.id, days=30,
            mode='PAPER', json=True, stdout=out,
        )
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['mode'], 'PAPER')
        self.assertEqual(payload['total']['trades'], 1)
        self.assertAlmostEqual(payload['total']['net_pnl'], 3.0)
