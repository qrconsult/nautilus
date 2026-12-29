"""Tests for the B2 portfolios UI stage (decision record §12.4 route):
read-only /portfolios/ page, operator allocation API (M1–M4 with explicit
confirmation and permission), portfolio-level PAPER API (compute-on-read,
no real orders, no DB writes) and overview portfolio KPIs.

Test database only: no production DB, no scheduler, no orders, no LIVE.
"""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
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
from apps.strategies.portfolio_paper import portfolio_kpis


class PortfoliosUiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u1', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='B', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='B/USDT:USDT', exchange=self.account, base_asset='B',
        )
        self.settings = SystemGlobalSettings.get_settings()
        self.base_ts = timezone.now().replace(
            minute=0, second=0, microsecond=0
        )
        self.portfolio = Portfolio.objects.create(
            name='P1', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=self.user,
        )

    def grant(self, *codenames):
        for codename in codenames:
            self.user.user_permissions.add(
                Permission.objects.get(codename=codename)
            )
        for cache in ('_perm_cache', '_user_perm_cache'):
            if hasattr(self.user, cache):
                delattr(self.user, cache)
        return self.user

    def make_version(self, key, status='PASSED'):
        strategy = Strategy.objects.create(key=key, name=key)
        version = StrategyVersion.objects.create(
            strategy=strategy, version_number=1, config_snapshot={},
            status=status,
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
            data_end=timezone.now(),
        )
        return version

    def make_versions(self, keys=('b_ui_a', 'b_ui_b', 'b_ui_c')):
        return [self.make_version(key) for key in keys]

    def add_memberships(self, versions, weights):
        return [
            PortfolioMembership.objects.create(
                portfolio=self.portfolio, strategy_version=version,
                weight_pct=Decimal(weight),
            )
            for version, weight in zip(versions, weights)
        ]

    def add_observations(self, versions):
        patterns = [
            [Decimal('0.020') if i % 2 == 0 else Decimal('-0.020')
             for i in range(40)],
            [[Decimal('0.020'), Decimal('0.020'),
              Decimal('-0.020'), Decimal('-0.020')][i % 4]
             for i in range(40)],
            [[Decimal('0.020'), Decimal('-0.020'),
              Decimal('-0.020'), Decimal('0.020')][i % 4]
             for i in range(40)],
        ]
        for version, values in zip(versions, patterns):
            backtest = version.backtest_results.first()
            for i, value in enumerate(values):
                StrategyReturnObservation.objects.create(
                    strategy_version=version, backtest_result=backtest,
                    pair=self.pair,
                    timestamp=self.base_ts - timedelta(hours=39 - i),
                    period='1h', net_return=value,
                    equity_before=Decimal('100'), equity_after=Decimal('100'),
                )

    def allocate_payload(self, versions, method='M1', confirm=True):
        return {
            'portfolio_id': self.portfolio.pk,
            'version_ids': [str(v.pk) for v in versions],
            'method': method,
            'confirm': confirm,
        }

    def post_allocate(self, payload):
        import json
        return self.client.post(
            '/api/portfolios/allocate/', data=json.dumps(payload),
            content_type='application/json',
        )

    # --- read-only page ---

    def test_anonymous_redirected_to_login(self):
        response = self.client.get('/portfolios/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_page_lists_portfolio_membership_and_event(self):
        versions = self.make_versions()
        self.add_memberships(versions, ['33.34', '33.33', '33.33'])
        PortfolioEvent.objects.create(
            portfolio=self.portfolio, event_type='ALLOCATION',
            old_value={}, new_value={'method': 'M1'}, reason='test',
        )
        self.client.force_login(self.user)
        response = self.client.get('/portfolios/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'P1')
        self.assertContains(response, 'b_ui_a')
        self.assertContains(response, 'ALLOCATION')
        items = response.context['items']
        weights = [
            str(m.weight_pct)
            for m in items[0]['portfolio'].memberships.all()
        ]
        self.assertEqual(weights, ['33.34', '33.33', '33.33'])

    # --- operator allocation API ---

    def test_allocate_requires_permission(self):
        versions = self.make_versions()
        self.client.force_login(self.user)
        response = self.post_allocate(self.allocate_payload(versions))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_allocate_requires_confirmation(self):
        self.grant('add_portfolio')
        versions = self.make_versions()
        self.client.force_login(self.user)
        response = self.post_allocate(
            self.allocate_payload(versions, confirm=False)
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_allocate_m1_success(self):
        self.grant('add_portfolio')
        versions = self.make_versions()
        self.client.force_login(self.user)
        response = self.post_allocate(self.allocate_payload(versions))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['method'], 'M1')
        self.assertEqual(
            data['weights_pct'], ['33.34', '33.33', '33.33']
        )
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    def test_allocate_m5_available(self):
        # M5 is now integrated in B2-7; allocate succeeds when observations
        # are sufficient and all gates pass.
        self.grant('add_portfolio')
        versions = self.make_versions()
        self.add_observations(versions)
        self.client.force_login(self.user)
        response = self.post_allocate(
            self.allocate_payload(versions, method='M5')
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['method'], 'M5')
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    def test_allocate_repeat_blocked(self):
        self.grant('add_portfolio')
        versions = self.make_versions()
        self.client.force_login(self.user)
        first = self.post_allocate(self.allocate_payload(versions))
        self.assertEqual(first.status_code, 200)
        second = self.post_allocate(self.allocate_payload(versions))
        self.assertEqual(second.status_code, 400)
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    # --- portfolio-level PAPER (compute-on-read) ---

    def seed_paper_portfolio(self):
        versions = self.make_versions()
        self.add_memberships(versions, ['33.34', '33.33', '33.33'])
        self.portfolio.total_allocated_pct = Decimal('100.00')
        self.portfolio.save(update_fields=['total_allocated_pct'])
        self.add_observations(versions)
        return versions

    def test_paper_snapshot_no_db_writes(self):
        self.seed_paper_portfolio()
        self.client.force_login(self.user)
        events_before = PortfolioEvent.objects.count()
        members_before = PortfolioMembership.objects.count()
        response = self.client.get(
            f'/api/portfolios/{self.portfolio.pk}/paper/'
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data['positions']), 3)
        self.assertEqual(len(data['trades']), 2)
        self.assertEqual(data['metrics']['periods'], 40)
        self.assertGreater(data['metrics']['end_equity'], 0)
        self.assertEqual(len(data['equity_curve']), 41)
        # compute-on-read: nothing was written
        self.assertEqual(PortfolioEvent.objects.count(), events_before)
        self.assertEqual(
            PortfolioMembership.objects.count(), members_before
        )

    def test_paper_empty_portfolio_error(self):
        self.client.force_login(self.user)
        response = self.client.get(
            f'/api/portfolios/{self.portfolio.pk}/paper/'
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('memberships', response.json()['error'])

    # --- overview KPIs ---

    def test_portfolio_kpis_helper(self):
        self.seed_paper_portfolio()
        kpis = portfolio_kpis()
        self.assertEqual(kpis['portfolios_count'], 1)
        self.assertEqual(kpis['allocated_count'], 1)
        self.assertEqual(kpis['paper_errors'], 0)
        self.assertGreater(kpis['paper_equity'], 0)
        self.assertEqual(kpis['total_allocated_pct'], Decimal('100.00'))

    def test_overview_includes_portfolio_kpi(self):
        self.seed_paper_portfolio()
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.client.force_login(self.user)
        response = self.client.get('/overview/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Портфели (B2)')

    # --- M-10 Phase B1b: dashboard passes request.user to portfolio_kpis ---

    def test_dashboard_passes_request_user_to_portfolio_kpis(self):
        """Dashboard must call portfolio_kpis(user=request.user).

        Deterministic: mocks portfolio_kpis to prove the call and the
        resulting context, without depending on downstream PAPER fixtures.
        """
        from unittest.mock import patch
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.client.force_login(self.user)
        with patch(
            'apps.strategies.portfolio_paper.portfolio_kpis'
        ) as mock_kpis:
            mock_kpis.return_value = {
                'portfolios_count': 0,
                'allocated_count': 0,
                'total_allocated_pct': Decimal('0'),
                'paper_equity': 0.0,
                'paper_pnl': 0.0,
                'paper_max_drawdown_pct': 0.0,
                'paper_errors': 0,
            }
            response = self.client.get('/overview/')
        self.assertEqual(response.status_code, 200)
        mock_kpis.assert_called_once()
        # Verify request.user was passed as the user argument
        call_kwargs = mock_kpis.call_args
        self.assertIn('user', call_kwargs[1])
        self.assertEqual(call_kwargs[1]['user'], self.user)
        # Verify the mocked KPIs made it into the context
        self.assertEqual(
            response.context['portfolio_kpis']['portfolios_count'], 0
        )

    # --- M-10 Phase A: owner-scoped access control ---

    def test_non_staff_sees_only_own_portfolios_in_list(self):
        """Non-staff user sees only portfolios they own in the list page."""
        other_user = User.objects.create_user(username='u2', password='x')
        other_portfolio = Portfolio.objects.create(
            name='P_other', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=other_user,
        )
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        self.client.force_login(self.user)
        response = self.client.get('/portfolios/')
        self.assertEqual(response.status_code, 200)
        items = response.context['items']
        portfolio_names = [item['portfolio'].name for item in items]
        self.assertIn('P1', portfolio_names)
        self.assertNotIn('P_other', portfolio_names)
        self.assertNotIn('P_legacy', portfolio_names)

    def test_staff_sees_all_portfolios_in_list(self):
        """Staff user sees all portfolios including legacy owner=NULL rows."""
        staff_user = User.objects.create_user(
            username='staff', password='x', is_staff=True,
        )
        other_user = User.objects.create_user(username='u2', password='x')
        Portfolio.objects.create(
            name='P_other', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=other_user,
        )
        Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        self.client.force_login(staff_user)
        response = self.client.get('/portfolios/')
        self.assertEqual(response.status_code, 200)
        items = response.context['items']
        portfolio_names = [item['portfolio'].name for item in items]
        self.assertIn('P1', portfolio_names)
        self.assertIn('P_other', portfolio_names)
        self.assertIn('P_legacy', portfolio_names)

    def test_non_staff_cannot_access_other_users_paper(self):
        """Non-staff gets 404 when accessing another user's portfolio PAPER."""
        other_user = User.objects.create_user(username='u2', password='x')
        other_portfolio = Portfolio.objects.create(
            name='P_other', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=other_user,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            f'/api/portfolios/{other_portfolio.pk}/paper/'
        )
        self.assertEqual(response.status_code, 404)

    def test_non_staff_cannot_access_legacy_null_paper(self):
        """Non-staff gets 404 when accessing legacy owner=NULL portfolio PAPER."""
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            f'/api/portfolios/{legacy_portfolio.pk}/paper/'
        )
        self.assertEqual(response.status_code, 404)

    def test_staff_can_access_any_paper(self):
        """Staff can access PAPER for any portfolio including legacy NULL.

        Deterministic: mocks portfolio_paper_snapshot so the test proves
        the owner gate allows staff, not downstream PAPER behavior.
        """
        from unittest.mock import patch
        staff_user = User.objects.create_user(
            username='staff', password='x', is_staff=True,
        )
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        self.client.force_login(staff_user)
        with patch(
            'apps.execution.portfolio_views.portfolio_paper_snapshot'
        ) as mock_snapshot:
            mock_snapshot.return_value = {'positions': [], 'metrics': {}}
            response = self.client.get(
                f'/api/portfolios/{legacy_portfolio.pk}/paper/'
            )
        self.assertEqual(response.status_code, 200)
        mock_snapshot.assert_called_once()

    def test_non_staff_cannot_allocate_other_users_portfolio(self):
        """Non-staff gets 404 when trying to allocate another user's portfolio."""
        self.grant('add_portfolio')
        other_user = User.objects.create_user(username='u2', password='x')
        other_portfolio = Portfolio.objects.create(
            name='P_other', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=other_user,
        )
        versions = self.make_versions()
        self.client.force_login(self.user)
        payload = {
            'portfolio_id': other_portfolio.pk,
            'version_ids': [str(v.pk) for v in versions],
            'method': 'M1',
            'confirm': True,
        }
        response = self.post_allocate(payload)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_non_staff_cannot_allocate_legacy_null_portfolio(self):
        """Non-staff gets 404 when trying to allocate legacy owner=NULL portfolio."""
        self.grant('add_portfolio')
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        versions = self.make_versions()
        self.client.force_login(self.user)
        payload = {
            'portfolio_id': legacy_portfolio.pk,
            'version_ids': [str(v.pk) for v in versions],
            'method': 'M1',
            'confirm': True,
        }
        response = self.post_allocate(payload)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_staff_can_allocate_any_portfolio(self):
        """Staff with permission can allocate any portfolio including legacy NULL.

        Deterministic: mocks PortfolioService.allocate so the test proves
        the owner gate allows staff, not downstream B2 validation.
        """
        from unittest.mock import patch
        staff_user = User.objects.create_user(
            username='staff', password='x', is_staff=True,
        )
        staff_user.user_permissions.add(
            Permission.objects.get(codename='add_portfolio')
        )
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        versions = self.make_versions()
        self.client.force_login(staff_user)
        payload = {
            'portfolio_id': legacy_portfolio.pk,
            'version_ids': [str(v.pk) for v in versions],
            'method': 'M1',
            'confirm': True,
        }
        with patch(
            'apps.execution.portfolio_views.PortfolioService'
        ) as mock_service:
            mock_event = type('obj', (object,), {'pk': 1})()
            mock_service.allocate.return_value = {
                'method': 'M1',
                'weights_pct': [Decimal('50.00'), Decimal('50.00')],
                'event': mock_event,
            }
            response = self.post_allocate(payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        mock_service.allocate.assert_called_once()
        # Verify actor was passed as the staff user
        call_kwargs = mock_service.allocate.call_args
        self.assertEqual(call_kwargs[1]['actor'], staff_user)

    def test_service_allocate_rejects_actor_owner_mismatch(self):
        """Direct PortfolioService.allocate rejects actor/owner mismatch."""
        from apps.strategies.portfolio_service import PortfolioService
        from apps.strategies.portfolio_alloc import ConstraintViolationError
        other_user = User.objects.create_user(username='u2', password='x')
        versions = self.make_versions()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(
                self.portfolio, versions, 'M1', actor=other_user,
            )
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_service_allocate_rejects_actor_none_for_owned(self):
        """Direct PortfolioService.allocate rejects actor=None for owned portfolio."""
        from apps.strategies.portfolio_service import PortfolioService
        from apps.strategies.portfolio_alloc import ConstraintViolationError
        versions = self.make_versions()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(
                self.portfolio, versions, 'M1', actor=None,
            )
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_service_allocate_rejects_non_staff_for_legacy_null(self):
        """Direct PortfolioService.allocate rejects non-staff for legacy NULL portfolio."""
        from apps.strategies.portfolio_service import PortfolioService
        from apps.strategies.portfolio_alloc import ConstraintViolationError
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        versions = self.make_versions()
        with self.assertRaises(ConstraintViolationError):
            PortfolioService.allocate(
                legacy_portfolio, versions, 'M1', actor=self.user,
            )
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_service_allocate_allows_staff_for_legacy_null(self):
        """Direct PortfolioService.allocate allows staff on legacy NULL portfolio.

        Deterministic: mocks downstream B2 validation so the test proves
        the owner gate allows staff, not downstream behavior.
        """
        from unittest.mock import patch
        from apps.strategies.portfolio_service import PortfolioService
        staff_user = User.objects.create_user(
            username='staff', password='x', is_staff=True,
        )
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        versions = self.make_versions()
        with patch.object(
            PortfolioService, '_validate_observations'
        ), patch.object(
            PortfolioService, '_compute_weights'
        ) as mock_compute, patch.object(
            PortfolioService, '_check_uniqueness'
        ):
            mock_compute.return_value = (
                [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')],
                {},
            )
            # Also mock the StrategyLifecycleService evidence check
            with patch(
                'apps.strategies.portfolio_service.StrategyLifecycleService'
            ):
                result = PortfolioService.allocate(
                    legacy_portfolio, versions, 'M1', actor=staff_user,
                )
        self.assertEqual(result['method'], 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 3)

    def test_service_allocate_allows_actor_none_for_legacy_null(self):
        """Trusted internal path: actor=None allowed on legacy NULL portfolio.

        Deterministic: mocks downstream B2 validation so the test proves
        the owner gate allows the trusted internal actor=None path.
        """
        from unittest.mock import patch
        from apps.strategies.portfolio_service import PortfolioService
        legacy_portfolio = Portfolio.objects.create(
            name='P_legacy', const_weight_max=Decimal('0.40'),
            min_strategies=2, max_strategies=6, owner=None,
        )
        versions = self.make_versions()
        with patch.object(
            PortfolioService, '_validate_observations'
        ), patch.object(
            PortfolioService, '_compute_weights'
        ) as mock_compute, patch.object(
            PortfolioService, '_check_uniqueness'
        ):
            mock_compute.return_value = (
                [Decimal('0.3334'), Decimal('0.3333'), Decimal('0.3333')],
                {},
            )
            with patch(
                'apps.strategies.portfolio_service.StrategyLifecycleService'
            ):
                result = PortfolioService.allocate(
                    legacy_portfolio, versions, 'M1', actor=None,
                )
        self.assertEqual(result['method'], 'M1')
        self.assertEqual(PortfolioMembership.objects.count(), 3)
        # Event should record empty actor for trusted internal path
        event = PortfolioEvent.objects.get()
        self.assertEqual(event.new_value['actor'], '')
