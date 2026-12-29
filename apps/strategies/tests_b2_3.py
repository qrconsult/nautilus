"""B2-3 focused tests: M1 equal weight, constraint validators C-01…C-07
(including the full C-06 correlation specification, decision record §9.1)
and the C-11 Portfolio deletion guard (instance + QuerySet paths, §9.2).

Pure computation/validation layer only: no PortfolioService, no allocation
DB writes, no M2–M5. Test database only; no LIVE, scheduler or orders.
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import ProtectedError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import (
    ImmutableVersionError,
    Portfolio,
    PortfolioMembership,
    Strategy,
    StrategyVersion,
)
from apps.strategies.oos_test_helpers import make_sealed_source
from apps.strategies.portfolio_alloc import (
    MIN_COMMON_OBSERVATIONS,
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
    aligned_return_series,
    ensure_correlation_allowed,
    equal_weight_weights,
    pearson_r,
    validate_participant_count,
    validate_versions_correlation,
    validate_weight_bounds,
    validate_weight_sum,
    weight_from_pct,
    weights_to_pct,
)

MIN_W = Decimal('0.05')
MAX_W = Decimal('0.40')


class M1EqualWeightTests(SimpleTestCase):
    def test_m1_pass_n3(self):
        weights = equal_weight_weights(
            ['s1', 's2', 's3'], min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(
            weights,
            [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')],
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))
        pcts = weights_to_pct(weights)
        self.assertEqual(
            pcts, [Decimal('33.34'), Decimal('33.33'), Decimal('33.33')]
        )
        self.assertEqual(sum(pcts), Decimal('100.00'))

    def test_m1_fail_n2_max040(self):
        # B2-OD-5: N=2 at max=0.40 is infeasible (2 × 0.40 = 0.80 < 1).
        with self.assertRaises(ConstraintViolationError):
            equal_weight_weights(
                ['s1', 's2'], min_strategies=2, max_strategies=6,
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_pct_conversion_roundtrip(self):
        weights = [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')]
        self.assertEqual(
            [weight_from_pct(p) for p in weights_to_pct(weights)], weights
        )


class ConstraintValidatorTests(SimpleTestCase):
    def test_c01_weight_max(self):
        with self.assertRaises(ConstraintViolationError):
            validate_weight_bounds(
                [Decimal('0.41'), Decimal('0.30'), Decimal('0.29')],
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_c02_weight_min(self):
        with self.assertRaises(ConstraintViolationError):
            validate_weight_bounds(
                [Decimal('0.04'), Decimal('0.48'), Decimal('0.48')],
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_c03_sum_exact(self):
        self.assertEqual(
            validate_weight_sum(
                [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')]
            ),
            Decimal('1.0000'),
        )
        with self.assertRaises(ConstraintViolationError):
            validate_weight_sum(
                [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3332')]
            )

    def test_c04_feasibility_n2(self):
        with self.assertRaises(ConstraintViolationError):
            validate_participant_count(
                2, min_strategies=2, max_strategies=6, max_weight=MAX_W
            )
        # N=3 at max=0.40 is feasible: no raise.
        validate_participant_count(
            3, min_strategies=2, max_strategies=6, max_weight=MAX_W
        )

    def test_c05_count_max_and_min(self):
        with self.assertRaises(ConstraintViolationError):
            validate_participant_count(
                7, min_strategies=2, max_strategies=6, max_weight=MAX_W
            )
        with self.assertRaises(ConstraintViolationError):
            validate_participant_count(
                1, min_strategies=2, max_strategies=6, max_weight=MAX_W
            )


class CorrelationSpecTests(SimpleTestCase):
    """C-06 full specification (record §9.1) on pure aligned series."""

    @staticmethod
    def linear_pairs(n=40):
        # y = 2x → Pearson r = 1
        return [
            (Decimal('0.001') * (i + 1), Decimal('0.002') * (i + 1))
            for i in range(n)
        ]

    def test_c06_threshold_075(self):
        with self.assertRaises(ConstraintViolationError):
            ensure_correlation_allowed(0.75)

    def test_c06_boundary(self):
        # r == 0.70 exactly → PASS; strictly greater → violation.
        ensure_correlation_allowed(0.70)
        with self.assertRaises(ConstraintViolationError):
            ensure_correlation_allowed(0.7001)

    def test_c06_negative_correlation_allowed(self):
        # The constraint applies to r, not |r|.
        ensure_correlation_allowed(-0.99)

    def test_c06_zero_variance(self):
        pairs = [
            (Decimal('0.001') * (i + 1), Decimal('0.5')) for i in range(40)
        ]
        with self.assertRaises(ZeroVarianceError):
            pearson_r(pairs)

    def test_c07_insufficient_overlap(self):
        with self.assertRaises(InsufficientOverlapError):
            pearson_r(self.linear_pairs(n=MIN_COMMON_OBSERVATIONS - 1))

    def test_nan_invalid(self):
        pairs = self.linear_pairs()
        pairs[0] = (Decimal('NaN'), pairs[0][1])
        with self.assertRaises(InvalidObservationError):
            pearson_r(pairs)

    def test_pearson_perfect_linear(self):
        self.assertAlmostEqual(pearson_r(self.linear_pairs()), 1.0, places=9)


class CorrelationDbTests(TestCase):
    """C-06/C-07 against real sealed obs-v2 observations (test DB)."""

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(username='b23', password='x')
        account = ExchangeAccount.objects.create(
            user=user, name='B23', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        cls.pair = TradingPair.objects.create(
            symbol='B23/USDT:USDT', exchange=account, base_asset='B23',
        )
        cls.base_ts = timezone.now().replace(
            minute=0, second=0, microsecond=0
        )

    def setUp(self):
        self.versions = {}

    def grid_ts(self, index, total=40):
        return self.base_ts - timedelta(hours=total - 1 - index)

    def make_series(self, key, indexed_values):
        indexed_values = sorted(indexed_values, key=lambda item: item[0])
        indices = [index for index, _ in indexed_values]
        values = [value for _, value in indexed_values]
        timestamps = [self.grid_ts(index) for index in indices]
        version, result = make_sealed_source(
            pair=self.pair,
            strategy_key=key,
            returns=values,
            timestamps=timestamps,
        )
        self.versions[key] = (version, result)

    def version(self, key):
        return self.versions[key][0]

    @staticmethod
    def xs():
        return [Decimal('0.001') * (i + 1) for i in range(40)]

    def test_db_positive_linear_blocks(self):
        xs = self.xs()
        self.make_series('b23_a', list(enumerate(xs)))
        self.make_series('b23_b', list(enumerate([2 * x for x in xs])))
        with self.assertRaises(ConstraintViolationError):
            validate_versions_correlation(
                [self.version('b23_a'), self.version('b23_b')]
            )

    def test_db_negative_correlation_allowed(self):
        xs = self.xs()
        self.make_series('b23_a', list(enumerate(xs)))
        self.make_series('b23_c', list(enumerate([-x for x in xs])))
        result = validate_versions_correlation(
            [self.version('b23_a'), self.version('b23_c')]
        )
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(next(iter(result.values())), -1.0, places=9)

    def test_db_zero_variance_blocks(self):
        xs = self.xs()
        self.make_series('b23_a', list(enumerate(xs)))
        self.make_series(
            'b23_d', list(enumerate([Decimal('0.001')] * 40))
        )
        with self.assertRaises(ZeroVarianceError):
            validate_versions_correlation(
                [self.version('b23_a'), self.version('b23_d')]
            )

    def test_db_insufficient_overlap(self):
        xs = self.xs()
        self.make_series('b23_a', list(enumerate(xs)))
        # Only the last 10 bars overlap with A → below MIN_COMMON_OBSERVATIONS.
        self.make_series(
            'b23_e', [(i, xs[i]) for i in range(30, 40)]
        )
        with self.assertRaises(InsufficientOverlapError):
            validate_versions_correlation(
                [self.version('b23_a'), self.version('b23_e')]
            )

    def test_aligned_window_limit_and_contract(self):
        xs = self.xs()
        self.make_series('b23_a', list(enumerate(xs)))
        # Default 720 lookback allows contiguous short history (40 bars).
        default_series = aligned_return_series(self.version('b23_a').pk)
        self.assertEqual(len(default_series), 40)
        # Explicit 30h research window returns the last 30 contiguous bars.
        series = aligned_return_series(
            self.version('b23_a').pk, lookback_bars=30
        )
        self.assertEqual(len(series), 30)
        self.assertEqual(
            [ts for ts, _ in series],
            [self.grid_ts(10), self.grid_ts(39)][:1]
            + [self.grid_ts(i) for i in range(11, 40)],
        )
        # Explicit research lookback > available is clamped to actual
        # contiguous history (40) rather than reading rows/gaps.
        longer = aligned_return_series(
            self.version('b23_a').pk, lookback_bars=60
        )
        self.assertEqual(len(longer), 40)
        # Explicit window below MIN_COMMON_OBSERVATIONS fails closed.
        with self.assertRaises(InsufficientOverlapError):
            aligned_return_series(
                self.version('b23_a').pk, lookback_bars=20
            )


class PortfolioDeletionGuardTests(TestCase):
    """C-11 (record §9.2): instance and QuerySet deletion paths."""

    def test_instance_delete_draft_allowed(self):
        portfolio = Portfolio.objects.create(name='b23_draft')
        portfolio.delete()
        self.assertFalse(Portfolio.objects.filter(pk=portfolio.pk).exists())

    def test_instance_delete_non_draft_blocked(self):
        for status in ('ACTIVE', 'CLOSED'):
            portfolio = Portfolio.objects.create(
                name=f'b23_{status}', status=status
            )
            with self.assertRaises(ImmutableVersionError):
                portfolio.delete()
            self.assertTrue(Portfolio.objects.filter(pk=portfolio.pk).exists())

    def test_queryset_delete_non_draft_blocked(self):
        portfolio = Portfolio.objects.create(name='b23_active', status='ACTIVE')
        with self.assertRaises(ImmutableVersionError):
            Portfolio.objects.filter(pk=portfolio.pk).delete()
        self.assertTrue(Portfolio.objects.filter(pk=portfolio.pk).exists())

    def test_queryset_delete_mixed_deletes_nothing(self):
        draft = Portfolio.objects.create(name='b23_mix_draft')
        active = Portfolio.objects.create(name='b23_mix_active', status='ACTIVE')
        with self.assertRaises(ImmutableVersionError):
            Portfolio.objects.filter(pk__in=[draft.pk, active.pk]).delete()
        self.assertEqual(
            Portfolio.objects.filter(pk__in=[draft.pk, active.pk]).count(), 2
        )

    def test_queryset_delete_all_draft_allowed(self):
        first = Portfolio.objects.create(name='b23_d1')
        second = Portfolio.objects.create(name='b23_d2')
        Portfolio.objects.filter(pk__in=[first.pk, second.pk]).delete()
        self.assertEqual(
            Portfolio.objects.filter(pk__in=[first.pk, second.pk]).count(), 0
        )

    def test_delete_with_memberships_remains_protected(self):
        strategy = Strategy.objects.create(key='b23_ms', name='b23_ms')
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1, config_snapshot={},
        )
        portfolio = Portfolio.objects.create(name='b23_with_members')
        PortfolioMembership.objects.create(
            portfolio=portfolio, strategy_version=version,
            weight_pct=Decimal('30.00'),
        )
        with self.assertRaises(ProtectedError):
            portfolio.delete()
        self.assertTrue(Portfolio.objects.filter(pk=portfolio.pk).exists())
