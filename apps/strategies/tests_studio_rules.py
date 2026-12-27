"""Конструктор правил: скрытые параметры и новые блоки (этап A)."""

from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase

from apps.strategies.backtest import Bar
from apps.strategies.studio import (
    _RECIPE_HASH_FIELDS,
    _canonical_config_hash,
    _precompute_series,
    _sanitize_strategy,
    _score_bar,
    config_hash,
)

NEW_KEYS = (
    'adx_filter', 'atr_volatility', 'ema_cross', 'macd',
    'stochastic', 'volume_spike', 'mfi', 'cci',
    'supertrend2', 'supertrend3', 'funding_oi',
    'alts_vwma', 'safety_trade', 'trader_01', 'dca_pifagor',
)


class RecipeHashCompatibilityTests(SimpleTestCase):
    def test_disabled_new_blocks_do_not_invalidate_old_recipes(self):
        old = {
            'name': 'x', 'timeframe': '4h',
            'rules': {'ema_trend': {'enabled': True, 'period': 200}},
        }
        cfg = _sanitize_strategy(old)
        legacy_fields = {k: cfg[k] for k in _RECIPE_HASH_FIELDS if k in cfg}
        legacy_fields['rules'] = {
            k: v for k, v in cfg['rules'].items() if k not in NEW_KEYS
        }
        self.assertEqual(
            config_hash(old), _canonical_config_hash(legacy_fields),
        )

    def test_enabled_new_block_changes_recipe_hash(self):
        old = {
            'name': 'x', 'timeframe': '4h',
            'rules': {'ema_trend': {'enabled': True, 'period': 200}},
        }
        changed = {
            **old,
            'rules': {**old['rules'], 'macd': {'enabled': True}},
        }
        self.assertNotEqual(config_hash(changed), config_hash(old))


class HiddenKnobsTests(SimpleTestCase):
    def test_existing_rules_expose_previously_hardcoded_parameters(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {}})
        rules = cfg['rules']
        self.assertEqual(rules['rsi']['period'], 14)
        self.assertEqual(rules['wavetrend']['n1'], 10)
        self.assertEqual(rules['wavetrend']['n2'], 21)
        self.assertEqual(rules['bollinger']['std_mult'], 2.0)

    def test_user_values_are_kept(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {
            'rsi': {'period': 21},
            'wavetrend': {'n1': 7, 'n2': 33},
            'bollinger': {'std_mult': 1.5},
        }})
        rules = cfg['rules']
        self.assertEqual(rules['rsi']['period'], 21)
        self.assertEqual(rules['wavetrend']['n1'], 7)
        self.assertEqual(rules['wavetrend']['n2'], 33)
        self.assertEqual(rules['bollinger']['std_mult'], 1.5)

    def test_out_of_range_numbers_are_clamped(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {
            'rsi': {'period': 999},
            'bollinger': {'std_mult': 99},
            'adx_filter': {'min_strength': 999},
        }})
        self.assertEqual(cfg['rules']['rsi']['period'], 50)
        self.assertEqual(cfg['rules']['bollinger']['std_mult'], 5.0)
        self.assertEqual(cfg['rules']['adx_filter']['min_strength'], 100)


class NewBlocksSanitizerTests(SimpleTestCase):
    def test_old_config_gets_all_new_blocks_disabled(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {}})
        for key in NEW_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, cfg['rules'])
                self.assertFalse(cfg['rules'][key]['enabled'])

    def test_new_blocks_keep_enabled_flag(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {
            'adx_filter': {'enabled': True, 'min_strength': 30},
            'macd': {'enabled': True, 'fast': 12, 'slow': 26, 'signal': 9},
        }})
        self.assertTrue(cfg['rules']['adx_filter']['enabled'])
        self.assertEqual(cfg['rules']['adx_filter']['min_strength'], 30)
        self.assertEqual(cfg['rules']['macd']['signal'], 9)


class NewBlocksVoteTests(SimpleTestCase):
    def setUp(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.bars = [
            Bar(t0 + timedelta(hours=i), 100.0 + i, 101.0 + i,
                99.0 + i, 100.5 + i, 1000.0 + i)
            for i in range(60)
        ]
        def series(values):
            return [values] * 60

        self.series = {
            'adx': series(35.0), 'ema_dir': series(1),
            'atr_pct': series(1.5),
            'ema_fast': series(160.0), 'ema_fast_prev': series(159.0),
            'ema_slow': series(158.0), 'ema_slow_prev': series(159.0),
            'macd': series(2.5), 'macd_signal': series(1.0),
            'stoch_k': series(15.0),
            'vol_sma': series(500.0),
            'mfi': series(20.0),
            'cci': series(-150.0),
            'st_dir2': series(1), 'st_band2': series(155.0),
            'st_dir3': series(-1), 'st_band3': series(150.0),
            'funding_rate': series(0.05), 'oi_change': series(5.0),
        }

    def _vote(self, key, params=None, series=None):
        rules = {'ema_trend': {'enabled': False}, 'supertrend': {'enabled': False}}
        for k in NEW_KEYS:
            rules[k] = {'enabled': k == key}
            if k == key and params:
                rules[k].update(params)
        cfg = _sanitize_strategy({'name': 'x', 'min_votes': 1, 'rules': rules})
        return _score_bar(
            59, self.bars, series if series is not None else self.series, cfg,
        )

    def test_adx_filter_votes_with_trend_direction(self):
        action, lv, sv, _ = self._vote('adx_filter', {'min_strength': 20})
        self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_adx_filter_silent_when_trend_weak(self):
        action, lv, sv, _ = self._vote('adx_filter', {'min_strength': 50})
        self.assertEqual((action, lv, sv), ('HOLD', 0, 0))

    def test_atr_volatility_silent_outside_range(self):
        action, lv, sv, _ = self._vote('atr_volatility', {'min_pct': 3.0, 'max_pct': 8.0})
        self.assertEqual((action, lv, sv), ('HOLD', 0, 0))

    def test_ema_cross_votes_long_on_upward_cross(self):
        action, lv, sv, _ = self._vote('ema_cross', {'fast': 12, 'slow': 26})
        self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_macd_votes_long_above_signal(self):
        action, lv, sv, _ = self._vote('macd')
        self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_stochastic_votes_long_from_oversold(self):
        action, lv, sv, _ = self._vote('stochastic')
        self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_volume_spike_votes_by_candle_direction(self):
        action, lv, sv, _ = self._vote('volume_spike', {'multiplier': 1.5})
        self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_mfi_and_cci_vote_long_from_oversold(self):
        for key in ('mfi', 'cci'):
            with self.subTest(key=key):
                action, lv, sv, _ = self._vote(key)
                self.assertEqual((action, lv, sv), ('LONG', 1, 0))

    def test_extra_supertrend_blocks_vote(self):
        action, lv, sv, details = self._vote('supertrend3')
        self.assertEqual((action, lv, sv), ('SHORT', 0, 1))
        self.assertTrue(any('SuperTrend3' in d['rule'] for d in details))

    def test_funding_oi_short_when_funding_high(self):
        action, lv, sv, _ = self._vote('funding_oi', {'high_threshold': 0.03})
        self.assertEqual((action, lv, sv), ('SHORT', 0, 1))

    def test_funding_oi_silent_when_no_data(self):
        s = dict(self.series)
        s['funding_rate'] = [None] * 60
        action, lv, sv, _ = self._vote('funding_oi', series=s)
        self.assertEqual((action, lv, sv), ('HOLD', 0, 0))


class NewBlocksSeriesTests(SimpleTestCase):
    def test_precompute_builds_series_for_all_enabled_blocks(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        bars = []
        price = 100.0
        for i in range(150):
            price += 0.5 if i % 7 < 5 else -0.3
            bars.append(Bar(
                t0 + timedelta(hours=i), price, price + 1.5,
                price - 1.5, price + 0.2, 1000.0 + i,
            ))
        rules = {'ema_trend': {'enabled': False}}
        for key in NEW_KEYS:
            rules[key] = {'enabled': True}
        cfg = _sanitize_strategy({'name': 'x', 'rules': rules})
        series = _precompute_series(bars, cfg)
        for key in (
            'adx', 'ema_dir', 'atr_pct', 'ema_fast', 'ema_slow',
            'macd', 'macd_signal', 'stoch_k', 'vol_sma', 'mfi', 'cci',
            'st_dir2', 'st_dir3',
        ):
            with self.subTest(key=key):
                self.assertIn(key, series)

    def test_score_bar_accepts_legacy_config_without_new_rule_keys(self):
        cfg = _sanitize_strategy({'name': 'legacy', 'rules': {
            'ema_trend': {'enabled': False}, 'supertrend': {'enabled': False},
        }})
        for key in NEW_KEYS:
            cfg['rules'].pop(key)
        bars = [Bar(
            datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i),
            100.0, 101.0, 99.0, 100.5, 1000.0,
        ) for i in range(60)]
        series = {'atr': [1.0] * 60}
        action, lv, sv, _ = _score_bar(59, bars, series, cfg)
        self.assertIn(action, ('LONG', 'SHORT', 'HOLD'))

    def test_precompute_accepts_legacy_config_without_new_rule_keys(self):
        cfg = _sanitize_strategy({'name': 'legacy', 'rules': {}})
        for key in NEW_KEYS:
            cfg['rules'].pop(key)
        bars = [Bar(
            datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i),
            100.0, 101.0, 99.0, 100.5, 1000.0,
        ) for i in range(150)]
        series = _precompute_series(bars, cfg)
        self.assertIn('atr', series)

    def test_precompute_skips_disabled_blocks(self):
        cfg = _sanitize_strategy({'name': 'x', 'rules': {}})
        bars = [Bar(
            datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i),
            100.0, 101.0, 99.0, 100.5, 1000.0,
        ) for i in range(150)]
        series = _precompute_series(bars, cfg)
        self.assertNotIn('macd', series)
        self.assertNotIn('cci', series)
