from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, FundingHistory
from apps.strategies.backtest import BacktestEngine, Bar
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult
from apps.strategies.studio import _sanitize_strategy


class StudioRulesGateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='studio_rules_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('10000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.settings = SystemGlobalSettings.get_settings()
        # Иначе проверка хэша не достигается: гейт сразу разрешает LIVE.
        self.settings.require_research_approval = True
        self.settings.min_oos_trades = 10
        self.settings.max_oos_drawdown_pct = Decimal('10')
        self.settings.min_deflated_sharpe = Decimal('0.9')
        self.settings.research_max_age_days = 180
        self.settings.save()

    def _result(self, config_hash='aaa', **kwargs):
        defaults = dict(
            pair=self.pair, strategy='studio_rules', status='PASSED',
            engine_version='wf-v1', is_oos_positive=True, oos_trades=50,
            oos_net_return_pct=Decimal('5'), oos_max_drawdown_pct=Decimal('5'),
            deflated_sharpe=Decimal('1.5'), data_end=timezone.now(),
            params={'config_hash': config_hash, 'studio_config_id': 'c1'},
        )
        defaults.update(kwargs)
        return BacktestResult.objects.create(**defaults)

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy')
    def test_gate_rejects_studio_result_when_config_changed(self, mock_active):
        self._result(config_hash='aaa')
        mock_active.return_value = {'id': 'c1', 'config_hash': 'bbb'}

        decision = ResearchGate.evaluate(
            self.pair, settings=self.settings, strategy='studio_rules',
        )

        self.assertFalse(decision.allowed)
        self.assertIn('конфигурация изменена', decision.reason)

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy')
    def test_gate_allows_studio_result_when_config_matches(self, mock_active):
        self._result(config_hash='aaa')
        mock_active.return_value = {'id': 'c1', 'config_hash': 'aaa'}

        decision = ResearchGate.evaluate(
            self.pair, settings=self.settings, strategy='studio_rules',
        )

        self.assertTrue(decision.allowed, decision.reason)
        self.assertEqual(decision.result.strategy, 'studio_rules')
        self.assertIsNotNone(decision.result)

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy', return_value=None)
    def test_gate_fails_closed_without_studio_backtest(self, _mock):
        decision = ResearchGate.evaluate(
            self.pair, settings=self.settings, strategy='studio_rules',
        )

        self.assertFalse(decision.allowed)
        self.assertIn('Strategy Studio', decision.reason)

    def test_strategy_for_mode_maps_studio_active_to_studio_rules(self):
        self.assertEqual(
            ResearchGate.strategy_for_mode('STUDIO_ACTIVE'), 'studio_rules',
        )


class StudioRulesEngineTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='studio_rules_engine', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('10000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.now = timezone.now().replace(minute=0, second=0, microsecond=0)
        self.cfg = _sanitize_strategy({
            'id': 'custom_studio_rules',
            'name': 'Studio rules WF',
            'timeframe': '1h',
            'min_votes': 1,
            'stop_mode': 'atr',
            'stop_atr_mult': 2.0,
            'stop_pct': 2.0,
            'take_profit_r': 2.0,
            'trailing_step_r': 1.0,
            'rules': {
                'ema_trend': {'enabled': True, 'period': 5},
                'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
                'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
                'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
                'donchian': {'enabled': False, 'period': 20},
                'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
                'rag_arbiter': {'enabled': False},
            },
        })

    def _bars(self, count=80, rising=True):
        bars = []
        price = 100.0
        for i in range(count):
            delta = 0.8 if rising else 0.0
            price += delta
            bars.append(Bar(
                self.now - timedelta(hours=count - i),
                price, price + 1.5, price - 1.5, price + 0.2, 100.0,
            ))
        return bars

    @patch('apps.strategies.studio.StrategyStudioService.get_active_strategy')
    def test_default_grid_is_the_single_active_config(self, mock_active):
        mock_active.return_value = self.cfg
        self.assertEqual(BacktestEngine._default_grid('studio_rules'), [self.cfg])

        mock_active.return_value = None
        self.assertEqual(BacktestEngine._default_grid('studio_rules'), [])

    def test_warmup_follows_enabled_ema_period(self):
        self.assertEqual(BacktestEngine._warmup_bars('studio_rules', self.cfg), 50)
        cfg_ema200 = dict(self.cfg)
        cfg_ema200['rules'] = dict(self.cfg['rules'])
        cfg_ema200['rules']['ema_trend'] = {'enabled': True, 'period': 200}
        self.assertEqual(BacktestEngine._warmup_bars('studio_rules', cfg_ema200), 220)

    def test_simulate_uses_studio_scoring_and_stops(self):
        sim = BacktestEngine.simulate(
            self._bars(rising=True), [], self.cfg, strategy='studio_rules',
        )
        self.assertGreaterEqual(len(sim['trades']), 1)
        trade = sim['trades'][0]
        self.assertIn(trade['reason'], ('stop', 'take', 'max_hold', 'end'))
        self.assertGreater(trade['fees'], 0)
        self.assertIn('deflated_sharpe', sim['metrics'])

        # min_votes выше числа голосов => сделок нет (сигнал реально считается).
        quiet_cfg = dict(self.cfg)
        quiet_cfg['min_votes'] = 6
        quiet = BacktestEngine.simulate(
            self._bars(rising=True), [], quiet_cfg, strategy='studio_rules',
        )
        self.assertEqual(quiet['trades'], [])

    def test_simulate_without_take_profit_does_not_exit_at_entry(self):
        # take_profit_r=0 => _compute_stop_tp() вернул tp=None: фантомного TP
        # по цене входа быть не должно (иначе сделка режется на входе).
        cfg = dict(self.cfg)
        cfg['take_profit_r'] = 0.0
        sim = BacktestEngine.simulate(
            self._bars(rising=True), [], cfg, strategy='studio_rules',
        )

        self.assertGreaterEqual(len(sim['trades']), 1)
        reasons = [t['reason'] for t in sim['trades']]
        self.assertNotIn('take', reasons)
        for trade in sim['trades']:
            self.assertGreater(abs(trade['exit'] - trade['entry']), 0.01)

    def test_walk_forward_persists_studio_identity_in_params(self):
        price = 100.0
        for i in range(220):
            ts = self.now - timedelta(hours=220 - i)
            price = 100.0 + i * 0.05 + (2.0 if i % 20 < 10 else -2.0)
            Candle.objects.create(
                pair=self.pair, timeframe='1h', timestamp=ts,
                open=Decimal(str(price)), high=Decimal(str(price + 1.5)),
                low=Decimal(str(price - 1.5)), close=Decimal(str(price + 0.2)),
                volume=Decimal('10'),
            )
        for i in range(0, 220, 8):
            FundingHistory.objects.create(
                pair=self.pair, timestamp=self.now - timedelta(hours=220 - i),
                rate=Decimal('0.0002'), interval_hours=8, source='bybit',
            )

        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='studio_rules', timeframe='1h',
            train_days=7, test_days=2, step_days=2,
            min_train_bars=50, min_test_bars=10, grid=[self.cfg],
        )

        self.assertEqual(result.strategy, 'studio_rules')
        self.assertIn(result.status, ('PASSED', 'FAILED', 'INSUFFICIENT'))
        if result.status != 'INSUFFICIENT':
            self.assertEqual(result.params['config_hash'], self.cfg['config_hash'])
            self.assertEqual(result.params['studio_config_id'], self.cfg['id'])
            self.assertEqual(result.fold_results[-1]['trials'], 1)
