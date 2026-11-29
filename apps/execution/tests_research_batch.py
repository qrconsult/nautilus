"""Пакетный запуск walk-forward: «Все пары» и «Все таймфреймы»."""

from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import LabJob


class ResearchBatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='research-batch', password='secret', is_staff=True,
        )
        self.client.force_login(self.user)
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Paper', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True, is_active=True,
        )
        self.pairs = [
            TradingPair.objects.create(
                exchange=self.account, symbol=s, base_asset=s.split('/')[0],
                quote_asset='USDT', is_active=True,
            )
            for s in ('BTC/USDT:USDT', 'ETH/USDT:USDT')
        ]

    def test_all_pairs_and_all_timeframes_enqueues_every_combination(self):
        # Ожидается 2 пары × 4 таймфрейма = 8 отдельных задач.
        resp = self.client.post('/research/', {
            'account_id': self.account.id,
            'action': 'run_backtest',
            'symbol': '__all__',
            'timeframe': '__all__',
            'train_days': 90,
            'test_days': 30,
            'step_days': 30,
        })
        self.assertEqual(resp.status_code, 302)
        jobs = LabJob.objects.filter(kind='research_wf')
        self.assertEqual(jobs.count(), 8)
        self.assertEqual(
            {j.params_json['symbol'] for j in jobs},
            {'BTC/USDT:USDT', 'ETH/USDT:USDT'},
        )
        self.assertEqual(
            {j.params_json['timeframe'] for j in jobs},
            {'1h', '4h', '12h', '1d'},
        )

    def test_batch_redirect_keeps_gate_pair_and_selected_timeframe(self):
        resp = self.client.post('/research/', {
            'account_id': self.account.id,
            'action': 'run_backtest',
            'symbol': '__all__',
            'timeframe': '__all__',
        })
        self.assertEqual(resp.status_code, 302)
        location = resp['Location']
        self.assertIn('timeframe=__all__', location)
        self.assertIn('gate_symbol=', location)

        page = self.client.get(location)
        self.assertEqual(page.status_code, 200)
        pair = page.context['pair']
        self.assertIsNotNone(pair)
        self.assertIn(pair.symbol, ('BTC/USDT:USDT', 'ETH/USDT:USDT'))

    def test_single_pair_with_all_timeframes_enqueues_four_jobs(self):
        resp = self.client.post('/research/', {
            'account_id': self.account.id,
            'action': 'run_backtest',
            'symbol': 'BTC/USDT:USDT',
            'timeframe': '__all__',
        })
        self.assertEqual(resp.status_code, 302)
        jobs = LabJob.objects.filter(kind='research_wf')
        self.assertEqual(jobs.count(), 4)
        self.assertEqual({j.params_json['symbol'] for j in jobs}, {'BTC/USDT:USDT'})
        self.assertEqual(
            {j.params_json['timeframe'] for j in jobs},
            {'1h', '4h', '12h', '1d'},
        )
