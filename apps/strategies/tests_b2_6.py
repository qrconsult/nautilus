"""B2-6 focused tests: PortfolioService integration of accepted M1–M4 with
constraint checks, B1 P13 evidence (C-08/C-09), C-10 service-level
uniqueness and controlled DB writes with PortfolioEvent audit.

Includes fixes from the Phase A review:
- F-1: Portfolio row lock (select_for_update) — concurrency is verified on
  PostgreSQL only (SQLite has no equivalent row-level locking);
- F-2: one-time initial allocation semantics (repeat allocate → clear
  ConstraintViolationError, no accumulation, no total rewrite);
- F-3: participant StrategyVersion must be PASSED/ACTIVE before the P13
  evidence gate (DRAFT and others fail closed).

M5 is explicitly unavailable. Test database only: no production DB, no
scheduler, no orders, no LIVE, no Git operations.
"""

import threading
from datetime import timedelta
from decimal import Decimal
from unittest import skipIf

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    BacktestResult,
    ImmutableVersionError,
    Portfolio,
    PortfolioEvent,
    PortfolioMembership,
    QuantitativeGateError,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.portfolio_alloc import ConstraintViolationError
from apps.strategies.portfolio_service import PortfolioService


class PortfolioServiceTestBase:
    """Fixture mixin shared by TestCase and TransactionTestCase classes."""

    def setUp(self):
        self.user = User.objects.create_user(username='b26', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='B26', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='B26/USDT:USDT', exchange=self.account, base_asset='B26',
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.base_ts = timezone.now().replace(
            minute=0, second=0, microsecond=0
        )

    def make_version(self, key, number=1, strategy=None, status='PASSED'):
        strategy = strategy or Strategy.objects.create(key=key, name=key)
        return StrategyVersion.objects.create(
            strategy=strategy, version_number=number, config_snapshot={},
            status=status,
        )

    def make_backtest(self, version, score='0.9682',
                      trials=TRIALS_MULTIPLICITY, status='PASSED'):
        return BacktestResult.objects.create(
            pair=self.pair, strategy=version.strategy.key, version=version,
            engine_version=ResearchGate.ENGINE_VERSION, status=status,
            is_oos_positive=True, oos_trades=50,
            oos_max_drawdown_pct=Decimal('5'),
            oos_net_return_pct=Decimal('3'),
            deflated_sharpe=Decimal(score),
            deflated_sharpe_multiplicity=Decimal(score),
            deflated_sharpe_trials=trials, data_end=timezone.now(),
        )

    def make_portfolio(self, name='B26 Portfolio', **kwargs):
        kwargs.setdefault('const_weight_max', Decimal('0.40'))
        kwargs.setdefault('min_strategies', 2)
        kwargs.setdefault('max_strategies', 6)
        return Portfolio.objects.create(name=name, **kwargs)

    def grid_timestamps(self, count=40):
        return [
            self.base_ts - timedelta(hours=count - 1 - i)
            for i in range(count)
        ]

    def _default_values(self):
        return [
            Decimal('0.020') if i % 2 == 0 else Decimal('-0.020')
            for i in range(40)
        ]

    def make_observations(self, version, values):
        make_sealed_source(
            pair=self.pair,
            strategy_key=version.strategy.key,
            returns=values,
            timestamps=self.grid_timestamps(len(values)),
            version=version,
        )

    def make_versions_with_evidence(self, keys=('b26_a', 'b26_b', 'b26_c'),
                                    specs=None, status='PASSED',
                                    with_observations=True):
        specs = specs or [('0.9682', TRIALS_MULTIPLICITY)] * len(keys)
        versions = []
        for key, (score, trials) in zip(keys, specs):
            version = self.make_version(key, status=status)
            sealable = (
                status in ('PASSED', 'ACTIVE')
                and trials == TRIALS_MULTIPLICITY
                and Decimal(str(score)) >= Decimal('0.9500')
            )
            if sealable:
                make_sealed_source(
                    pair=self.pair,
                    strategy_key=key,
                    returns=self._default_values(),
                    timestamps=self.grid_timestamps(40),
                    version=version,
                    score=score,
                    trials=trials,
                    write_observations=with_observations,
                )
            else:
                # Legacy / gate-failing evidence stays unsealed so the
                # linked-evidence gate rejects it before observation checks.
                self.make_backtest(version, score=score, trials=trials)
            versions.append(version)
        return versions

    def seed_zero_corr_portfolio(self):
        """Three versions with passing P13 evidence and aligned 1h
        observations with equal volatility and zero pairwise correlation."""
        pattern_a = [
            Decimal('0.020') if i % 2 == 0 else Decimal('-0.020')
            for i in range(40)
        ]
        pattern_b = [
            [Decimal('0.020'), Decimal('0.020'),
             Decimal('-0.020'), Decimal('-0.020')][i % 4]
            for i in range(40)
        ]
        pattern_c = [
            [Decimal('0.020'), Decimal('-0.020'),
             Decimal('-0.020'), Decimal('0.020')][i % 4]
            for i in range(40)
        ]
        versions = []
        for key, values in zip(
            ('b26_a', 'b26_b', 'b26_c'),
            (pattern_a, pattern_b, pattern_c),
        ):
            version = self.make_version(key, status='PASSED')
            make_sealed_source(
                pair=self.pair,
                strategy_key=key,
                returns=values,
                timestamps=self.grid_timestamps(40),
                version=version,
            )
            versions.append(version)
        return versions


class PortfolioServiceAllocationTests(PortfolioServiceTestBase, TestCase):
    def test_m1_allocate_creates_memberships_event_and_total(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio(owner=self.user)
        result = PortfolioService.allocate(
            portfolio, versions, 'M1', actor=self.user
        )
        self.assertEqual(result['method'], 'M1')
        self.assertEqual(
            result['weights_pct'],
            [Decimal('33.34'), Decimal('33.33'), Decimal('33.33')],
        )
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)
        event = PortfolioEvent.objects.get()
        self.assertEqual(event.event_type, 'ALLOCATION')
        self.assertEqual(event.new_value['method'], 'M1')
        self.assertEqual(event.new_value['actor'], 'b26')
        portfolio.refresh_from_db()
        self.assertEqual(portfolio.total_allocated_pct, Decimal('100.00'))
        self.assertEqual(
            [m.strategy_version.strategy.key for m in result['memberships']],
            ['b26_a', 'b26_b', 'b26_c'],
        )

    def test_m1_n2_infeasible_rolls_back(self):
        versions = self.make_versions_with_evidence(keys=('b26_a', 'b26_b'))
        portfolio = self.make_portfolio()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)
        self.assertEqual(PortfolioEvent.objects.count(), 0)

    def test_m2_allocate(self):
        versions = self.seed_zero_corr_portfolio()
        portfolio = self.make_portfolio()
        result = PortfolioService.allocate(portfolio, versions, 'M2')
        self.assertEqual(sum(result['weights_pct']), Decimal('100.00'))
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)
        self.assertIn('sigmas', result['event'].new_value['metrics'])

    def test_m3_allocate(self):
        versions = self.seed_zero_corr_portfolio()
        portfolio = self.make_portfolio()
        result = PortfolioService.allocate(portfolio, versions, 'M3')
        self.assertEqual(sum(result['weights_pct']), Decimal('100.00'))
        self.assertEqual(PortfolioMembership.objects.count(), 3)

    def test_m4_allocate(self):
        versions = self.seed_zero_corr_portfolio()
        portfolio = self.make_portfolio()
        result = PortfolioService.allocate(portfolio, versions, 'M4')
        self.assertEqual(sum(result['weights_pct']), Decimal('100.00'))
        self.assertEqual(PortfolioMembership.objects.count(), 3)

    def test_m5_now_available(self):
        # M5 is integrated in B2-7; with versions that have no observations
        # it fails closed with InsufficientOverlapError (not ConstraintViolationError
        # for 'unavailable').
        versions = self.make_versions_with_evidence(with_observations=False)
        portfolio = self.make_portfolio()
        from apps.strategies.portfolio_alloc import InsufficientOverlapError
        with self.assertRaises(InsufficientOverlapError):
            PortfolioService.allocate(portfolio, versions, 'M5')
        self.assertEqual(PortfolioMembership.objects.count(), 0)
        self.assertEqual(PortfolioEvent.objects.count(), 0)

    def test_unknown_method_rejected(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(portfolio, versions, 'M9')
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_non_draft_portfolio_blocked(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio(status='ACTIVE')
        with self.assertRaises(ImmutableVersionError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    # --- F-2: one-time initial allocation semantics ---

    def test_f2_repeat_allocate_with_new_versions_blocked(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio()
        PortfolioService.allocate(portfolio, versions, 'M1')
        before = list(
            PortfolioMembership.objects.order_by('id').values_list(
                'strategy_version_id', 'weight_pct'
            )
        )
        new_versions = self.make_versions_with_evidence(
            keys=('b26_d', 'b26_e', 'b26_f')
        )
        with self.assertRaises(ConstraintViolationError) as ctx:
            PortfolioService.allocate(portfolio, new_versions, 'M1')
        self.assertIn('already has memberships', str(ctx.exception))
        # No accumulation, no modification of existing memberships, no
        # rewrite of the stored total, no new events.
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        after = list(
            PortfolioMembership.objects.order_by('id').values_list(
                'strategy_version_id', 'weight_pct'
            )
        )
        self.assertEqual(after, before)
        portfolio.refresh_from_db()
        self.assertEqual(portfolio.total_allocated_pct, Decimal('100.00'))
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    def test_f2_repeat_allocate_same_versions_blocked(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio()
        PortfolioService.allocate(portfolio, versions, 'M1')
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    # --- F-3: participant StrategyVersion status gate ---

    def test_f3_draft_version_rejected(self):
        versions = self.make_versions_with_evidence(status='DRAFT')
        portfolio = self.make_portfolio()
        with self.assertRaises(QuantitativeGateError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)
        self.assertEqual(PortfolioEvent.objects.count(), 0)

    def test_f3_archived_version_rejected(self):
        versions = self.make_versions_with_evidence(status='ARCHIVED')
        portfolio = self.make_portfolio()
        with self.assertRaises(QuantitativeGateError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_f3_active_version_allowed(self):
        versions = self.make_versions_with_evidence(status='ACTIVE')
        portfolio = self.make_portfolio()
        PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 3)


class PortfolioServiceP13Tests(PortfolioServiceTestBase, TestCase):
    def test_c08_low_dsr_member_rejected(self):
        versions = self.make_versions_with_evidence(
            specs=[('0.9682', TRIALS_MULTIPLICITY), ('0.90', TRIALS_MULTIPLICITY),
                   ('0.9682', TRIALS_MULTIPLICITY)]
        )
        portfolio = self.make_portfolio()
        with self.assertRaises(QuantitativeGateError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)
        self.assertEqual(PortfolioEvent.objects.count(), 0)

    def test_c08_wrong_trials_rejected(self):
        # C-08 vector: deflated_sharpe_trials=384, multiplicity=0.9999.
        versions = self.make_versions_with_evidence(
            specs=[('0.9682', TRIALS_MULTIPLICITY), ('0.9999', 384),
                   ('0.9682', TRIALS_MULTIPLICITY)]
        )
        portfolio = self.make_portfolio()
        with self.assertRaises(QuantitativeGateError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_c09_boundary_below_rejected(self):
        versions = self.make_versions_with_evidence(
            specs=[('0.9682', TRIALS_MULTIPLICITY), ('0.9499', TRIALS_MULTIPLICITY),
                   ('0.9682', TRIALS_MULTIPLICITY)]
        )
        portfolio = self.make_portfolio()
        with self.assertRaises(QuantitativeGateError):
            PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_c09_boundary_exact_passes(self):
        versions = self.make_versions_with_evidence(
            specs=[('0.9682', TRIALS_MULTIPLICITY), ('0.9500', TRIALS_MULTIPLICITY),
                   ('0.9682', TRIALS_MULTIPLICITY)]
        )
        portfolio = self.make_portfolio()
        PortfolioService.allocate(portfolio, versions, 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 3)


class PortfolioServiceUniquenessTests(PortfolioServiceTestBase, TestCase):
    def test_c10_duplicate_strategy_within_allocation(self):
        strategy = Strategy.objects.create(key='b26_a', name='b26_a')
        v1 = self.make_version('b26_a', number=1, strategy=strategy)
        v2 = self.make_version('b26_a', number=2, strategy=strategy)
        other = self.make_version('b26_b')
        for version in (v1, v2, other):
            self.make_backtest(version)
        portfolio = self.make_portfolio()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(portfolio, [v1, v2, other], 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 0)
        self.assertEqual(PortfolioEvent.objects.count(), 0)

    def test_c10_existing_membership_blocks_same_strategy(self):
        strategy = Strategy.objects.create(key='b26_a', name='b26_a')
        v1 = self.make_version('b26_a', number=1, strategy=strategy)
        self.make_backtest(v1)
        portfolio = self.make_portfolio()
        PortfolioMembership.objects.create(
            portfolio=portfolio, strategy_version=v1, weight_pct=Decimal('30.00')
        )
        v2 = self.make_version('b26_a', number=2, strategy=strategy)
        other = self.make_version('b26_b')
        third = self.make_version('b26_c')
        for version in (v2, other, third):
            self.make_backtest(version)
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(portfolio, [v2, other, third], 'M1')
        # F-2 also blocks this before C-10; either way nothing is written.
        self.assertEqual(PortfolioMembership.objects.count(), 1)
        self.assertEqual(PortfolioEvent.objects.count(), 0)


@skipIf(
    connection.vendor != 'postgresql',
    'F-1 concurrency requires PostgreSQL row-level locking; '
    'SQLite has no equivalent semantics',
)
class PortfolioServiceConcurrencyTests(
    PortfolioServiceTestBase, TransactionTestCase
):
    """F-1: concurrent allocate() calls on the same Portfolio must be
    serialized by the Portfolio row lock: exactly one succeeds, the other
    fails with ConstraintViolationError (F-2), and the final state is
    consistent (3 memberships, 1 event, total 100.00)."""

    def test_concurrent_allocate_one_wins(self):
        versions = self.make_versions_with_evidence()
        portfolio = self.make_portfolio()
        outcomes = []

        def worker():
            try:
                PortfolioService.allocate(portfolio, versions, 'M1')
                outcomes.append('ok')
            except Exception as exc:  # noqa: BLE001 - record any failure
                outcomes.append(type(exc).__name__)
            finally:
                # Each thread owns its DB connection; close it so the test
                # database can be dropped/recreated cleanly afterwards.
                from django.db import connections
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(outcomes), ['ConstraintViolationError', 'ok'])
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)
        portfolio.refresh_from_db()
        self.assertEqual(portfolio.total_allocated_pct, Decimal('100.00'))
