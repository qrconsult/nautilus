import re

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import resolve

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import SignalIdea, TradeProposal
from apps.market_data.liquidity_hunter.models import LiquidityHunterEvent
from apps.market_data.models import (
    MoveBookSnapshot,
    MoveEvent,
    MoveFeatureSnapshot,
)
from apps.strategies.models import (
    BacktestResult,
    LabJob,
    Portfolio,
    Strategy,
    StrategyVersion,
    StudioStrategy,
)


class ControlCenterAccessTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            'cc_staff', password='x', is_staff=True)
        self.user = User.objects.create_user('cc_user', password='x')

    def test_anonymous_redirects_to_login(self):
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/login/', resp['Location'])

    def test_staff_gets_200(self):
        self.client.force_login(self.staff)
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Control Center')

    def test_regular_user_forbidden(self):
        self.client.force_login(self.user)
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 403)

    def test_non_get_methods_not_allowed(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post('/control/').status_code, 405)
        self.assertEqual(self.client.put('/control/').status_code, 405)
        self.assertEqual(self.client.patch('/control/').status_code, 405)
        self.assertEqual(self.client.delete('/control/').status_code, 405)


class ControlCenterReadOnlyTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            'cc_staff_ro', password='x', is_staff=True)
        self.client.force_login(self.staff)

    @staticmethod
    def _snapshot():
        return {
            'SystemGlobalSettings': SystemGlobalSettings.objects.count(),
            'ExchangeAccount': ExchangeAccount.objects.count(),
            'TradingPair': TradingPair.objects.count(),
            'StudioStrategy': StudioStrategy.objects.count(),
            'LabJob': LabJob.objects.count(),
            'BacktestResult': BacktestResult.objects.count(),
            'SignalIdea': SignalIdea.objects.count(),
            'SignalVerdict': SignalVerdict.objects.count(),
            'TradeProposal': TradeProposal.objects.count(),
            'MoveEvent': MoveEvent.objects.count(),
            'Portfolio': Portfolio.objects.count(),
        }

    def test_get_creates_no_rows_and_marks_unavailable(self):
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)
        before = self._snapshot()
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'UNAVAILABLE')
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)

    def test_get_does_not_modify_existing_settings(self):
        gs = SystemGlobalSettings.objects.create()
        gs.refresh_from_db()
        fields = (
            'updated_at', 'strategy_mode', 'execution_mode', 'allow_live_trading',
            'require_research_approval', 'min_deflated_sharpe', 'min_oos_trades',
            'max_oos_drawdown_pct', 'research_max_age_days',
        )
        before = {f: getattr(gs, f) for f in fields}
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        gs.refresh_from_db()
        self.assertEqual({f: getattr(gs, f) for f in fields}, before)
        self.assertEqual(SystemGlobalSettings.objects.count(), 1)

    def test_internal_links_resolve(self):
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        hrefs = {
            h for h in re.findall(r'href="(/[^"#]*)"', html)
            if not h.startswith('/static/')
        }
        self.assertTrue(hrefs)
        for href in hrefs:
            path = href.split('?', 1)[0]
            resolve(path)  # raises Resolver404 -> test failure

    def test_links_include_new_staff_sections(self):
        resp = self.client.get('/control/')
        html = resp.content.decode('utf-8')
        for path in ('/data-quality/', '/strategy-management/',
                     '/pump-hunter/', '/asset-risk/'):
            self.assertIn(path, html)

    def test_result_blockers_reported_on_empty_db(self):
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        blockers = resp.context['blockers']
        self.assertTrue(blockers)
        titles = {b['title'] for b in blockers}
        self.assertIn('Рыночные данные неактуальны или отсутствуют', titles)
        self.assertIn('Компоненты сбора/снимков не дают данных', titles)
        self.assertIn('Нет активных Studio-стратегий', titles)
        self.assertIn('B1 lifecycle: нет Strategy / StrategyVersion', titles)
        self.assertIn('Настройки системы недоступны (SystemGlobalSettings)', titles)
        self.assertContains(resp, 'BLOCKER')
        self.assertContains(resp, 'Причины, по которым система не может выдать результат')

    def test_result_blockers_read_only(self):
        before = {
            'Strategy': Strategy.objects.count(),
            'StrategyVersion': StrategyVersion.objects.count(),
            'LiquidityHunterEvent': LiquidityHunterEvent.objects.count(),
            'MoveBookSnapshot': MoveBookSnapshot.objects.count(),
            'MoveFeatureSnapshot': MoveFeatureSnapshot.objects.count(),
            'SystemGlobalSettings': SystemGlobalSettings.objects.count(),
        }
        resp = self.client.get('/control/')
        self.assertEqual(resp.status_code, 200)
        after = {
            'Strategy': Strategy.objects.count(),
            'StrategyVersion': StrategyVersion.objects.count(),
            'LiquidityHunterEvent': LiquidityHunterEvent.objects.count(),
            'MoveBookSnapshot': MoveBookSnapshot.objects.count(),
            'MoveFeatureSnapshot': MoveFeatureSnapshot.objects.count(),
            'SystemGlobalSettings': SystemGlobalSettings.objects.count(),
        }
        self.assertEqual(before, after)
