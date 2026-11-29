"""«Все пары» в Strategy Studio: сводная проверка и очередь walk-forward."""

import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import LabJob


class StudioAllPairsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='studio-all', password='secret', is_staff=True,
        )
        self.client.force_login(self.user)
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Paper', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True, is_active=True,
        )
        self.symbols = ('BTC/USDT:USDT', 'ETH/USDT:USDT', 'SOL/USDT:USDT')
        for s in self.symbols:
            TradingPair.objects.create(
                exchange=self.account, symbol=s, base_asset=s.split('/')[0],
                quote_asset='USDT', is_active=True,
            )
        self.cfg = {
            'id': 'all_pairs_test',
            'name': 'Все пары',
            'timeframe': '4h',
            'min_votes': 1,
            'rules': {'ema_trend': {'enabled': True, 'period': 50}},
        }

    def test_check_all_returns_one_row_per_pair(self):
        # Возвращаем разные значения по парам, чтобы проверить отсутствие подмены.
        def fake_live(cfg, pair, account=None, settings=None):
            return {'action': 'LONG' if pair.symbol.startswith('BTC') else 'HOLD',
                    'symbol': pair.symbol}

        def fake_bt(cfg, pair, limit=500):
            return {'ok': True, 'net_return_pct': 1.5, 'winrate_pct': 60.0,
                    'trades_count': 3}

        with patch(
            'apps.execution.mvp_views.StrategyStudioService.evaluate_live',
            side_effect=fake_live,
        ), patch(
            'apps.execution.mvp_views.StrategyStudioService.backtest',
            side_effect=fake_bt,
        ):
            resp = self.client.post('/api/studio/run/', data=json.dumps({
                'account_id': self.account.id,
                'symbol': '__all__',
                'strategy': self.cfg,
            }), content_type='application/json')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['all_pairs'])
        self.assertEqual(len(data['rows']), 3)
        self.assertEqual({r['symbol'] for r in data['rows']}, set(self.symbols))
        btc = next(r for r in data['rows'] if r['symbol'] == 'BTC/USDT:USDT')
        self.assertEqual(btc['action'], 'LONG')
        self.assertEqual(btc['net_return_pct'], 1.5)

    def test_walk_forward_all_uses_strategy_timeframe(self):
        from apps.strategies.studio import StrategyStudioService

        saved = StrategyStudioService.save_strategy({
            'name': 'Все пары 12h',
            'timeframe': '12h',
            'min_votes': 1,
            'rules': {'ema_trend': {'enabled': True, 'period': 50}},
        })
        resp = self.client.post('/api/studio/strategies/', data=json.dumps({
            'action': 'walk_forward',
            'symbol': '__all__',
            'id': saved['id'],
            'account_id': self.account.id,
        }), content_type='application/json')

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['jobs']), 3)
        jobs = LabJob.objects.filter(id__in=data['jobs'], kind='research_wf')
        self.assertEqual(jobs.count(), 3)
        self.assertEqual(
            {j.params_json['symbol'] for j in jobs}, set(self.symbols),
        )
        self.assertEqual({j.params_json['timeframe'] for j in jobs}, {'12h'})
