"""Автоматический отбор и ротация пар по качеству walk-forward."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY
from apps.strategies.models import BacktestResult


class PairRotationTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='rotation', password='secret')
        self.account = ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        gs = SystemGlobalSettings.get_settings()
        gs.research_top_pairs = 2
        gs.save(update_fields=['research_top_pairs'])

    def _pair(self, symbol):
        return TradingPair.objects.create(
            exchange=self.account, symbol=symbol, base_asset=symbol.split('/')[0],
            quote_asset='USDT', is_active=True,
        )

    def _result(self, pair, oos, dd, dsr, ago_hours=1, status='PASSED'):
        row = BacktestResult.objects.create(
            pair=pair, strategy='studio_rules', timeframe='4h',
            status=status, oos_net_return_pct=Decimal(str(oos)),
            oos_max_drawdown_pct=Decimal(str(dd)),
            deflated_sharpe=Decimal(str(dsr)),
            deflated_sharpe_multiplicity=Decimal(str(dsr)),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            engine_version='wf-v1',
        )
        BacktestResult.objects.filter(id=row.id).update(
            created_at=timezone.now() - timedelta(hours=ago_hours),
        )
        return row

    def test_high_drawdown_pair_is_not_selected(self):
        from apps.strategies.pair_rotation import PairRotationService

        good = self._pair('GOOD/USDT')
        risky = self._pair('RISKY/USDT')
        self._result(good, 50, 10, 0.95)
        self._result(risky, 60, 25, 0.96)

        res = PairRotationService.rank(self.account)

        self.assertIn('GOOD/USDT', res['selected'])
        self.assertNotIn('RISKY/USDT', res['selected'])

    def test_stale_result_is_not_selected(self):
        from apps.strategies.pair_rotation import PairRotationService

        fresh = self._pair('FRESH/USDT')
        stale = self._pair('STALE/USDT')
        self._result(fresh, 35, 9, 0.96)
        self._result(stale, 40, 8, 0.97, ago_hours=24 * 10)

        res = PairRotationService.rank(self.account)

        self.assertIn('FRESH/USDT', res['selected'])
        self.assertNotIn('STALE/USDT', res['selected'])

    def test_weak_previous_selection_is_kept_when_too_few_candidates(self):
        from apps.strategies.pair_rotation import PairRotationService, PairRanking

        weak = self._pair('WEAK/USDT')
        PairRanking.objects.create(
            account=self.account, pair=weak, selected=True, score=0.5,
        )
        self._result(weak, 5, 15, 0.7)

        res = PairRotationService.rank(self.account)

        self.assertEqual(res['selected'], [])
        weak.refresh_from_db()
        self.assertTrue(weak.is_active)
