import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.strategies.models import StudioStrategy
from apps.strategies.studio import DEFAULT_STRATEGIES, StrategyStudioService, config_hash


class StrategyStudioTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='studio_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        start = now - timedelta(hours=4 * 260)
        price = 50000.0
        objs = []
        for i in range(250):
            ts = start + timedelta(hours=4 * i)
            drift = 180.0 if (i % 14) < 9 else -130.0
            o = price
            c = max(1000.0, price + drift)
            h = max(o, c) + 120.0
            l = min(o, c) - 110.0
            objs.append(Candle(
                pair=self.pair, timeframe='4h', timestamp=ts,
                open=Decimal(f"{o:.2f}"), high=Decimal(f"{h:.2f}"),
                low=Decimal(f"{l:.2f}"), close=Decimal(f"{c:.2f}"),
                volume=Decimal('120.00'),
            ))
            price = c
        Candle.objects.bulk_create(objs)
        self.cfg = self.make_cfg()

    def make_cfg(self, name='Ensemble X', **overrides):
        cfg = {
            'id': 'custom_test_ensemble',
            'name': name,
            'timeframe': '4h',
            'min_votes': 2,
            'rules': {
                'ema_trend': {'enabled': True, 'period': 200},
                'supertrend': {'enabled': True, 'period': 11, 'mult': 2.0},
                'rag_arbiter': {'enabled': False},
            },
        }
        cfg.update(overrides)
        return cfg

    def test_studio_json_is_imported_once_and_config_hash_is_stable(self):
        saved = self.make_cfg(name='Ensemble X')
        first = StrategyStudioService.save_strategy(saved)
        second = StrategyStudioService.save_strategy(dict(saved))
        assert first['config_hash'] == second['config_hash']
        assert StudioStrategy.objects.filter(config_hash=first['config_hash']).count() == 1

    def test_import_reads_studio_json_once_without_overwriting_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            studio_file = Path(tmp) / 'studio.json'
            payload = [self.make_cfg(name='Импортированная')]
            original_text = json.dumps(payload, ensure_ascii=False, indent=2)
            studio_file.write_text(original_text, encoding='utf-8')
            with patch('apps.strategies.studio._studio_path', return_value=studio_file):
                first = StrategyStudioService.list_strategies()
                imported = next(s for s in first if s['name'] == 'Импортированная')
                second = StrategyStudioService.list_strategies()
                again = next(s for s in second if s['id'] == imported['id'])

            self.assertEqual(again['config_hash'], imported['config_hash'])
            self.assertEqual(StudioStrategy.objects.count(), 1)
            self.assertEqual(studio_file.read_text(encoding='utf-8'), original_text)

    def test_config_hash_is_pure_for_idless_config(self):
        raw = {
            'name': 'Без ID',
            'timeframe': '4h',
            'min_votes': 2,
            'rules': {'ema_trend': {'enabled': True, 'period': 50}},
        }
        self.assertNotIn('id', raw)
        self.assertEqual(config_hash(raw), config_hash(dict(raw)))

    @patch('apps.strategies.studio.SignalArbiter.evaluate')
    def test_preview_passes_strategy_and_funding_metrics(self, mock_eval):
        StrategyStudioService.evaluate_with_arbiter(self.cfg, self.pair, self.account)
        signal = mock_eval.call_args.args[0]
        assert signal['strategy'] == self.cfg['id']
        assert 'funding_rate_pct' in signal['metrics']
        assert mock_eval.call_args.kwargs['account'] == self.account

    @patch('apps.strategies.studio.SignalArbiter.evaluate')
    def test_live_evaluation_does_not_call_arbiter(self, mock_eval):
        cfg = {**self.cfg, 'rules': {**self.cfg['rules'], 'rag_arbiter': {'enabled': True}}}
        live = StrategyStudioService.evaluate_live(cfg, self.pair)
        mock_eval.assert_not_called()
        self.assertIsNone(live['arbiter'])

    def test_live_early_return_also_exposes_arbiter_none(self):
        empty_pair = TradingPair.objects.create(
            symbol='ETH/USDT:USDT', exchange=self.account, base_asset='ETH',
            quote_asset='USDT', is_active=True,
        )
        live = StrategyStudioService.evaluate_live(self.cfg, empty_pair)
        self.assertEqual(live['action'], 'HOLD')
        self.assertIn('arbiter', live)
        self.assertIsNone(live['arbiter'])

    @patch('apps.strategies.studio.SignalArbiter.evaluate')
    @patch('apps.strategies.studio.get_pair_market_snapshot')
    def test_preview_uses_real_funding_and_reports_absent_funding(self, mock_snapshot, mock_eval):
        mock_snapshot.return_value = {'funding_pct': 0.07}
        result = StrategyStudioService.evaluate_with_arbiter(self.cfg, self.pair, self.account)
        signal = mock_eval.call_args.args[0]
        self.assertEqual(signal['metrics']['funding_rate_pct'], 0.07)
        self.assertNotIn('Нет данных', result.get('reason', ''))

        mock_snapshot.return_value = {'funding_pct': None}
        result = StrategyStudioService.evaluate_with_arbiter(self.cfg, self.pair, self.account)
        signal = mock_eval.call_args.args[0]
        self.assertEqual(signal['metrics']['funding_rate_pct'], 0.0)
        self.assertIn('Нет данных', result.get('reason', ''))

    def test_config_hash_ignores_state_flags(self):
        base = self.make_cfg()
        toggled = dict(base)
        toggled['id'] = 'custom_other_id'
        toggled['name'] = 'Другое название'
        toggled['builtin'] = True
        toggled['active'] = True
        self.assertEqual(config_hash(base), config_hash(toggled))

        saved = StrategyStudioService.save_strategy(base)
        expected_hash = saved['config_hash']
        StrategyStudioService.set_active(saved['id'])
        row = StudioStrategy.objects.get(pk=saved['id'])
        self.assertTrue(row.is_active)
        self.assertEqual(row.config_hash, expected_hash)
        self.assertEqual(row.version, 1)

    def test_config_hash_is_canonical_for_reordered_keys_and_changes_with_rules(self):
        base = self.make_cfg()
        reordered = {
            'rules': {
                'rag_arbiter': {'enabled': False},
                'supertrend': {'enabled': True, 'period': 11, 'mult': 2.0},
                'ema_trend': {'enabled': True, 'period': 200},
            },
            'min_votes': 2,
            'timeframe': '4h',
            'name': 'Ensemble X',
            'id': 'custom_test_ensemble',
        }
        changed = self.make_cfg()
        changed['rules']['ema_trend']['period'] = 50

        self.assertEqual(config_hash(base), config_hash(reordered))
        self.assertNotEqual(config_hash(base), config_hash(changed))
        self.assertEqual(len(config_hash(base)), 64)

    def test_crud_live_evaluate_and_backtest(self):
        with tempfile.TemporaryDirectory() as tmp:
            studio_file = Path(tmp) / 'studio.json'
            with patch('apps.strategies.studio._studio_path', return_value=studio_file):
                saved = StrategyStudioService.save_strategy({
                    'name': 'My Custom Ensemble',
                    'timeframe': '4h',
                    'min_votes': 2,
                    'rules': {
                        'ema_trend': {'enabled': True, 'period': 50},
                        'supertrend': {'enabled': True, 'period': 10, 'mult': 2.0},
                        'rag_arbiter': {'enabled': False},
                    },
                })
                self.assertEqual(saved['name'], 'My Custom Ensemble')
                active = StrategyStudioService.set_active(saved['id'])
                self.assertTrue(active['active'])

                live = StrategyStudioService.evaluate_live(saved, self.pair)
                self.assertIn(live['action'], ('LONG', 'SHORT', 'HOLD'))
                self.assertGreaterEqual(len(live['rule_votes']), 2)

                bt = StrategyStudioService.backtest(saved, self.pair)
                self.assertTrue(bt['ok'])
                self.assertEqual(bt['bars_count'], 250)
                self.assertIn('winrate_pct', bt)
                self.assertIn('net_return_pct', bt)

                self.assertTrue(StrategyStudioService.delete_strategy(saved['id']))
                self.assertFalse(StrategyStudioService.delete_strategy(DEFAULT_STRATEGIES[0]['id']))

                # Built-in presets cover all 6 strategies including new TrendBreakout / VolatilitySqueeze / ModerateTrend
                listed_ids = {s['id'] for s in StrategyStudioService.list_strategies()}
                self.assertGreaterEqual(len(listed_ids), 6)
                for expected_id in (
                    'preset_triple_st',
                    'preset_trend_breakout',
                    'preset_volatility_squeeze',
                    'preset_mean_reversion',
                    'preset_moderate_trend',
                    'preset_neuro_ensemble',
                ):
                    self.assertIn(expected_id, listed_ids)

    def test_sync_from_global_mode_all_activates_five_presets_and_clears_others(self):
        StrategyStudioService.set_active('preset_neuro_ensemble')
        custom = StrategyStudioService.save_strategy({
            'id': 'custom_all_mode',
            'name': 'Кастомный ансамбль',
            'timeframe': '4h',
            'min_votes': 2,
            'rules': {'ema_trend': {'enabled': True, 'period': 50}},
            'active': True,
        })
        self.assertTrue(custom['active'])
        self.assertTrue(next(
            s['active'] for s in StrategyStudioService.list_strategies()
            if s['id'] == 'preset_neuro_ensemble'
        ))

        StrategyStudioService.sync_from_global_mode('ALL')

        active_ids = {
            s['id'] for s in StrategyStudioService.list_strategies() if s.get('active')
        }
        self.assertEqual(active_ids, {
            'preset_triple_st',
            'preset_trend_breakout',
            'preset_volatility_squeeze',
            'preset_mean_reversion',
            'preset_moderate_trend',
        })

        with patch('apps.strategies.studio.StrategyStudioService._save_all') as mock_save:
            StrategyStudioService.sync_from_global_mode('ALL')
            mock_save.assert_not_called()
