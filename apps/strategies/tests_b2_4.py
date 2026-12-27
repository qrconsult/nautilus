"""B2-4 focused tests: M2 inverse volatility (proposal §6.4 vectors) using
the B2-0 StrategyReturnObservation source, deterministic weights and
fail-closed checks. Pure computation only: no DB writes of allocations,
no PortfolioService, no M3–M5. Test database only; no LIVE/scheduler.
"""

import statistics
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import (
    BacktestResult,
    Strategy,
    StrategyReturnObservation,
    StrategyVersion,
)
from apps.strategies.portfolio_alloc import (
    MIN_COMMON_OBSERVATIONS,
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
    inverse_volatility_weights,
    m2_weights_from_versions,
    sample_volatility,
    weights_to_pct,
)

MIN_W = Decimal('0.05')
MAX_W = Decimal('0.40')


class M2PureTests(SimpleTestCase):
    def test_m2_pass_vector(self):
        # proposal §6.4: σ=(0.025, 0.02857143, 0.04) → a=(40, 35, 25)
        weights = inverse_volatility_weights(
            [Decimal('0.02500000'), Decimal('0.02857143'), Decimal('0.04000000')],
            min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(
            weights, [Decimal('0.4000'), Decimal('0.3500'), Decimal('0.2500')]
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))
        pcts = weights_to_pct(weights)
        self.assertEqual(
            pcts, [Decimal('40.00'), Decimal('35.00'), Decimal('25.00')]
        )
        self.assertEqual(sum(pcts), Decimal('100.00'))

    def test_m2_fail_vector(self):
        # σ=(0.01, 0.02, 0.04) → w1 = 0.5714 > 0.40 → no clipping, error.
        with self.assertRaises(ConstraintViolationError):
            inverse_volatility_weights(
                [Decimal('0.010'), Decimal('0.020'), Decimal('0.040')],
                min_strategies=2, max_strategies=6,
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_m2_zero_sigma(self):
        with self.assertRaises(ZeroVarianceError):
            inverse_volatility_weights(
                [Decimal('0.02'), Decimal('0'), Decimal('0.04')],
                min_strategies=2, max_strategies=6, max_weight=MAX_W,
            )

    def test_m2_invalid_sigma(self):
        for bad in (Decimal('NaN'), Decimal('Infinity'), Decimal('-0.02')):
            with self.assertRaises(InvalidObservationError):
                inverse_volatility_weights(
                    [Decimal('0.02'), bad, Decimal('0.04')],
                    min_strategies=2, max_strategies=6, max_weight=MAX_W,
                )

    def test_m2_count_feasibility_n2(self):
        # N=2 at max=0.40 is infeasible (B2-OD-5), same as M1.
        with self.assertRaises(ConstraintViolationError):
            inverse_volatility_weights(
                [Decimal('0.02'), Decimal('0.03')],
                min_strategies=2, max_strategies=6, max_weight=MAX_W,
            )

    def test_m2_weight_min_violation(self):
        # a = (20,20,20,18,18,4) → w = (0.20,0.20,0.20,0.18,0.18,0.04):
        # last weight below const_weight_min = 0.05 → error, no clipping.
        sigmas = [Decimal(1) / Decimal(a) for a in (20, 20, 20, 18, 18, 4)]
        with self.assertRaises(ConstraintViolationError):
            inverse_volatility_weights(
                sigmas, min_strategies=2, max_strategies=6,
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_sample_volatility_matches_statistics(self):
        xs = [Decimal('0.001') * ((i % 7) - 3) for i in range(40)]
        expected = statistics.stdev([float(x) for x in xs])
        self.assertAlmostEqual(sample_volatility(xs), expected, places=12)

    def test_sample_volatility_zero_variance(self):
        with self.assertRaises(ZeroVarianceError):
            sample_volatility([Decimal('0.001')] * 40)

    def test_sample_volatility_insufficient_overlap(self):
        with self.assertRaises(InsufficientOverlapError):
            sample_volatility(
                [Decimal('0.001') * i for i in range(MIN_COMMON_OBSERVATIONS - 1)]
            )

    def test_sample_volatility_nan(self):
        xs = [Decimal('0.001') * i for i in range(40)]
        xs[0] = Decimal('NaN')
        with self.assertRaises(InvalidObservationError):
            sample_volatility(xs)


class M2DbTests(TestCase):
    """M2 against real StrategyReturnObservation rows (test DB)."""

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(username='b24', password='x')
        account = ExchangeAccount.objects.create(
            user=user, name='B24', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        cls.pair = TradingPair.objects.create(
            symbol='B24/USDT:USDT', exchange=account, base_asset='B24',
        )
        cls.base_ts = timezone.now().replace(
            minute=0, second=0, microsecond=0
        )
        cls.versions = {}
        for key in ('b24_a', 'b24_b', 'b24_c', 'b24_d', 'b24_e'):
            strategy = Strategy.objects.create(key=key, name=key)
            version = StrategyVersion.objects.create(
                strategy=strategy, version_number=1, config_snapshot={},
            )
            backtest = BacktestResult.objects.create(
                pair=cls.pair, version=version, strategy=key,
            )
            cls.versions[key] = (version, backtest)

    def grid_ts(self, index, total=40):
        return self.base_ts - timedelta(hours=total - 1 - index)

    def make_series(self, key, values, offset_hours=0):
        version, backtest = self.versions[key]
        for i, value in enumerate(values):
            StrategyReturnObservation.objects.create(
                strategy_version=version, backtest_result=backtest,
                pair=self.pair,
                timestamp=self.grid_ts(i) + timedelta(hours=offset_hours),
                period='1h', net_return=value,
                equity_before=Decimal('100'), equity_after=Decimal('100'),
            )

    def make_alternating(self, key, amplitude, count=40, offset_hours=0):
        values = [
            amplitude if i % 2 == 0 else -amplitude for i in range(count)
        ]
        self.make_series(key, values, offset_hours=offset_hours)

    def version(self, key):
        return self.versions[key][0]

    def m2(self, keys):
        return m2_weights_from_versions(
            [self.version(k) for k in keys],
            min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )

    def test_m2_db_pass_deterministic(self):
        self.make_alternating('b24_a', Decimal('0.027'))
        self.make_alternating('b24_b', Decimal('0.031'))
        self.make_alternating('b24_c', Decimal('0.039'))
        ordered, weights, sigmas = self.m2(('b24_a', 'b24_b', 'b24_c'))
        self.assertEqual(sum(weights), Decimal('1.0000'))
        for w in weights:
            self.assertGreaterEqual(w, MIN_W)
            self.assertLessEqual(w, MAX_W)
        self.assertEqual(
            [v.strategy.key for v in ordered], ['b24_a', 'b24_b', 'b24_c']
        )
        # lowest sigma → highest weight, highest sigma → lowest weight
        self.assertEqual(weights[0], max(weights))
        self.assertEqual(weights[2], min(weights))
        # deterministic regardless of input order
        again = self.m2(('b24_c', 'b24_a', 'b24_b'))
        self.assertEqual(again[1], weights)

    def test_m2_db_zero_variance(self):
        self.make_alternating('b24_a', Decimal('0.027'))
        self.make_alternating('b24_b', Decimal('0.031'))
        self.make_series('b24_d', [Decimal('0.001')] * 40)
        with self.assertRaises(ZeroVarianceError):
            self.m2(('b24_a', 'b24_b', 'b24_d'))

    def test_m2_db_insufficient_overlap(self):
        self.make_alternating('b24_a', Decimal('0.027'))
        self.make_alternating('b24_b', Decimal('0.031'))
        self.make_alternating('b24_e', Decimal('0.02'), count=10)
        with self.assertRaises(InsufficientOverlapError):
            self.m2(('b24_a', 'b24_b', 'b24_e'))

    def test_m2_db_n2_infeasible(self):
        self.make_alternating('b24_a', Decimal('0.027'))
        self.make_alternating('b24_b', Decimal('0.031'))
        with self.assertRaises(ConstraintViolationError):
            self.m2(('b24_a', 'b24_b'))

    def test_m2_db_no_cross_alignment_needed(self):
        # M2 uses each version's own series: disjoint timestamps are fine
        # (no covariance, no inner join required for M2).
        self.make_alternating('b24_a', Decimal('0.027'))
        self.make_alternating('b24_b', Decimal('0.031'), offset_hours=1000)
        self.make_alternating('b24_c', Decimal('0.039'))
        _, weights, _ = self.m2(('b24_a', 'b24_b', 'b24_c'))
        self.assertEqual(sum(weights), Decimal('1.0000'))
