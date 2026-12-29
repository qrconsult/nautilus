"""PAPER-1 reproducibility and operator-workflow tests.

All observations use fixed UTC closed-bar timestamps. Expected values are
literals derived independently from the fixture, not from PAPER code.
Test database only: no production data, orders, LIVE, or scheduler.
"""

from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    BacktestResult,
    Portfolio,
    PortfolioEvent,
    PortfolioMembership,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.portfolio_alloc import InsufficientOverlapError
from apps.strategies.portfolio_paper import (
    PortfolioPaperError,
    portfolio_kpis,
    portfolio_paper_snapshot,
)


class Paper1TestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='paper1', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Paper1', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='P1/USDT:USDT', exchange=self.account, base_asset='P1',
        )
        self.settings = SystemGlobalSettings.get_settings()
        # Recent closed-bar grid: 30 bars ending 19h before now (fresh).
        self.base_ts = (
            datetime.now(datetime_timezone.utc).replace(
                minute=0, second=0, microsecond=0
            ) - timedelta(hours=48)
        )

    def make_portfolio(self, name, max_weight='0.40'):
        return Portfolio.objects.create(
            name=name, const_weight_max=Decimal(max_weight),
            min_strategies=2, max_strategies=3,
        )

    def add_memberships(self, portfolio, versions, weights):
        memberships = [
            PortfolioMembership.objects.create(
                portfolio=portfolio, strategy_version=version,
                weight_pct=Decimal(weight),
            )
            for version, weight in zip(versions, weights)
        ]
        portfolio.total_allocated_pct = sum(
            (m.weight_pct for m in memberships), Decimal(0)
        )
        portfolio.save(update_fields=['total_allocated_pct'])
        return memberships

    def make_fixed_portfolio(
        self, name, prefix, *, reverse=False, zero=False,
        weights=('40.00', '30.00', '30.00'), max_weight='0.40', bars=30,
    ):
        """Build a three-member portfolio with a hand-checkable return path.

        For the 30-bar non-zero fixture, weights are 40/30/30 and:
        - bar 0: A=+10%, B=0%, C=0% -> portfolio return +4%;
        - bar 28: A=-10%, B=+10%, C=0% -> portfolio return -1%;
        - every other bar: 0%.
        Thus equity is 10000 -> 10400 -> 10296, P&L=296 and the
        drawdown from the 10400 peak to 10296 is exactly 1%.
        """
        portfolio = self.make_portfolio(name, max_weight=max_weight)
        values_a = [Decimal('0') for _ in range(bars)]
        values_b = [Decimal('0') for _ in range(bars)]
        values_c = [Decimal('0') for _ in range(bars)]
        if not zero:
            values_a[0] = Decimal('0.10')
            values_a[28] = Decimal('-0.10')
            values_b[28] = Decimal('0.10')
        timestamps = [
            self.base_ts + timedelta(hours=i) for i in range(bars)
        ]
        versions = []
        for suffix, values in zip(
            ('a', 'b', 'c'), (values_a, values_b, values_c)
        ):
            version, _result = make_sealed_source(
                pair=self.pair,
                strategy_key=f'{prefix}_{suffix}',
                returns=values,
                timestamps=timestamps,
            )
            versions.append(version)
        self.add_memberships(portfolio, versions, weights)
        return portfolio, versions

    def db_counts(self):
        return {
            'portfolios': Portfolio.objects.count(),
            'memberships': PortfolioMembership.objects.count(),
            'events': PortfolioEvent.objects.count(),
            'observations': StrategyReturnObservation.objects.count(),
            'backtests': BacktestResult.objects.count(),
        }

    def assert_fixed_snapshot(self, snapshot, prefix='paper'):
        initial_ts = (self.base_ts - timedelta(hours=1)).isoformat()
        first_bar_ts = self.base_ts.isoformat()
        end_ts = (self.base_ts + timedelta(hours=29)).isoformat()
        self.assertEqual(snapshot['metrics'], {
            'deposit': '10000',
            'start_equity': 10000.0,
            'end_equity': 10296.0,
            'total_pnl': 296.0,
            'total_pnl_pct': 2.96,
            'max_drawdown_pct': 1.0,
            'periods': 30,
            'start': initial_ts,
            'end': end_ts,
        })
        curve = snapshot['equity_curve']
        self.assertEqual(len(curve), 31)
        self.assertEqual(curve[0], {
            'timestamp': initial_ts, 'equity': 10000.0,
        })
        # The first closed bar is applied at its close, after the ENTRY
        # boundary at 23:00; this is the look-ahead guard.
        self.assertEqual(curve[1], {
            'timestamp': first_bar_ts, 'equity': 10400.0,
        })
        self.assertEqual(curve[28]['equity'], 10400.0)
        self.assertEqual(curve[29]['equity'], 10296.0)
        self.assertEqual(curve[30]['equity'], 10296.0)
        self.assertEqual(snapshot['trades'], [
            {
                'type': 'ENTRY', 'timestamp': initial_ts,
                'detail': 'virtual allocation of deposit by membership weights',
            },
            {
                'type': 'EXIT_MARK', 'timestamp': end_ts,
                'detail': 'virtual liquidation mark (no real order)',
            },
        ])
        positions = snapshot['positions']
        self.assertEqual(
            [p['strategy_key'] for p in positions],
            [f'{prefix}_a', f'{prefix}_b', f'{prefix}_c'],
        )
        self.assertEqual(
            [p['weight_pct'] for p in positions],
            ['40.00', '30.00', '30.00'],
        )
        self.assertEqual(
            [p['virtual_value'] for p in positions],
            [4118.4, 3088.8, 3088.8],
        )
        self.assertEqual(
            [p['unrealized_pnl'] for p in positions],
            [118.4, 88.8, 88.8],
        )


class Paper1ReproducibilityTests(Paper1TestBase):
    def test_fixed_fixture_is_reproducible_and_hand_checked(self):
        portfolio, _ = self.make_fixed_portfolio('fixed', 'paper')
        before = self.db_counts()
        first = portfolio_paper_snapshot(portfolio)
        second = portfolio_paper_snapshot(portfolio)
        self.assertEqual(first, second)
        self.assert_fixed_snapshot(first)
        self.assertEqual(self.db_counts(), before)

    def test_input_insertion_order_does_not_change_result(self):
        normal, _ = self.make_fixed_portfolio('normal', 'order_a')
        reversed_portfolio, _ = self.make_fixed_portfolio(
            'reversed', 'order_b', reverse=True
        )
        first = portfolio_paper_snapshot(normal)
        second = portfolio_paper_snapshot(reversed_portfolio)
        self.assert_fixed_snapshot(first, prefix='order_a')
        self.assert_fixed_snapshot(second, prefix='order_b')
        self.assertEqual(first['equity_curve'], second['equity_curve'])
        self.assertEqual(first['trades'], second['trades'])
        self.assertEqual(first['metrics'], second['metrics'])
        self.assertEqual(
            [
                {k: v for k, v in p.items() if k != 'strategy_key'}
                for p in first['positions']
            ],
            [
                {k: v for k, v in p.items() if k != 'strategy_key'}
                for p in second['positions']
            ],
        )

    def test_zero_volatility_is_documented_flat_equity(self):
        portfolio, _ = self.make_fixed_portfolio(
            'flat', 'flat', zero=True,
            weights=('30.00', '30.00', '40.00'), max_weight='0.40',
        )
        snapshot = portfolio_paper_snapshot(portfolio)
        self.assertEqual(len(snapshot['equity_curve']), 31)
        self.assertTrue(all(
            point['equity'] == 10000.0
            for point in snapshot['equity_curve']
        ))
        self.assertEqual(snapshot['metrics']['end_equity'], 10000.0)
        self.assertEqual(snapshot['metrics']['total_pnl'], 0.0)
        self.assertEqual(snapshot['metrics']['max_drawdown_pct'], 0.0)
        self.assertEqual(len(snapshot['trades']), 2)
        self.assertEqual(
            [p['weight_pct'] for p in snapshot['positions']],
            ['30.00', '30.00', '40.00'],
        )

    def test_multiple_portfolios_are_isolated_and_fail_closed(self):
        fixed, _ = self.make_fixed_portfolio('fixed', 'multi_a')
        flat, _ = self.make_fixed_portfolio(
            'flat', 'multi_b', zero=True,
            weights=('30.00', '30.00', '40.00'), max_weight='0.40',
        )
        empty = self.make_portfolio('empty')
        insufficient, _ = self.make_fixed_portfolio(
            'insufficient', 'multi_c', zero=True, bars=29
        )
        with self.assertRaises(PortfolioPaperError):
            portfolio_paper_snapshot(empty)
        with self.assertRaises(InsufficientOverlapError):
            portfolio_paper_snapshot(insufficient)

        kpis = portfolio_kpis()
        self.assertEqual(kpis['portfolios_count'], 4)
        self.assertEqual(kpis['allocated_count'], 3)
        self.assertEqual(kpis['total_allocated_pct'], Decimal('300.00'))
        self.assertEqual(kpis['paper_equity'], 20296.0)
        self.assertEqual(kpis['paper_pnl'], 296.0)
        self.assertEqual(kpis['paper_max_drawdown_pct'], 1.0)
        self.assertEqual(kpis['paper_errors'], 1)
        # A failed/empty portfolio must not alter a valid portfolio result.
        self.assertEqual(
            portfolio_paper_snapshot(fixed)['metrics']['end_equity'], 10296.0
        )
        self.assertEqual(
            portfolio_paper_snapshot(flat)['metrics']['end_equity'], 10000.0
        )
        self.assertEqual(
            [p['strategy_key'] for p in portfolio_paper_snapshot(fixed)['positions']],
            ['multi_a_a', 'multi_a_b', 'multi_a_c'],
        )

    def test_post_to_read_only_page_does_not_write(self):
        self.make_fixed_portfolio('post', 'post')
        self.client.force_login(self.user)
        before = self.db_counts()
        response = self.client.post('/portfolios/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db_counts(), before)


class Paper1KpiOwnerScopingTests(Paper1TestBase):
    """M-10 Phase B1b: portfolio_kpis user scoping regressions."""

    def _make_owned_portfolio(self, name, owner, prefix):
        """Create a portfolio with owner and fixed return fixture."""
        portfolio = Portfolio.objects.create(
            name=name, const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=3, owner=owner,
        )
        values_a = [Decimal('0') for _ in range(30)]
        values_b = [Decimal('0') for _ in range(30)]
        values_c = [Decimal('0') for _ in range(30)]
        values_a[0] = Decimal('0.10')
        values_a[28] = Decimal('-0.10')
        values_b[28] = Decimal('0.10')
        timestamps = [
            self.base_ts + timedelta(hours=i) for i in range(30)
        ]
        versions = []
        for suffix, values in zip(
            ('a', 'b', 'c'), (values_a, values_b, values_c)
        ):
            version, _result = make_sealed_source(
                pair=self.pair,
                strategy_key=f'{prefix}_{suffix}',
                returns=values,
                timestamps=timestamps,
            )
            versions.append(version)
        self.add_memberships(portfolio, versions, ('40.00', '30.00', '30.00'))
        return portfolio

    def test_kpis_user_none_returns_all_portfolios(self):
        """user=None preserves trusted internal/global behavior."""
        other_user = User.objects.create_user(username='other', password='x')
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        self._make_owned_portfolio('p_other', other_user, 'kpi_b')
        Portfolio.objects.create(
            name='p_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=3, owner=None,
        )
        kpis = portfolio_kpis(user=None)
        self.assertEqual(kpis['portfolios_count'], 3)

    def test_kpis_nonstaff_user_sees_only_own(self):
        """Non-staff user sees only portfolios they own."""
        other_user = User.objects.create_user(username='other', password='x')
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        self._make_owned_portfolio('p_other', other_user, 'kpi_b')
        Portfolio.objects.create(
            name='p_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=3, owner=None,
        )
        kpis = portfolio_kpis(user=self.user)
        self.assertEqual(kpis['portfolios_count'], 1)
        self.assertEqual(kpis['allocated_count'], 1)

    def test_kpis_staff_user_sees_all(self):
        """Staff user sees all portfolios including legacy owner=NULL."""
        staff_user = User.objects.create_user(
            username='staff', password='x', is_staff=True,
        )
        other_user = User.objects.create_user(username='other', password='x')
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        self._make_owned_portfolio('p_other', other_user, 'kpi_b')
        Portfolio.objects.create(
            name='p_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=3, owner=None,
        )
        kpis = portfolio_kpis(user=staff_user)
        self.assertEqual(kpis['portfolios_count'], 3)

    def test_kpis_anonymous_user_fails_closed(self):
        """Anonymous/unauthenticated user gets zero KPI data."""
        from django.contrib.auth.models import AnonymousUser
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        kpis = portfolio_kpis(user=AnonymousUser())
        self.assertEqual(kpis['portfolios_count'], 0)
        self.assertEqual(kpis['allocated_count'], 0)
        self.assertEqual(kpis['paper_equity'], 0.0)
        self.assertEqual(kpis['paper_errors'], 0)

    def test_kpis_unsaved_user_fails_closed(self):
        """Unsaved user (id=None) gets zero KPI data, even if is_staff=True."""
        unsaved_user = User(username='unsaved', is_staff=True)
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        kpis = portfolio_kpis(user=unsaved_user)
        self.assertEqual(kpis['portfolios_count'], 0)
        self.assertEqual(kpis['allocated_count'], 0)

    def test_kpis_invalid_user_fails_closed(self):
        """Invalid user (non-model object) gets zero KPI data."""
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        kpis = portfolio_kpis(user='not-a-user')
        self.assertEqual(kpis['portfolios_count'], 0)
        self.assertEqual(kpis['allocated_count'], 0)

    def test_kpis_spoofed_object_fails_closed(self):
        """Spoofed non-model object with pk/is_staff attributes must fail closed.

        A non-model object with pk=1, is_staff=True, is_authenticated=False
        must NOT enter the staff/global branch. It must produce zero KPI
        data and must never trigger a global (all-portfolios) query.
        """
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        self._make_owned_portfolio('p_other', User.objects.create_user(
            username='other_spoof', password='x'), 'kpi_b')

        class SpoofedUser:
            pk = 1
            is_staff = True
            is_authenticated = False

        spoofed = SpoofedUser()
        kpis = portfolio_kpis(user=spoofed)
        self.assertEqual(kpis['portfolios_count'], 0)
        self.assertEqual(kpis['allocated_count'], 0)
        self.assertEqual(kpis['paper_equity'], 0.0)
        self.assertEqual(kpis['paper_pnl'], 0.0)
        self.assertEqual(kpis['paper_errors'], 0)

    def test_kpis_spoofed_dict_fails_closed(self):
        """A plain dict with spoofed attributes must fail closed.

        A dict is not a User model instance; even with pk/is_staff keys
        set, it must produce zero KPI data and never enter a global branch.
        """
        self._make_owned_portfolio('p_own', self.user, 'kpi_a')
        spoofed_dict = {'pk': 1, 'is_staff': True, 'is_authenticated': False}
        kpis = portfolio_kpis(user=spoofed_dict)
        self.assertEqual(kpis['portfolios_count'], 0)
        self.assertEqual(kpis['allocated_count'], 0)
        self.assertEqual(kpis['paper_equity'], 0.0)
        self.assertEqual(kpis['paper_errors'], 0)
