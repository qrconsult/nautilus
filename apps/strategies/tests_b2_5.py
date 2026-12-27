"""B2-5 focused tests: M3 ERC and M4 minimum variance (proposal §6.4
vectors, decision record B2-OD-4) from the B2-0 observation source.

M5 maximum diversification is NOT covered: its declared algorithm does not
reproduce its declared test vector (specification contradiction, see the
B2-5 report). Pure computation only: no DB writes of allocations, no
PortfolioService. Test database only; no LIVE/scheduler.
"""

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
    ConstraintViolationError,
    InsufficientOverlapError,
    ZeroVarianceError,
    _erc_coordinate_descent,
    _mat_vec,
    erc_weights,
    inverse_volatility_weights,
    min_variance_weights,
    m3_erc_from_versions,
    m4_min_variance_from_versions,
    regularize_cov,
)

MIN_W = Decimal('0.05')
MAX_W = Decimal('0.40')


def make_cov(sigmas, R):
    n = len(sigmas)
    return [
        [sigmas[i] * R[i][j] * sigmas[j] for j in range(n)] for i in range(n)
    ]


def diag_cov(sigmas):
    n = len(sigmas)
    return [
        [sigmas[i] ** 2 if i == j else 0.0 for j in range(n)] for i in range(n)
    ]


class M3ErcVectorTests(SimpleTestCase):
    def test_m3_pass_vector_erc_not_inverse_vol(self):
        # proposal §6.4: σ=(0.022,0.024,0.028), R as declared.
        sig = [0.022, 0.024, 0.028]
        R = [[1, 0.1, -0.05], [0.1, 1, 0.2], [-0.05, 0.2, 1]]
        cov_reg = regularize_cov(make_cov(sig, R))
        weights = erc_weights(
            cov_reg, min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(
            weights, [Decimal('0.3900'), Decimal('0.3163'), Decimal('0.2937')]
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))
        # ERC ≠ inverse-vol under non-zero covariance.
        inv_vol = inverse_volatility_weights(
            [Decimal(str(s)) for s in sig], min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(
            inv_vol, [Decimal('0.3700'), Decimal('0.3392'), Decimal('0.2908')]
        )
        self.assertNotEqual(weights, inv_vol)

    def test_m3_equal_risk_contributions(self):
        # Unrounded solution: w_i·(Σw)_i equal (≈ 7.6604e-05, tol 1e-8).
        sig = [0.022, 0.024, 0.028]
        R = [[1, 0.1, -0.05], [0.1, 1, 0.2], [-0.05, 0.2, 1]]
        cov_reg = regularize_cov(make_cov(sig, R))
        raw = _erc_coordinate_descent(cov_reg)
        total = sum(raw)
        wn = [x / total for x in raw]
        sw = _mat_vec(cov_reg, wn)
        rc = [wn[i] * sw[i] for i in range(3)]
        for value in rc:
            self.assertAlmostEqual(value, 7.6604e-05, delta=1e-8)
        self.assertLess(max(rc) - min(rc), 1e-8)

    def test_m3_fail_vector(self):
        # σ=(0.02,0.03,0.04), ρ=0.5 equicorr → ERC w1 ≈ 0.4615 > 0.40.
        sig = [0.02, 0.03, 0.04]
        R = [[1, 0.5, 0.5], [0.5, 1, 0.5], [0.5, 0.5, 1]]
        cov_reg = regularize_cov(make_cov(sig, R))
        with self.assertRaises(ConstraintViolationError):
            erc_weights(
                cov_reg, min_strategies=2, max_strategies=6,
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_m3_count_feasibility_n2(self):
        cov_reg = regularize_cov(diag_cov([0.02, 0.03]))
        with self.assertRaises(ConstraintViolationError):
            erc_weights(
                cov_reg, min_strategies=2, max_strategies=6, max_weight=MAX_W
            )


class M4MinVarianceVectorTests(SimpleTestCase):
    def test_m4_pass_interior_vector(self):
        # Σ = diag(0.026², 0.028², 0.032²) → w ∝ 1/σ².
        cov_reg = regularize_cov(diag_cov([0.026, 0.028, 0.032]))
        weights = min_variance_weights(
            cov_reg, min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(
            weights, [Decimal('0.3965'), Decimal('0.3418'), Decimal('0.2617')]
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))

    def test_m4_fail_active_boundary_vector(self):
        # Σ = diag(0.02², 0.03², 0.04²) → unconstrained w1 = 0.5902 > 0.40;
        # no automatic box projection/clipping → ConstraintViolationError.
        cov_reg = regularize_cov(diag_cov([0.02, 0.03, 0.04]))
        with self.assertRaises(ConstraintViolationError):
            min_variance_weights(
                cov_reg, min_strategies=2, max_strategies=6,
                min_weight=MIN_W, max_weight=MAX_W,
            )

    def test_m4_count_feasibility_n2(self):
        cov_reg = regularize_cov(diag_cov([0.02, 0.03]))
        with self.assertRaises(ConstraintViolationError):
            min_variance_weights(
                cov_reg, min_strategies=2, max_strategies=6, max_weight=MAX_W
            )


class M3M4DbTests(TestCase):
    """M3/M4 against real aligned StrategyReturnObservation rows."""

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(username='b25', password='x')
        account = ExchangeAccount.objects.create(
            user=user, name='B25', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        cls.pair = TradingPair.objects.create(
            symbol='B25/USDT:USDT', exchange=account, base_asset='B25',
        )
        cls.base_ts = timezone.now().replace(
            minute=0, second=0, microsecond=0
        )
        cls.versions = {}
        for key in ('b25_a', 'b25_b', 'b25_c', 'b25_d', 'b25_e'):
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

    def make_series(self, key, values):
        version, backtest = self.versions[key]
        for i, value in enumerate(values):
            StrategyReturnObservation.objects.create(
                strategy_version=version, backtest_result=backtest,
                pair=self.pair, timestamp=self.grid_ts(i), period='1h',
                net_return=value, equity_before=Decimal('100'),
                equity_after=Decimal('100'),
            )

    def version(self, key):
        return self.versions[key][0]

    def seed_portfolio(self):
        # Three deterministic 40-bar series with equal volatility (σ=0.02)
        # and zero pairwise correlation over full periods: the aligned
        # covariance is diagonal, so ERC / min-variance weights stay near
        # equal and inside [0.05, 0.40].
        self.make_series(
            'b25_a', [Decimal('0.020') if i % 2 == 0 else Decimal('-0.020')
                      for i in range(40)]
        )
        pattern_b = [Decimal('0.020'), Decimal('0.020'),
                     Decimal('-0.020'), Decimal('-0.020')]
        self.make_series('b25_b', [pattern_b[i % 4] for i in range(40)])
        pattern_c = [Decimal('0.020'), Decimal('-0.020'),
                     Decimal('-0.020'), Decimal('0.020')]
        self.make_series('b25_c', [pattern_c[i % 4] for i in range(40)])

    def test_m3_db_pass_deterministic(self):
        self.seed_portfolio()
        keys = ('b25_a', 'b25_b', 'b25_c')
        ordered, weights = m3_erc_from_versions(
            [self.version(k) for k in keys], min_strategies=2,
            max_strategies=6, min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))
        for w in weights:
            self.assertGreaterEqual(w, MIN_W)
            self.assertLessEqual(w, MAX_W)
        self.assertEqual(
            [v.strategy.key for v in ordered], list(keys)
        )
        _, weights_reversed = m3_erc_from_versions(
            [self.version(k) for k in reversed(keys)], min_strategies=2,
            max_strategies=6, min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(weights_reversed, weights)

    def test_m4_db_pass(self):
        self.seed_portfolio()
        _, weights = m4_min_variance_from_versions(
            [self.version(k) for k in ('b25_a', 'b25_b', 'b25_c')],
            min_strategies=2, max_strategies=6,
            min_weight=MIN_W, max_weight=MAX_W,
        )
        self.assertEqual(sum(weights), Decimal('1.0000'))
        for w in weights:
            self.assertGreaterEqual(w, MIN_W)
            self.assertLessEqual(w, MAX_W)

    def test_m3_db_insufficient_common_observations(self):
        self.seed_portfolio()
        self.make_series('b25_e', [Decimal('0.01') * (i + 1) for i in range(10)])
        with self.assertRaises(InsufficientOverlapError):
            m3_erc_from_versions(
                [self.version(k) for k in ('b25_a', 'b25_b', 'b25_e')],
                min_strategies=2, max_strategies=6, max_weight=MAX_W,
            )

    def test_m4_db_zero_variance(self):
        self.seed_portfolio()
        self.make_series('b25_d', [Decimal('0.001')] * 40)
        with self.assertRaises(ZeroVarianceError):
            m4_min_variance_from_versions(
                [self.version(k) for k in ('b25_a', 'b25_b', 'b25_d')],
                min_strategies=2, max_strategies=6, max_weight=MAX_W,
            )

    def test_m3_db_n2_infeasible(self):
        self.seed_portfolio()
        with self.assertRaises(ConstraintViolationError):
            m3_erc_from_versions(
                [self.version('b25_a'), self.version('b25_b')],
                min_strategies=2, max_strategies=6, max_weight=MAX_W,
            )
