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
        self.base_ts = datetime(
            2026, 1, 1, 0, 0, tzinfo=datetime_timezone.utc
        )

    def make_version(self, key):
        strategy = Strategy.objects.create(key=key, name=key)
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1, config_snapshot={},
            status='PASSED',
        )
        BacktestResult.objects.create(
            pair=self.pair, strategy=key, version=version,
            engine_version=ResearchGate.ENGINE_VERSION, status='PASSED',
            is_oos_positive=True, oos_trades=50,
            oos_max_drawdown_pct=Decimal('5'),
            oos_net_return_pct=Decimal('3'),
            deflated_sharpe=Decimal('0.9682'),
            deflated_sharpe_multiplicity=Decimal('0.9682'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            data_end=self.base_ts,
        )
        return version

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

    def add_observations(self, version, values, reverse=False):
        backtest = version.backtest_results.first()
        indexes = list(range(len(values)))
        if reverse:
            indexes.reverse()
        for i in indexes:
            StrategyReturnObservation.objects.create(
                strategy_version=version, backtest_result=backtest,
                pair=self.pair, timestamp=self.base_ts + timedelta(hours=i),
                period='1h', net_return=values[i],
                equity_before=Decimal('100'), equity_after=Decimal('100'),
            )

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
        versions = [
            self.make_version(f'{prefix}_a'),
            self.make_version(f'{prefix}_b'),
            self.make_version(f'{prefix}_c'),
        ]
        self.add_memberships(portfolio, versions, weights)
        values_a = [Decimal('0') for _ in range(bars)]
        values_b = [Decimal('0') for _ in range(bars)]
        values_c = [Decimal('0') for _ in range(bars)]
        if not zero:
            values_a[0] = Decimal('0.10')
            values_a[28] = Decimal('-0.10')
            values_b[28] = Decimal('0.10')
        for version, values in zip(
            versions, (values_a, values_b, values_c)
        ):
            self.add_observations(version, values, reverse=reverse)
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
        initial_ts = '2025-12-31T23:00:00+00:00'
        first_bar_ts = '2026-01-01T00:00:00+00:00'
        end_ts = '2026-01-02T05:00:00+00:00'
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
