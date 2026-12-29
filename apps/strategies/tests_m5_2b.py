"""M5-2B standalone mathematical and B2-0 data contract tests.

The tests use only in-memory mathematical fixtures and Django's test database.
No allocation, order, scheduler, LIVE or production operation is performed.
"""

import inspect
import math
from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone as dj_timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies import observation_windows
import apps.strategies.portfolio_m5 as portfolio_m5
from apps.strategies.oos_test_helpers import make_sealed_source

from apps.strategies.portfolio_alloc import (
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
)
from apps.strategies.portfolio_m5 import (
    _ObservationRow,
    _check_feasibility,
    _compute_from_covariance,
    _coordinate_ascent,
    _dr_std,
    _exact_covariance,
    _inner_join_windows,
    _ldlt_positive_definite,
    _load_version_window,
    _order_participants,
    _regularize_exact,
    _round_largest_remainder_exact,
    _select_pair_candidate,
    _sigmas_from_covariance,
    _valid_pair_candidates,
    _validate_rounded,
    m5_weights_from_versions,
)


def F(value):
    return Fraction(Decimal(value))


def fixture_covariance():
    return [
        [F('0.0004'), F('0.0003'), F('0.0004')],
        [F('0.0003'), F('0.0009'), F('0.0006')],
        [F('0.0004'), F('0.0006'), F('0.0016')],
    ]


def assert_decimal_close(testcase, actual, expected, tolerance='1e-12'):
    testcase.assertLess(
        abs(actual - Decimal(expected)), Decimal(tolerance),
        f'{actual} != {expected}',
    )


class M5MathTests(SimpleTestCase):
    def test_fixture_reproduces_raw_rounded_vector_and_pass_count(self):
        result = _compute_from_covariance(fixture_covariance())
        self.assertEqual(
            result.raw_weights,
            (Fraction(5999, 15000), Fraction(5183, 15000), Fraction(1909, 7500)),
        )
        self.assertEqual(
            result.weights,
            (Decimal('0.4000'), Decimal('0.3455'), Decimal('0.2545')),
        )
        self.assertEqual(result.passes, 456)
        assert_decimal_close(self, result.dr_std, '1.222795422629088')
        assert_decimal_close(self, result.raw_dr_std, '1.222791342209576')
        self.assertEqual(sum(result.weights), Decimal('1.0000'))

    def test_equal_weight_baseline_uses_standard_dr_and_regularization(self):
        covariance = fixture_covariance()
        regularized = _regularize_exact(covariance)
        sigmas = _sigmas_from_covariance(covariance)
        actual = _dr_std([Fraction(1, 3)] * 3, sigmas, regularized)
        assert_decimal_close(self, actual, '1.213556442738960')
        inverse = Decimal(1) / actual
        self.assertNotEqual(actual, inverse)

    def test_exact_covariance_uses_ddof_zero_and_fraction_arithmetic(self):
        rows = [
            (
                Decimal((i % 5) - 2) / Decimal(1000),
                Decimal((i % 3) - 1) / Decimal(1000),
            )
            for i in range(30)
        ]
        actual = _exact_covariance(rows)
        exact_rows = [[Fraction(value) for value in row] for row in rows]
        n = 2
        t = len(exact_rows)
        means = [
            sum((row[i] for row in exact_rows), Fraction(0)) / t
            for i in range(n)
        ]
        expected = [
            [
                sum(
                    (
                        (row[i] - means[i]) * (row[j] - means[j])
                        for row in exact_rows
                    ),
                    Fraction(0),
                ) / t
                for j in range(n)
            ]
            for i in range(n)
        ]
        self.assertEqual(actual, expected)
        self.assertNotEqual(actual[0][0], expected[0][0] * Fraction(30, 29))

    def test_covariance_fail_closed_inputs(self):
        with self.assertRaises(InsufficientOverlapError):
            _exact_covariance([(Decimal('0.01'), Decimal('0.02'))] * 29)
        with self.assertRaises(ZeroVarianceError):
            _exact_covariance([(Decimal('0.01'), Decimal('0.02'))] * 30)
        for bad in (Decimal('NaN'), Decimal('Infinity'), 0.01):
            rows = [(Decimal('0.01'), Decimal('0.02'))] * 30
            rows[0] = (bad, Decimal('0.02'))
            with self.assertRaises(InvalidObservationError):
                _exact_covariance(rows)

    def test_singular_raw_covariance_is_rejected_even_if_regularized_is_pd(self):
        singular = [
            [Fraction(1), Fraction(1), Fraction(0)],
            [Fraction(1), Fraction(1), Fraction(0)],
            [Fraction(0), Fraction(0), Fraction(1)],
        ]
        self.assertFalse(_ldlt_positive_definite(singular))
        self.assertTrue(_ldlt_positive_definite(_regularize_exact(singular)))
        with self.assertRaises(InvalidObservationError):
            _compute_from_covariance(singular)

    def test_negative_diagonal_is_invalid_observation_not_zero_variance(self):
        matrix = [
            [Fraction(-1), Fraction(0), Fraction(0)],
            [Fraction(0), Fraction(1), Fraction(0)],
            [Fraction(0), Fraction(0), Fraction(1)],
        ]
        with self.assertRaises(InvalidObservationError):
            _sigmas_from_covariance(matrix)
        with self.assertRaises(InvalidObservationError):
            _compute_from_covariance(matrix)

    def test_feasibility_checks_both_bounds(self):
        _check_feasibility(3)
        with self.assertRaises(ConstraintViolationError):
            _check_feasibility(2)
        with self.assertRaises(ConstraintViolationError):
            _check_feasibility(21)

    def test_non_normalizing_largest_remainder_and_ties(self):
        self.assertEqual(
            _round_largest_remainder_exact([Fraction(1, 3)] * 3),
            [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')],
        )
        raw = [Fraction(5999, 15000), Fraction(5183, 15000), Fraction(1909, 7500)]
        self.assertEqual(
            _round_largest_remainder_exact(raw),
            [Decimal('0.4000'), Decimal('0.3455'), Decimal('0.2545')],
        )
        with self.assertRaises(ConstraintViolationError):
            _round_largest_remainder_exact([Fraction(1, 2), Fraction(1, 3)])

    def test_post_rounding_validator_never_repairs_invalid_vectors(self):
        _validate_rounded([Decimal('0.4000'), Decimal('0.3455'), Decimal('0.2545')])
        for invalid in (
            [Decimal('0.4000'), Decimal('0.3455'), Decimal('0.2544')],
            [Decimal('0.4100'), Decimal('0.3455'), Decimal('0.2445')],
            [Decimal('0.0400'), Decimal('0.4000'), Decimal('0.5600')],
        ):
            with self.assertRaises(ConstraintViolationError):
                _validate_rounded(invalid)

    def test_pair_candidates_are_exact_and_bounds_are_not_clipped(self):
        weights = [F('0.4'), F('0.3'), F('0.3')]
        candidates = _valid_pair_candidates(
            weights, 0, 1, F('0.0001'), F('0.05'), F('0.4')
        )
        self.assertEqual(
            candidates,
            [[F('0.3999'), F('0.3001'), F('0.3')]],
        )
        weights = [F('0.05'), F('0.35'), F('0.30')]
        candidates = _valid_pair_candidates(
            weights, 0, 1, F('0.0001'), F('0.05'), F('0.4')
        )
        self.assertEqual(
            candidates,
            [[F('0.0501'), F('0.3499'), F('0.30')]],
        )

    def test_pair_ties_use_lexicographic_vector_and_equal_current_does_not_move(self):
        current = (Fraction(1, 3), Fraction(1, 3), Fraction(1, 3))
        first = (Fraction(2, 5), Fraction(1, 5), Fraction(2, 5))
        second = (Fraction(1, 5), Fraction(2, 5), Fraction(2, 5))
        values = {current: Decimal('1'), first: Decimal('1.2'), second: Decimal('1.2')}
        chosen, dr = _select_pair_candidate(
            current, [first, second], lambda vector: values[vector]
        )
        self.assertEqual(chosen, min(first, second))
        self.assertEqual(dr, Decimal('1.2'))
        chosen, dr = _select_pair_candidate(
            current, [first, second], lambda vector: Decimal('1')
        )
        self.assertEqual(chosen, current)
        self.assertEqual(dr, Decimal('1'))

    def test_coordinate_ascent_no_improvement_and_forced_limit(self):
        covariance = [
            [F('0.0004'), F('0.0002'), F('0.0002')],
            [F('0.0002'), F('0.0004'), F('0.0002')],
            [F('0.0002'), F('0.0002'), F('0.0004')],
        ]
        regularized = _regularize_exact(covariance)
        sigmas = _sigmas_from_covariance(covariance)
        raw, _, passes = _coordinate_ascent(regularized, sigmas)
        self.assertEqual(raw, [Fraction(1, 3)] * 3)
        self.assertEqual(passes, 1)
        with self.assertRaises(ConstraintViolationError) as ctx:
            _coordinate_ascent(
                _regularize_exact(fixture_covariance()),
                _sigmas_from_covariance(fixture_covariance()),
                max_passes=1,
            )
        self.assertEqual(str(ctx.exception), 'M5 did not converge within 1 passes')

    def test_positive_definiteness_boundary_cases(self):
        high_positive = [
            [Fraction(1), F('0.99'), F('0.99')],
            [F('0.99'), Fraction(1), F('0.99')],
            [F('0.99'), F('0.99'), Fraction(1)],
        ]
        self.assertTrue(_ldlt_positive_definite(high_positive))
        valid_negative = [
            [Fraction(1), F('-0.2'), Fraction(0)],
            [F('-0.2'), Fraction(1), F('0.1')],
            [Fraction(0), F('0.1'), Fraction(1)],
        ]
        self.assertTrue(_ldlt_positive_definite(valid_negative))
        invalid_negative = [
            [Fraction(1) if i == j else F('-0.5') for j in range(4)]
            for i in range(4)
        ]
        self.assertFalse(_ldlt_positive_definite(invalid_negative))
        near_singular = [
            [Fraction(1), Fraction(0)],
            [Fraction(0), Fraction(1, 10**12)],
        ]
        self.assertTrue(_ldlt_positive_definite(near_singular))

    def test_independent_direct_matrix_grid_and_continuous_reference(self):
        raw_covariance = fixture_covariance()
        covariance = _regularize_exact(raw_covariance)
        float_raw_cov = [[float(value) for value in row] for row in raw_covariance]
        float_cov = [[float(value) for value in row] for row in covariance]

        def direct_dr(weights):
            sigmas = [math.sqrt(float_raw_cov[i][i]) for i in range(3)]
            numerator = sum(weights[i] * sigmas[i] for i in range(3))
            quadratic = sum(
                weights[i] * float_cov[i][j] * weights[j]
                for i in range(3) for j in range(3)
            )
            return numerator / math.sqrt(quadratic)

        rounded = (0.4, 0.3455, 0.2545)
        self.assertAlmostEqual(
            direct_dr(rounded), 1.222795422629088, places=12
        )
        continuous_w1 = float(Fraction(608007, 1760029))
        continuous = (0.4, continuous_w1, 1.0 - 0.4 - continuous_w1)
        self.assertAlmostEqual(
            direct_dr(continuous), 1.222795425707342, places=12
        )
        best_dr = -1.0
        best_weights = None
        for first in range(50, 401):
            for second in range(50, 401):
                w0 = first / 1000
                w1 = second / 1000
                w2 = 1.0 - w0 - w1
                if w2 < 0.05 - 1e-12 or w2 > 0.40 + 1e-12:
                    continue
                value = direct_dr((w0, w1, w2))
                if value > best_dr:
                    best_dr = value
                    best_weights = (w0, w1, w2)
        self.assertIsNotNone(best_weights)
        for actual, expected in zip(best_weights, (0.4, 0.345, 0.255)):
            self.assertAlmostEqual(actual, expected, places=3)
        self.assertAlmostEqual(best_dr, 1.2227951421093273, places=9)

    def test_large_n_equal_volatility_has_deterministic_equal_weight_result(self):
        covariance = [
            [F('0.0004') if i == j else F('0.0002') for j in range(4)]
            for i in range(4)
        ]
        result = _compute_from_covariance(covariance)
        self.assertEqual(result.raw_weights, (Fraction(1, 4),) * 4)
        self.assertEqual(result.weights, (Decimal('0.2500'),) * 4)
        self.assertEqual(result.passes, 1)
        self.assertEqual(sum(result.weights), Decimal('1.0000'))

    def test_delta_sensitivity_is_visible(self):
        covariance = fixture_covariance()
        regularized = _regularize_exact(covariance)
        sigmas = _sigmas_from_covariance(covariance)
        default_raw, _, _ = _coordinate_ascent(regularized, sigmas)
        coarse_raw, _, _ = _coordinate_ascent(
            regularized, sigmas, delta=F('0.001')
        )
        self.assertNotEqual(default_raw, coarse_raw)

    def test_local_optimizer_limitation_is_documented(self):
        documentation = inspect.getdoc(portfolio_m5).lower()
        self.assertIn('global', documentation)
        self.assertIn('continuous', documentation)
        self.assertIn('local', documentation)

    def test_source_uses_only_b2_0_and_no_execution_or_service_import(self):
        source = inspect.getsource(portfolio_m5)
        self.assertIn('StrategyReturnObservation', source)
        self.assertNotIn('BacktestResult', source)
        self.assertNotIn('from apps.strategies.portfolio_service', source)
        self.assertNotIn('from apps.execution', source)

    def test_empty_participant_list_fails_closed(self):
        with self.assertRaises(ConstraintViolationError):
            _order_participants([])


class M5DbTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='m5', password='x')
        cls.account = ExchangeAccount.objects.create(
            user=cls.user, name='M5', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        cls.pair = TradingPair.objects.create(
            symbol='M5/USDT:USDT', exchange=cls.account, base_asset='M5',
        )
        cls.other_pair = TradingPair.objects.create(
            symbol='M5B/USDT:USDT', exchange=cls.account, base_asset='M5B',
        )
        cls.base_ts = dj_timezone.now().replace(
            minute=0, second=0, microsecond=0
        ) - timedelta(hours=800)

    def setUp(self):
        self.versions = {}

    def version(self, key):
        return self.versions[key][0]

    def make_rows(self, key, values, *, pair=None, start=0):
        pair = pair or self.pair
        timestamps = [
            self.base_ts + timedelta(hours=start + i)
            for i in range(len(values))
        ]
        existing = self.versions.get(key)
        version = existing[0] if existing else None
        version, result = make_sealed_source(
            pair=pair,
            strategy_key=key,
            returns=values,
            timestamps=timestamps,
            version=version,
        )
        if existing is None:
            self.versions[key] = (version, result)

    def make_pattern(self, key, offset=0, count=40, start=0):
        values = [
            Decimal(((i * 7 + offset * 3) % (11 + offset)) - 5) / Decimal(1000)
            for i in range(count)
        ]
        self.make_rows(key, values, start=start)

    def assert_no_sql_writes(self, queries):
        writes = [
            query['sql'] for query in queries.captured_queries
            if query['sql'].lstrip().upper().startswith(
                ('INSERT', 'UPDATE', 'DELETE')
            )
        ]
        self.assertEqual(writes, [])

    def test_public_api_is_deterministic_ordered_and_read_only(self):
        self.make_pattern('m5_a', 0)
        self.make_pattern('m5_b', 1)
        self.make_pattern('m5_c', 2)
        versions = [self.version(key) for key in ('m5_a', 'm5_b', 'm5_c')]
        with patch('apps.strategies.portfolio_service.PortfolioService.allocate') as allocate:
            with CaptureQueriesContext(connection) as queries:
                first = m5_weights_from_versions(list(reversed(versions)))
                second = m5_weights_from_versions(versions)
        allocate.assert_not_called()
        self.assert_no_sql_writes(queries)
        self.assertEqual(first.raw_weights, second.raw_weights)
        self.assertEqual(first.weights, second.weights)
        self.assertEqual(first.raw_dr_std, second.raw_dr_std)
        self.assertEqual(first.dr_std, second.dr_std)
        self.assertEqual(first.passes, second.passes)
        self.assertEqual(first.common_observations, second.common_observations)
        self.assertEqual(first.timestamps, second.timestamps)
        self.assertEqual(
            [version.strategy.key for version in first.ordered_versions],
            ['m5_a', 'm5_b', 'm5_c'],
        )
        self.assertEqual(sum(first.weights), Decimal('1.0000'))

    def test_latest_window_reads_721_and_excludes_oldest_row(self):
        self.make_rows(
            'm5_a', [Decimal('0.001') * (i % 4 + 1) for i in range(721)]
        )
        rows = _load_version_window(self.version('m5_a'))
        self.assertEqual(len(rows), 720)
        self.assertEqual(rows[0].timestamp, self.base_ts + timedelta(hours=1))
        self.assertEqual(rows[-1].timestamp, self.base_ts + timedelta(hours=720))

    def test_cutoff_timestamp_tie_fails_closed(self):
        self.make_rows(
            'm5_tie', [Decimal('0.001') * (i % 4 + 1) for i in range(720)]
        )
        self.make_rows('m5_tie', [Decimal('0.009')], pair=self.other_pair)
        with self.assertRaises(InvalidObservationError) as ctx:
            _load_version_window(self.version('m5_tie'))
        self.assertIs(type(ctx.exception), InvalidObservationError)
        self.assertNotIsInstance(ctx.exception, observation_windows.InvalidObservationError)

    def test_multiple_pairs_in_selected_window_fail_even_with_disjoint_timestamps(self):
        self.make_rows('m5_multi', [Decimal('0.001')] * 40)
        self.make_rows(
            'm5_multi', [Decimal('0.002')] * 40,
            pair=self.other_pair, start=100,
        )
        with self.assertRaises(InvalidObservationError):
            _load_version_window(self.version('m5_multi'))

    def test_pair_filter_selects_only_requested_pair(self):
        self.make_rows('m5_multi', [Decimal('0.001')] * 40)
        self.make_rows(
            'm5_multi', [Decimal('0.002')] * 40,
            pair=self.other_pair, start=100,
        )
        first = _load_version_window(
            self.version('m5_multi'), pair_id=self.pair.id
        )
        second = _load_version_window(
            self.version('m5_multi'), pair_id=self.other_pair.id
        )
        self.assertEqual(len(first), 40)
        self.assertEqual(len(second), 40)
        self.assertTrue(all(row.pair_id == self.pair.id for row in first))
        self.assertTrue(all(row.pair_id == self.other_pair.id for row in second))

    def test_pairs_outside_selected_window_are_not_mixed(self):
        self.make_rows(
            'm5_multi', [Decimal('0.001') * (i % 4 + 1) for i in range(720)],
        )
        self.make_rows(
            'm5_multi', [Decimal('0.009')], pair=self.other_pair, start=-1000,
        )
        # Multiple pair_ids on one version: pair_id=None fails closed.
        with self.assertRaises(InvalidObservationError):
            _load_version_window(self.version('m5_multi'))
        # Explicit pair_id selects only that pair; the other pair outside the
        # selected 720h window is not mixed in.
        rows = _load_version_window(
            self.version('m5_multi'), pair_id=self.pair.id
        )
        self.assertEqual(len(rows), 720)
        self.assertTrue(all(row.pair_id == self.pair.id for row in rows))

    def test_duplicate_timestamps_and_insufficient_join_fail_closed(self):
        row = _ObservationRow(
            timestamp=self.base_ts, net_return=Decimal('0.01'), pair_id=self.pair.id
        )
        with self.assertRaises(InvalidObservationError):
            _inner_join_windows([[row, row]])
        # Same end_ts, contiguous windows, but only 10 common observations.
        other = [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=20 + i),
                net_return=Decimal('0.02'), pair_id=self.pair.id,
            )
            for i in range(10)
        ]
        first = [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=i),
                net_return=Decimal('0.01'), pair_id=self.pair.id,
            )
            for i in range(30)
        ]
        with self.assertRaises(InsufficientOverlapError):
            _inner_join_windows([first, other])

    def test_mixed_end_ts_and_gapped_windows_rejected(self):
        first = [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=i),
                net_return=Decimal('0.01'), pair_id=self.pair.id,
            )
            for i in range(30)
        ]
        shifted = [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=5 + i),
                net_return=Decimal('0.01'), pair_id=self.pair.id,
            )
            for i in range(30)
        ]
        with self.assertRaises(InvalidObservationError):
            _inner_join_windows([first, shifted])
        gapped = first[:10] + first[11:]
        with self.assertRaises(InvalidObservationError):
            _inner_join_windows([gapped])

    def test_join_rejects_multiple_pairs_even_without_loader(self):
        mixed = [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=i),
                net_return=Decimal('0.01'), pair_id=self.pair.id,
            )
            for i in range(15)
        ] + [
            _ObservationRow(
                timestamp=self.base_ts + timedelta(hours=100 + i),
                net_return=Decimal('0.02'), pair_id=self.other_pair.id,
            )
            for i in range(15)
        ]
        with self.assertRaises(InvalidObservationError):
            _inner_join_windows([mixed])

    def test_participant_order_and_duplicate_detection(self):
        def version(key, number=1):
            return SimpleNamespace(
                strategy=SimpleNamespace(key=key), version_number=number
            )

        ordered = _order_participants([version('b'), version('A', 2), version('a')])
        self.assertEqual(
            [item.strategy.key for item in ordered], ['A', 'a', 'b']
        )
        with self.assertRaises(InvalidObservationError):
            _order_participants([version('a'), version('a')])

    def test_public_insufficient_zero_variance_and_singular_errors(self):
        for key in ('m5_a', 'm5_b', 'm5_c'):
            self.make_pattern(key, count=10)
        with self.assertRaises(InsufficientOverlapError):
            m5_weights_from_versions(
                [self.version(key) for key in ('m5_a', 'm5_b', 'm5_c')]
            )

    def test_public_zero_variance_error(self):
        for key, value in (('m5_a', '0.01'), ('m5_b', '0.02'), ('m5_c', '0.03')):
            self.make_rows(key, [Decimal(value)] * 40)
        with self.assertRaises(ZeroVarianceError):
            m5_weights_from_versions(
                [self.version(key) for key in ('m5_a', 'm5_b', 'm5_c')]
            )

    def test_public_singular_raw_covariance_error(self):
        base = [Decimal((i % 5) - 2) / Decimal(1000) for i in range(40)]
        self.make_rows('m5_a', base)
        self.make_rows('m5_b', [value * 2 for value in base])
        self.make_rows('m5_c', [value * 3 for value in base])
        with self.assertRaises(InvalidObservationError):
            m5_weights_from_versions(
                [self.version(key) for key in ('m5_a', 'm5_b', 'm5_c')]
            )

    def test_error_path_also_performs_no_sql_writes(self):
        self.make_rows('m5_multi', [Decimal('0.001')] * 40)
        self.make_rows(
            'm5_multi', [Decimal('0.002')] * 40,
            pair=self.other_pair, start=100,
        )
        with CaptureQueriesContext(connection) as queries:
            with self.assertRaises(InvalidObservationError):
                _load_version_window(self.version('m5_multi'))
        self.assert_no_sql_writes(queries)
