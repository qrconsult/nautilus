"""Ротация пар раз в сутки в фоновом планировщике."""

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount


MODULE = 'apps.market_data.management.commands.run_scheduler'
RANK = 'apps.strategies.pair_rotation.PairRotationService.rank'


class DailyRotationTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='sched', password='secret')
        ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
    @patch(RANK)
    @patch(f'{MODULE}.time.monotonic', return_value=1000.0)
    @patch(f'{MODULE}._LAST_ROTATION_TS', None)
    def test_rotation_runs_once_per_day(self, unused_clock, mock_rank):
        from apps.market_data.management.commands import run_scheduler

        run_scheduler.maybe_rotate_pairs()
        run_scheduler.maybe_rotate_pairs()
        self.assertEqual(mock_rank.call_count, 1)

        with patch(f'{MODULE}.time.monotonic', return_value=1000.0 + 86401.0):
            run_scheduler.maybe_rotate_pairs()
        self.assertEqual(mock_rank.call_count, 2)
