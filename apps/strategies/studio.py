"""Strategy Studio: visual rule-based & ensemble strategy builder with instant backtest (keyless)."""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from pathlib import Path

from django.conf import settings

from apps.decision.arbiter import SignalArbiter
from apps.exchanges.models import TradingPair
from apps.market_data.bootstrap_pool import get_pair_market_snapshot
from apps.market_data.indicators import (
    _alts_strategy_bands,
    _bollinger,
    _donchian,
    _safety_trade_bands,
    _trader_01_bands,
    compute_dca_pifagor_stub,
)
from apps.market_data.models import Candle
from apps.market_data.quality import closed_candle_cutoff
from apps.strategies.backtest import (
    Bar, _adx, _atr, _ema, _rsi, _sma, _supertrend, _wavetrend,
)

DEFAULT_STRATEGIES = [
    {
        'id': 'preset_triple_st',
        'name': 'Triple SuperTrend + EMA200 (4h)',
        'builtin': True,
        'active': True,
        'timeframe': '4h',
        'min_votes': 2,
        'stop_mode': 'atr',
        'stop_atr_mult': 2.0,
        'stop_pct': 2.5,
        'take_profit_r': 0.0,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': True, 'period': 200},
            'supertrend': {'enabled': True, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_trend_breakout',
        'name': 'Пробой канала Donchian + EMA200 (4h)',
        'builtin': True,
        'active': False,
        'timeframe': '4h',
        'min_votes': 2,
        'stop_mode': 'atr',
        'stop_atr_mult': 2.5,
        'stop_pct': 2.5,
        'take_profit_r': 2.0,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': True, 'period': 200},
            'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': True, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_volatility_squeeze',
        'name': 'Пробой сжатия Bollinger + Donchian (4h)',
        'builtin': True,
        'active': False,
        'timeframe': '4h',
        'min_votes': 2,
        'stop_mode': 'atr',
        'stop_atr_mult': 1.8,
        'stop_pct': 2.0,
        'take_profit_r': 2.5,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': False, 'period': 200},
            'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': True, 'period': 20},
            'bollinger': {'enabled': True, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_mean_reversion',
        'name': 'Отскок Bollinger + RSI (1h)',
        'builtin': True,
        'active': False,
        'timeframe': '1h',
        'min_votes': 2,
        'stop_mode': 'pct',
        'stop_atr_mult': 1.8,
        'stop_pct': 2.0,
        'take_profit_r': 2.5,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': False, 'period': 200},
            'supertrend': {'enabled': False, 'period': 10, 'mult': 2.0},
            'rsi': {'enabled': True, 'period': 14, 'oversold': 32, 'overbought': 68},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': True, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_moderate_trend',
        'name': 'Умеренный тренд (EMA200 + SuperTrend + RSI)',
        'builtin': True,
        'active': False,
        'timeframe': '4h',
        'min_votes': 2,
        'stop_mode': 'atr',
        'stop_atr_mult': 2.0,
        'stop_pct': 2.2,
        'take_profit_r': 1.5,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': True, 'period': 200},
            'supertrend': {'enabled': True, 'period': 10, 'mult': 2.0},
            'rsi': {'enabled': True, 'period': 14, 'oversold': 42, 'overbought': 58},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_neuro_ensemble',
        'name': 'Ансамбль «НейроБОГ» (3 из 5 + RAG)',
        'builtin': True,
        'active': False,
        'timeframe': '4h',
        'min_votes': 3,
        'stop_mode': 'atr',
        'stop_atr_mult': 2.2,
        'stop_pct': 2.5,
        'take_profit_r': 3.0,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': True, 'period': 200},
            'supertrend': {'enabled': True, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': True, 'period': 14, 'oversold': 40, 'overbought': 60},
            'wavetrend': {'enabled': True, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': True, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_pifagor_alts',
        'name': 'Пифагор: ALTS Strategy (89 VWMA, 1d)',
        'builtin': True,
        'active': False,
        'timeframe': '1d',
        'min_votes': 1,
        'stop_mode': 'pct',
        'stop_atr_mult': 2.0,
        'stop_pct': 15.0,
        'take_profit_r': 3.0,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': False, 'period': 200},
            'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'alts_vwma': {'enabled': True, 'period': 89, 'upper_discount_pct': 50.0, 'fib_ratio': 1.618},
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_pifagor_safety_trade',
        'name': 'Пифагор: Safety Trade (12 SMA, 1d)',
        'builtin': True,
        'active': False,
        'timeframe': '1d',
        'min_votes': 1,
        'stop_mode': 'pct',
        'stop_atr_mult': 2.0,
        'stop_pct': 5.0,
        'take_profit_r': 0.0,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': False, 'period': 200},
            'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'safety_trade': {
                'enabled': True, 'period': 12,
                'long_1_pct': 9.0, 'long_2_pct': 19.0,
                'short_1_pct': 13.0, 'short_2_pct': 27.0,
            },
            'rag_arbiter': {'enabled': True},
        },
    },
    {
        'id': 'preset_pifagor_trader01',
        'name': 'Пифагор: Trader 01 (40 VWMA, 1d)',
        'builtin': True,
        'active': False,
        'timeframe': '1d',
        'min_votes': 1,
        'stop_mode': 'atr',
        'stop_atr_mult': 2.5,
        'stop_pct': 5.0,
        'take_profit_r': 2.5,
        'trailing_step_r': 1.0,
        'rules': {
            'ema_trend': {'enabled': False, 'period': 200},
            'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
            'rsi': {'enabled': False, 'period': 14, 'oversold': 35, 'overbought': 65},
            'wavetrend': {'enabled': False, 'n1': 10, 'n2': 21},
            'donchian': {'enabled': False, 'period': 20},
            'bollinger': {'enabled': False, 'period': 20, 'std_mult': 2.0},
            'trader_01': {'enabled': True, 'period': 40, 'upper_1_mult': 1.414, 'upper_2_mult': 1.886},
            'rag_arbiter': {'enabled': True},
        },
    },
]


BUILTIN_TO_STRATEGY_MODE = {
    'preset_triple_st': 'TRIPLE_SUPERTREND',
    'preset_trend_breakout': 'TREND_BREAKOUT',
    'preset_volatility_squeeze': 'VOLATILITY_SQUEEZE',
    'preset_mean_reversion': 'MEAN_REVERSION',
    'preset_moderate_trend': 'MODERATE_TREND',
    'preset_neuro_ensemble': 'STUDIO_ACTIVE',
    'preset_pifagor_alts': 'STUDIO_ACTIVE',
    'preset_pifagor_safety_trade': 'STUDIO_ACTIVE',
    'preset_pifagor_trader01': 'STUDIO_ACTIVE',
}
STRATEGY_MODE_TO_BUILTIN = {
    mode: pid for pid, mode in BUILTIN_TO_STRATEGY_MODE.items() if mode != 'STUDIO_ACTIVE'
}
# ALL объединяет 6 стратегий терминала, но в Studio это 5 встроенных пресетов:
# funding_squeeze не имеет пресета, а preset_neuro_ensemble означает STUDIO_ACTIVE.
ALL_MODE_PRESET_IDS = frozenset(STRATEGY_MODE_TO_BUILTIN.values())


def _studio_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'strategies' / 'studio.json'


def _canonical_config_hash(cfg: dict) -> str:
    """SHA-256 канонического JSON словаря конфигурации."""
    canonical = json.dumps(cfg, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


# Хэш описывает только рецепт стратегии. Идентификатор, название и флаги
# состояния меняются независимо от торговой логики и в хэш не входят: иначе
# активация стратегии делала бы ранее сохранённый результат бэктеста «устаревшим».
_RECIPE_HASH_FIELDS = (
    'timeframe',
    'min_votes',
    'stop_mode',
    'stop_atr_mult',
    'stop_pct',
    'take_profit_r',
    'trailing_step_r',
    'rules',
)


def _recipe_hash_fields(cfg: dict) -> dict:
    """Только поля торгового рецепта из уже sanitized-конфигурации.

    Новые блоки с настройками по умолчанию не меняют хэш: иначе все уже
    сохранённые стратегии и поставленные задачи получили бы другой
    `config_hash` и начали бы падать при сверке рецепта воркером.
    """
    fields = {key: cfg[key] for key in _RECIPE_HASH_FIELDS if key in cfg}
    rules = dict(fields.get('rules') or {})
    defaults = _sanitize_core({'name': 'default', 'rules': {}})['rules']
    for key in NEW_RULE_KEYS:
        if rules.get(key) == defaults.get(key):
            rules.pop(key, None)
    fields['rules'] = rules
    return fields


def config_hash(raw: dict) -> str:
    """Стабильный хэш рецепта стратегии Studio.

    Не зависит от ``id`` (в том числе сгенерированного), ``name`` и флагов
    ``active``/``builtin``, поэтому чистая функция даже для сырого конфига без id.
    """
    return _canonical_config_hash(_recipe_hash_fields(_sanitize_core(raw)))


NEW_RULE_KEYS = (
    'adx_filter', 'atr_volatility', 'ema_cross', 'macd',
    'stochastic', 'volume_spike', 'mfi', 'cci',
    'supertrend2', 'supertrend3', 'funding_oi',
    'alts_vwma', 'safety_trade', 'trader_01', 'dca_pifagor',
)

# Диапазоны параметров блоков. Заимствованы из практики публичных
# freqtrade-стратегий (NostalgiaForInfinity, freqtrade-strategies), но
# расширены до разумных границ: значения от LLM/пользователя не должны
# ронять весь бэктест.
RULE_RANGES: dict[str, dict[str, tuple[float, float]]] = {
    'ema_trend': {'period': (5, 400)},
    'supertrend': {'period': (3, 50), 'mult': (0.5, 8.0)},
    'rsi': {'period': (3, 50), 'oversold': (1, 49), 'overbought': (51, 99)},
    'wavetrend': {'n1': (3, 40), 'n2': (5, 60)},
    'donchian': {'period': (5, 100)},
    'bollinger': {'period': (5, 100), 'std_mult': (0.5, 5.0)},
    'adx_filter': {'period': (5, 50), 'min_strength': (5, 100)},
    'atr_volatility': {'period': (5, 50), 'min_pct': (0, 20), 'max_pct': (0, 30)},
    'ema_cross': {'fast': (3, 100), 'slow': (5, 400)},
    'macd': {'fast': (3, 100), 'slow': (5, 200), 'signal': (2, 50)},
    'stochastic': {
        'k_period': (3, 60), 'd_period': (2, 20),
        'oversold': (1, 49), 'overbought': (51, 99),
    },
    'volume_spike': {'period': (5, 100), 'multiplier': (1, 10)},
    'mfi': {'period': (3, 50), 'oversold': (1, 49), 'overbought': (51, 99)},
    'cci': {'period': (3, 100), 'threshold': (50, 500)},
    'supertrend2': {'period': (3, 50), 'mult': (0.5, 8.0)},
    'supertrend3': {'period': (3, 50), 'mult': (0.5, 8.0)},
    'funding_oi': {
        'high_threshold': (-1.0, 1.0), 'low_threshold': (-1.0, 1.0),
        'min_oi_change': (0, 100),
    },
    'alts_vwma': {
        'period': (10, 200), 'upper_discount_pct': (5.0, 90.0), 'fib_ratio': (1.1, 3.0),
    },
    'safety_trade': {
        'period': (5, 100), 'long_1_pct': (1.0, 50.0), 'long_2_pct': (2.0, 70.0),
        'short_1_pct': (1.0, 60.0), 'short_2_pct': (2.0, 90.0),
    },
    'trader_01': {
        'period': (5, 200), 'upper_1_mult': (1.05, 4.0), 'upper_2_mult': (1.1, 6.0),
    },
    'dca_pifagor': {
        'min_score': (1, 15),
    },
    'rag_arbiter': {},
}


def _sanitize_strategy(raw: dict) -> dict:
    """Sanitized-конфигурация с добавленным полем ``config_hash``."""
    cfg = _sanitize_core(raw)
    cfg['config_hash'] = _canonical_config_hash(_recipe_hash_fields(cfg))
    return cfg


def _sanitize_core(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Конфигурация стратегии должна быть JSON-объектом.")
    name = str(raw.get('name') or '').strip()
    if not name:
        raise ValueError("Укажите название стратегии.")
    tf = str(raw.get('timeframe') or '4h')
    if tf not in ('15m', '1h', '4h', '12h', '1d'):
        tf = '4h'
    stop_mode = 'pct' if raw.get('stop_mode') == 'pct' else 'atr'
    rules_in = raw.get('rules') if isinstance(raw.get('rules'), dict) else {}

    def _safe_int(val, default: int, lo: int, hi: int, label: str) -> int:
        try:
            num = int(default if val in (None, '') else val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Некорректное числовое значение для {label}.") from exc
        return max(lo, min(num, hi))

    def _safe_float(val, default: float, lo: float, hi: float, label: str) -> float:
        try:
            num = float(default if val in (None, '') else val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Некорректное числовое значение для {label}.") from exc
        return max(lo, min(num, hi))

    def _rule(key: str, defaults: dict) -> dict:
        src = rules_in.get(key) if isinstance(rules_in.get(key), dict) else {}
        out = dict(defaults)
        out['enabled'] = bool(src.get('enabled', defaults.get('enabled', False)))
        ranges = RULE_RANGES.get(key, {})
        for k, dv in defaults.items():
            if k == 'enabled':
                continue
            value = dv
            if k in src and src[k] not in (None, ''):
                try:
                    value = type(dv)(src[k])
                except (TypeError, ValueError):
                    value = dv
            if k in ranges:
                lo, hi = ranges[k]
                try:
                    value = max(lo, min(hi, float(value)))
                except (TypeError, ValueError):
                    value = dv
            out[k] = type(dv)(value)
        return out

    return {
        'id': str(raw.get('id') or f"custom_{uuid.uuid4().hex[:8]}"),
        'name': name[:80],
        'builtin': bool(raw.get('builtin', False)),
        'active': bool(raw.get('active', False)),
        'timeframe': tf,
        'min_votes': _safe_int(raw.get('min_votes'), 2, 1, 6, 'min_votes'),
        'stop_mode': stop_mode,
        'stop_atr_mult': _safe_float(raw.get('stop_atr_mult'), 2.0, 0.5, 8.0, 'stop_atr_mult'),
        'stop_pct': _safe_float(raw.get('stop_pct'), 2.5, 0.3, 20.0, 'stop_pct'),
        'take_profit_r': _safe_float(raw.get('take_profit_r'), 0.0, 0.0, 15.0, 'take_profit_r'),
        'trailing_step_r': _safe_float(raw.get('trailing_step_r'), 1.0, 0.2, 5.0, 'trailing_step_r'),
        'rules': {
            'ema_trend': _rule('ema_trend', {'enabled': True, 'period': 200}),
            'supertrend': _rule('supertrend', {'enabled': True, 'period': 11, 'mult': 2.0}),
            'rsi': _rule('rsi', {'enabled': False, 'period': 14, 'oversold': 35.0, 'overbought': 65.0}),
            'wavetrend': _rule('wavetrend', {'enabled': False, 'n1': 10, 'n2': 21}),
            'donchian': _rule('donchian', {'enabled': False, 'period': 20}),
            'bollinger': _rule('bollinger', {'enabled': False, 'period': 20, 'std_mult': 2.0}),
            'adx_filter': _rule('adx_filter', {
                'enabled': False, 'period': 14, 'min_strength': 20,
            }),
            'atr_volatility': _rule('atr_volatility', {
                'enabled': False, 'period': 14, 'min_pct': 0.5, 'max_pct': 8.0,
            }),
            'ema_cross': _rule('ema_cross', {
                'enabled': False, 'fast': 12, 'slow': 26,
            }),
            'macd': _rule('macd', {
                'enabled': False, 'fast': 12, 'slow': 26, 'signal': 9,
            }),
            'stochastic': _rule('stochastic', {
                'enabled': False, 'k_period': 14, 'd_period': 3,
                'oversold': 20, 'overbought': 80,
            }),
            'volume_spike': _rule('volume_spike', {
                'enabled': False, 'period': 20, 'multiplier': 1.5,
            }),
            'mfi': _rule('mfi', {
                'enabled': False, 'period': 14, 'oversold': 20, 'overbought': 80,
            }),
            'cci': _rule('cci', {
                'enabled': False, 'period': 20, 'threshold': 100,
            }),
            'supertrend2': _rule('supertrend2', {
                'enabled': False, 'period': 7, 'mult': 3.0,
            }),
            'supertrend3': _rule('supertrend3', {
                'enabled': False, 'period': 21, 'mult': 1.5,
            }),
            'funding_oi': _rule('funding_oi', {
                'enabled': False, 'high_threshold': 0.01,
                'low_threshold': -0.01, 'min_oi_change': 0,
            }),
            'alts_vwma': _rule('alts_vwma', {
                'enabled': False, 'period': 89, 'upper_discount_pct': 50.0, 'fib_ratio': 1.618,
            }),
            'safety_trade': _rule('safety_trade', {
                'enabled': False, 'period': 12,
                'long_1_pct': 9.0, 'long_2_pct': 19.0,
                'short_1_pct': 13.0, 'short_2_pct': 27.0,
            }),
            'trader_01': _rule('trader_01', {
                'enabled': False, 'period': 40, 'upper_1_mult': 1.414, 'upper_2_mult': 1.886,
            }),
            'dca_pifagor': _rule('dca_pifagor', {
                'enabled': False, 'min_score': 10,
            }),
            'rag_arbiter': _rule('rag_arbiter', {'enabled': True}),
        },
    }


def _mfi(bars: list[Bar], period: int) -> list[float | None]:
    """Money Flow Index: RSI с учётом объёма."""
    n = len(bars)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    tp = [(b.high + b.low + b.close) / 3.0 for b in bars]
    raw = [tp[i] * bars[i].volume for i in range(n)]
    pos = [0.0] * n
    neg = [0.0] * n
    for i in range(1, n):
        if tp[i] > tp[i - 1]:
            pos[i] = raw[i]
        elif tp[i] < tp[i - 1]:
            neg[i] = raw[i]
    for i in range(period, n):
        up = sum(pos[i - period + 1:i + 1])
        down = sum(neg[i - period + 1:i + 1])
        if down <= 0:
            out[i] = 100.0
        elif up <= 0:
            out[i] = 0.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + up / down)
    return out


def _cci(bars: list[Bar], period: int) -> list[float | None]:
    """Commodity Channel Index на типичной цене."""
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    tp = [(b.high + b.low + b.close) / 3.0 for b in bars]
    means = _sma(tp, period)
    for i in range(period - 1, n):
        mean = means[i]
        if mean is None:
            continue
        window = tp[i - period + 1:i + 1]
        dev = sum(abs(x - mean) for x in window) / period
        out[i] = 0.0 if dev == 0 else (tp[i] - mean) / (0.015 * dev)
    return out


def _stochastic(
    bars: list[Bar], k_period: int, d_period: int,
) -> tuple[list[float | None], list[float | None]]:
    """Стохастик: %K и сглаженная %D."""
    n = len(bars)
    k_values: list[float | None] = [None] * n
    if n >= k_period:
        for i in range(k_period - 1, n):
            window = bars[i - k_period + 1:i + 1]
            hi = max(b.high for b in window)
            lo = min(b.low for b in window)
            k_values[i] = 50.0 if hi <= lo else (bars[i].close - lo) / (hi - lo) * 100.0
    return k_values, _sma(k_values, d_period)


def _macd_series(
    closes: list[float], fast: int, slow: int, signal: int,
) -> tuple[list[float | None], list[float | None]]:
    fast_ema = _ema(closes, fast)
    slow_ema = _ema(closes, slow)
    macd: list[float | None] = [
        None if f is None or s is None else f - s
        for f, s in zip(fast_ema, slow_ema)
    ]
    # _ema не принимает None, поэтому разрыв до прогрева заполняется нулями,
    # а затем снова помечается как отсутствующее значение.
    dense_signal = _ema([m if m is not None else 0.0 for m in macd], signal)
    signal_values = [
        None if m is None else dense_signal[i]
        for i, m in enumerate(macd)
    ]
    return macd, signal_values


def _precompute_series(
    bars: list[Bar], cfg: dict, market_context: dict | None = None,
) -> dict:
    # Старые рецепты в базе и очереди задач могут не содержать новых блоков:
    # нормализуем конфигурацию, иначе индикаторная часть упадёт с KeyError.
    if not isinstance(cfg, dict) or not str(cfg.get('name') or '').strip():
        cfg = dict(cfg or {}, name='legacy')
    cfg = _sanitize_core(cfg)
    closes = [b.close for b in bars]
    rules = cfg['rules']
    out = {'atr': _atr(bars, 14)}
    if rules['ema_trend']['enabled']:
        out['ema'] = _ema(closes, max(5, min(int(rules['ema_trend']['period']), 400)))
    if rules['supertrend']['enabled']:
        p = max(3, min(int(rules['supertrend']['period']), 50))
        m = max(0.5, min(float(rules['supertrend']['mult']), 8.0))
        out['st_band'], out['st_dir'] = _supertrend(bars, p, m)
    if rules['rsi']['enabled']:
        out['rsi'] = _rsi(closes, max(3, min(int(rules['rsi']['period']), 50)))
    if rules['wavetrend']['enabled']:
        n1 = max(3, min(int(rules['wavetrend']['n1']), 40))
        n2 = max(5, min(int(rules['wavetrend']['n2']), 60))
        out['wt1'], out['wt2'] = _wavetrend(bars, n1=n1, n2=n2)
    if rules['donchian']['enabled']:
        out['dc_u'], out['dc_l'] = _donchian(bars, max(5, min(int(rules['donchian']['period']), 100)))
    if rules['bollinger']['enabled']:
        p = max(5, min(int(rules['bollinger']['period']), 100))
        sm = max(0.5, min(float(rules['bollinger']['std_mult']), 5.0))
        out['bb_u'], out['bb_m'], out['bb_l'] = _bollinger(closes, period=p, std_mult=sm)

    # Новые блоки считаются лениво: только если они включены в рецепте.
    needs_direction = (
        rules['adx_filter']['enabled'] or rules['atr_volatility']['enabled']
    )
    if needs_direction:
        trend_ema = _ema(closes, 50)
        out['ema_dir'] = [
            0 if v is None else (1 if close > v else (-1 if close < v else 0))
            for close, v in zip(closes, trend_ema)
        ]
    if rules['adx_filter']['enabled']:
        out['adx'] = _adx(bars, int(rules['adx_filter']['period']))
    if rules['atr_volatility']['enabled']:
        atr = _atr(bars, int(rules['atr_volatility']['period']))
        out['atr_pct'] = [
            None if a is None or c <= 0 else a / c * 100.0
            for a, c in zip(atr, closes)
        ]
    if rules['ema_cross']['enabled']:
        fast = _ema(closes, int(rules['ema_cross']['fast']))
        slow = _ema(closes, int(rules['ema_cross']['slow']))
        out['ema_fast'] = fast
        out['ema_slow'] = slow
        out['ema_fast_prev'] = [None] + fast[:-1]
        out['ema_slow_prev'] = [None] + slow[:-1]
    if rules['macd']['enabled']:
        out['macd'], out['macd_signal'] = _macd_series(
            closes,
            int(rules['macd']['fast']),
            int(rules['macd']['slow']),
            int(rules['macd']['signal']),
        )
    if rules['stochastic']['enabled']:
        out['stoch_k'], out['stoch_d'] = _stochastic(
            bars,
            int(rules['stochastic']['k_period']),
            int(rules['stochastic']['d_period']),
        )
    if rules['volume_spike']['enabled']:
        out['vol_sma'] = _sma(
            [b.volume for b in bars], int(rules['volume_spike']['period']),
        )
    if rules['mfi']['enabled']:
        out['mfi'] = _mfi(bars, int(rules['mfi']['period']))
    if rules['cci']['enabled']:
        out['cci'] = _cci(bars, int(rules['cci']['period']))
    for key, suffix in (('supertrend2', '2'), ('supertrend3', '3')):
        if rules[key]['enabled']:
            band, direction = _supertrend(
                bars,
                int(rules[key]['period']),
                float(rules[key]['mult']),
            )
            out[f'st_band{suffix}'] = band
            out[f'st_dir{suffix}'] = direction
    if rules['funding_oi']['enabled']:
        rate = (market_context or {}).get('funding_pct')
        out['funding_rate'] = [
            float(rate) if rate is not None else None for _ in bars
        ]
        # Исторический OI в Studio не загружается: блок работает как фильтр
        # текущего фандинга, а при включённом min_oi_change голоса не даёт.
        out['oi_change'] = [None] * len(bars)
    if rules['alts_vwma']['enabled']:
        base, upper, lower = _alts_strategy_bands(
            bars,
            period=int(rules['alts_vwma']['period']),
            upper_discount_pct=float(rules['alts_vwma']['upper_discount_pct']),
            fib_ratio=float(rules['alts_vwma']['fib_ratio']),
        )
        out['alts_vwma'] = base
        out['alts_upper'] = upper
        out['alts_lower'] = lower
    if rules['safety_trade']['enabled']:
        st_b = _safety_trade_bands(
            closes,
            period=int(rules['safety_trade']['period']),
            short_1_pct=float(rules['safety_trade']['short_1_pct']),
            short_2_pct=float(rules['safety_trade']['short_2_pct']),
            long_1_pct=float(rules['safety_trade']['long_1_pct']),
            long_2_pct=float(rules['safety_trade']['long_2_pct']),
        )
        out['st_sma12'] = st_b['mid']
        out['st_short1'] = st_b['short_1']
        out['st_short2'] = st_b['short_2']
        out['st_long1'] = st_b['long_1']
        out['st_long2'] = st_b['long_2']
    if rules['trader_01']['enabled']:
        t01_b = _trader_01_bands(
            bars,
            period=int(rules['trader_01']['period']),
            upper_1_mult=float(rules['trader_01']['upper_1_mult']),
            upper_2_mult=float(rules['trader_01']['upper_2_mult']),
        )
        out['t01_vwma'] = t01_b['mid']
        out['t01_u1'] = t01_b['upper_1']
        out['t01_u2'] = t01_b['upper_2']
        out['t01_l1'] = t01_b['lower_1']
        out['t01_l2'] = t01_b['lower_2']
    if rules['dca_pifagor']['enabled']:
        out['dca_pifagor_stub'] = compute_dca_pifagor_stub(bars)
    return out


def _score_bar(i: int, bars: list[Bar], series: dict, cfg: dict) -> tuple[str, int, int, list[dict]]:
    # Бэктестер передаёт рецепт из очереди задач, где новых ключей может не быть.
    if not isinstance(cfg, dict) or not str(cfg.get('name') or '').strip():
        cfg = dict(cfg or {}, name='legacy')
    cfg = _sanitize_core(cfg)
    rules = cfg['rules']
    close = bars[i].close
    long_votes = 0
    short_votes = 0
    details: list[dict] = []

    if rules['ema_trend']['enabled']:
        ema_val = series['ema'][i]
        if ema_val is not None:
            vote = 'LONG' if close > ema_val else 'SHORT'
            if vote == 'LONG':
                long_votes += 1
            else:
                short_votes += 1
            details.append({'rule': f"EMA{rules['ema_trend']['period']}", 'vote': vote, 'value': round(ema_val, 4)})

    if rules['supertrend']['enabled']:
        d = series['st_dir'][i]
        if d in (1, -1):
            vote = 'LONG' if d == 1 else 'SHORT'
            if vote == 'LONG':
                long_votes += 1
            else:
                short_votes += 1
            details.append({'rule': 'SuperTrend', 'vote': vote, 'value': round(series['st_band'][i] or 0, 4)})

    if rules['rsi']['enabled']:
        rv = series['rsi'][i]
        if rv is not None:
            vote = 'HOLD'
            if rv <= float(rules['rsi']['oversold']):
                vote = 'LONG'
                long_votes += 1
            elif rv >= float(rules['rsi']['overbought']):
                vote = 'SHORT'
                short_votes += 1
            details.append({'rule': f"RSI{rules['rsi']['period']}", 'vote': vote, 'value': round(rv, 2)})

    if rules['wavetrend']['enabled']:
        w1 = series['wt1'][i]
        w2 = series['wt2'][i]
        if w1 is not None and w2 is not None:
            vote = 'LONG' if w1 > w2 else 'SHORT'
            if vote == 'LONG':
                long_votes += 1
            else:
                short_votes += 1
            details.append({'rule': 'WaveTrend', 'vote': vote, 'value': round(w1, 2)})

    if rules['donchian']['enabled'] and i > 0:
        prev_u = series['dc_u'][i - 1]
        prev_l = series['dc_l'][i - 1]
        if prev_u is not None and prev_l is not None:
            vote = 'HOLD'
            if close >= prev_u:
                vote = 'LONG'
                long_votes += 1
            elif close <= prev_l:
                vote = 'SHORT'
                short_votes += 1
            details.append({'rule': f"Donchian{rules['donchian']['period']}", 'vote': vote, 'value': round(close, 4)})

    if rules['bollinger']['enabled']:
        bu = series['bb_u'][i]
        bl = series['bb_l'][i]
        if bu is not None and bl is not None:
            vote = 'HOLD'
            if close <= bl:
                vote = 'LONG'
                long_votes += 1
            elif close >= bu:
                vote = 'SHORT'
                short_votes += 1
            details.append({'rule': 'Bollinger', 'vote': vote, 'value': round(close, 4)})

    def _add_vote(vote: str, label: str, value: float) -> None:
        nonlocal long_votes, short_votes
        if vote == 'LONG':
            long_votes += 1
        elif vote == 'SHORT':
            short_votes += 1
        details.append({'rule': label, 'vote': vote, 'value': round(value, 4)})

    def _at(key: str):
        values = series.get(key)
        if not values or i >= len(values):
            return None
        return values[i]

    if rules['adx_filter']['enabled']:
        adx = _at('adx')
        direction = _at('ema_dir')
        if adx is not None and direction in (1, -1) and adx >= float(rules['adx_filter']['min_strength']):
            _add_vote('LONG' if direction == 1 else 'SHORT',
                      f"ADX{int(rules['adx_filter']['period'])}", adx)

    if rules['atr_volatility']['enabled']:
        atr_pct = _at('atr_pct')
        direction = _at('ema_dir')
        if (atr_pct is not None and direction in (1, -1)
                and float(rules['atr_volatility']['min_pct']) <= atr_pct <= float(rules['atr_volatility']['max_pct'])):
            _add_vote('LONG' if direction == 1 else 'SHORT', 'ATR Vol', atr_pct)

    if rules['ema_cross']['enabled']:
        fast, slow = _at('ema_fast'), _at('ema_slow')
        fast_prev, slow_prev = _at('ema_fast_prev'), _at('ema_slow_prev')
        if None not in (fast, slow, fast_prev, slow_prev):
            vote = 'HOLD'
            if fast_prev <= slow_prev and fast > slow:
                vote = 'LONG'
            elif fast_prev >= slow_prev and fast < slow:
                vote = 'SHORT'
            if vote != 'HOLD':
                _add_vote(vote, f"EMA {int(rules['ema_cross']['fast'])}/{int(rules['ema_cross']['slow'])} Cross", fast)

    if rules['macd']['enabled']:
        macd, signal = _at('macd'), _at('macd_signal')
        if macd is not None and signal is not None:
            _add_vote('LONG' if macd > signal else 'SHORT', 'MACD', macd)

    if rules['stochastic']['enabled']:
        k = _at('stoch_k')
        if k is not None:
            vote = 'HOLD'
            if k <= float(rules['stochastic']['oversold']):
                vote = 'LONG'
            elif k >= float(rules['stochastic']['overbought']):
                vote = 'SHORT'
            if vote != 'HOLD':
                _add_vote(vote, 'Stochastic', k)

    if rules['volume_spike']['enabled']:
        vol_sma = _at('vol_sma')
        if vol_sma and bars[i].volume >= vol_sma * float(rules['volume_spike']['multiplier']):
            _add_vote('LONG' if bars[i].close >= bars[i].open else 'SHORT',
                      'Volume Spike', bars[i].volume / vol_sma)

    if rules['mfi']['enabled']:
        mfi = _at('mfi')
        if mfi is not None:
            vote = 'HOLD'
            if mfi <= float(rules['mfi']['oversold']):
                vote = 'LONG'
            elif mfi >= float(rules['mfi']['overbought']):
                vote = 'SHORT'
            if vote != 'HOLD':
                _add_vote(vote, f"MFI{int(rules['mfi']['period'])}", mfi)

    if rules['cci']['enabled']:
        cci = _at('cci')
        threshold = float(rules['cci']['threshold'])
        if cci is not None:
            vote = 'HOLD'
            if cci <= -threshold:
                vote = 'LONG'
            elif cci >= threshold:
                vote = 'SHORT'
            if vote != 'HOLD':
                _add_vote(vote, f"CCI{int(rules['cci']['period'])}", cci)

    for key, suffix in (('supertrend2', '2'), ('supertrend3', '3')):
        if rules[key]['enabled']:
            direction = _at(f'st_dir{suffix}')
            band = _at(f'st_band{suffix}')
            if direction in (1, -1):
                _add_vote('LONG' if direction == 1 else 'SHORT',
                          f'SuperTrend{suffix}', band or 0.0)

    if rules['funding_oi']['enabled']:
        rate, oi_change = _at('funding_rate'), _at('oi_change')
        min_oi = float(rules['funding_oi']['min_oi_change'])
        if rate is not None and (min_oi <= 0 or (oi_change is not None and oi_change >= min_oi)):
            vote = 'HOLD'
            if rate >= float(rules['funding_oi']['high_threshold']):
                vote = 'SHORT'
            elif rate <= float(rules['funding_oi']['low_threshold']):
                vote = 'LONG'
            if vote != 'HOLD':
                _add_vote(vote, 'Funding/OI', rate)

    if rules['alts_vwma']['enabled']:
        upper = _at('alts_upper')
        if upper is not None and close < upper:
            _add_vote('LONG', f"ALTS VWMA{int(rules['alts_vwma']['period'])}", upper)

    if rules['safety_trade']['enabled']:
        sma12 = _at('st_sma12')
        l1 = _at('st_long1')
        s1 = _at('st_short1')
        if sma12 is not None and l1 is not None and s1 is not None:
            if close <= l1:
                _add_vote('LONG', 'Safety Trade (SMA12)', sma12)
            elif close >= s1:
                _add_vote('SHORT', 'Safety Trade (SMA12)', sma12)

    if rules['trader_01']['enabled']:
        l1 = _at('t01_l1')
        u1 = _at('t01_u1')
        if l1 is not None and close <= l1:
            _add_vote('LONG', f"Trader 01 VWMA{int(rules['trader_01']['period'])}", l1)
        elif u1 is not None and close >= u1:
            _add_vote('SHORT', f"Trader 01 VWMA{int(rules['trader_01']['period'])}", u1)

    if rules['dca_pifagor']['enabled']:
        dca_live = series.get('dca_pifagor_live')
        if dca_live and i == len(bars) - 1:
            score_val = int(dca_live.get('score') or 0)
            min_score = int(rules['dca_pifagor'].get('min_score') or 10)
            if score_val >= min_score:
                _add_vote('LONG', f"DCA Pifagor ({score_val}/15)", score_val)
            else:
                details.append({'rule': f"DCA Pifagor ({score_val}/15)", 'vote': 'HOLD', 'value': score_val})
        else:
            details.append({'rule': 'DCA Pifagor (0/15 — только live 1d)', 'vote': 'HOLD', 'value': 0})

    min_v = int(cfg['min_votes'])
    action = 'HOLD'
    if long_votes >= min_v and long_votes > short_votes:
        action = 'LONG'
    elif short_votes >= min_v and short_votes > long_votes:
        action = 'SHORT'
    return action, long_votes, short_votes, details


def _compute_stop_tp(
    side: str,
    entry: float,
    atr_val: float | None,
    cfg: dict,
    series: dict | None = None,
    i: int | None = None,
) -> tuple[float, float | None]:
    if cfg['stop_mode'] == 'atr' and atr_val and atr_val > 0:
        dist = atr_val * float(cfg['stop_atr_mult'])
    else:
        dist = entry * (float(cfg['stop_pct']) / 100.0)
    dist = max(dist, entry * 0.002)
    stop = entry - dist if side == 'LONG' else entry + dist
    tp_r = float(cfg.get('take_profit_r') or 0.0)
    tp = None
    if tp_r > 0:
        tp = entry + dist * tp_r if side == 'LONG' else entry - dist * tp_r

    if (
        series is not None
        and i is not None
        and (cfg.get('rules') or {}).get('safety_trade', {}).get('enabled')
    ):
        sma_series = series.get('st_sma12') or []
        l2_series = series.get('st_long2') or []
        s2_series = series.get('st_short2') or []
        sma_val = sma_series[i] if i < len(sma_series) else None
        pct_buf = max(0.01, float(cfg.get('stop_pct') or 5.0) / 100.0)
        if side == 'LONG':
            l2_val = l2_series[i] if i < len(l2_series) else None
            if l2_val is not None and l2_val > 0:
                stop = min(l2_val * 0.97, entry * (1.0 - pct_buf))
            if sma_val is not None and sma_val > entry:
                tp = sma_val
        elif side == 'SHORT':
            s2_val = s2_series[i] if i < len(s2_series) else None
            if s2_val is not None and s2_val > 0:
                stop = max(s2_val * 1.03, entry * (1.0 + pct_buf))
            if sma_val is not None and sma_val < entry:
                tp = sma_val

    return round(stop, 6), (round(tp, 6) if tp else None)


class StrategyStudioService:
    @classmethod
    def _db_items(cls) -> list[dict]:
        from apps.strategies.models import StudioStrategy

        return [dict(row.config) for row in StudioStrategy.objects.all()]

    @classmethod
    def _ensure_imported(cls) -> None:
        """Однократный импорт studio.json в пустую таблицу. Файл только читается."""
        from apps.strategies.models import StudioStrategy

        if StudioStrategy.objects.exists():
            return
        path = _studio_path()
        items: list[dict] = []
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(data, list):
                    items = [item for item in data if isinstance(item, dict)]
            except Exception:
                items = []
        if not items:
            items = [json.loads(json.dumps(s)) for s in DEFAULT_STRATEGIES]
        cls._upsert_many(items)

    @classmethod
    def _upsert_many(cls, items: list[dict]) -> None:
        """Полная синхронизация переданных конфигураций с таблицей StudioStrategy."""
        from apps.strategies.models import StudioStrategy

        keep_ids: set[str] = set()
        for raw in items:
            cfg = _sanitize_strategy(raw)
            strategy_id = cfg['id']
            keep_ids.add(strategy_id)
            row = StudioStrategy.objects.filter(pk=strategy_id).first()
            if row is None:
                StudioStrategy.objects.create(
                    id=strategy_id,
                    config=cfg,
                    config_hash=cfg['config_hash'],
                    builtin=cfg['builtin'],
                    is_active=cfg['active'],
                    version=1,
                )
                continue
            row.version = row.version + (0 if row.config_hash == cfg['config_hash'] else 1)
            row.config = cfg
            row.config_hash = cfg['config_hash']
            row.builtin = cfg['builtin']
            row.is_active = cfg['active']
            row.save()
        StudioStrategy.objects.exclude(pk__in=keep_ids).delete()

    @classmethod
    def list_strategies(cls) -> list[dict]:
        cls._ensure_imported()
        defaults = [json.loads(json.dumps(s)) for s in DEFAULT_STRATEGIES]
        items = cls._db_items()
        existing_ids = {str(item.get('id') or '') for item in items if isinstance(item, dict)}
        merged = list(items)
        for d in defaults:
            if d['id'] not in existing_ids:
                d_copy = json.loads(json.dumps(d))
                d_copy['active'] = False
                merged.append(_sanitize_strategy(d_copy))
        return merged

    @classmethod
    def get_active_strategy(cls) -> dict | None:
        items = cls.list_strategies()
        for item in items:
            if item.get('active'):
                return item
        return None

    @classmethod
    def _save_all(cls, items: list[dict]) -> None:
        """Единая точка записи; сохраняет конфигурации в БД, не трогая studio.json."""
        cls._upsert_many(items)

    @classmethod
    def save_strategy(cls, raw: dict) -> dict:
        from apps.strategies.snapshots import RadarSnapshotService

        cfg = _sanitize_strategy(raw)
        items = cls.list_strategies()
        replaced = False
        for idx, it in enumerate(items):
            if it.get('id') == cfg['id']:
                cfg['builtin'] = bool(it.get('builtin', False))
                cfg['active'] = bool(it.get('active', False))
                items[idx] = cfg
                replaced = True
                break
        if not replaced:
            cfg['builtin'] = False
            items.append(cfg)
        cls._save_all(items)
        RadarSnapshotService.invalidate(strategy_mode='STUDIO_ACTIVE')
        return cfg

    @classmethod
    def delete_strategy(cls, strategy_id: str) -> bool:
        from apps.strategies.snapshots import RadarSnapshotService

        items = cls.list_strategies()
        kept = [s for s in items if not (s.get('id') == strategy_id and not s.get('builtin'))]
        if len(kept) == len(items):
            return False
        cls._save_all(kept)
        RadarSnapshotService.invalidate(strategy_mode='STUDIO_ACTIVE')
        return True

    @classmethod
    def set_active(cls, strategy_id: str) -> dict:
        from apps.strategies.snapshots import RadarSnapshotService

        items = cls.list_strategies()
        found = None
        for it in items:
            it['active'] = (it.get('id') == strategy_id)
            if it['active']:
                found = it
        if not found:
            raise ValueError(f"Стратегия '{strategy_id}' не найдена.")
        cls._save_all(items)
        RadarSnapshotService.invalidate(strategy_mode='STUDIO_ACTIVE')
        return found

    @classmethod
    def activate_and_sync(cls, strategy_id: str, global_settings=None) -> tuple[dict, str]:
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.snapshots import RadarSnapshotService

        active = cls.set_active(strategy_id)
        gs = global_settings or SystemGlobalSettings.get_settings()
        target_mode = BUILTIN_TO_STRATEGY_MODE.get(active['id'], 'STUDIO_ACTIVE')
        if gs.strategy_mode != target_mode:
            gs.strategy_mode = target_mode
            gs.save(update_fields=['strategy_mode'])
            RadarSnapshotService.invalidate(strategy_mode='STUDIO_ACTIVE')
            if target_mode != 'STUDIO_ACTIVE':
                RadarSnapshotService.invalidate(strategy_mode=target_mode)
        return active, target_mode

    @classmethod
    def sync_from_global_mode(cls, strategy_mode: str) -> None:
        mode = str(strategy_mode or '').strip().upper()
        items = cls.list_strategies()
        target_builtin = STRATEGY_MODE_TO_BUILTIN.get(mode)
        if target_builtin:
            changed = False
            for it in items:
                want = (it.get('id') == target_builtin)
                if bool(it.get('active')) != want:
                    it['active'] = want
                    changed = True
            if changed:
                cls._save_all(items)
        elif mode == 'ALL':
            changed = False
            for it in items:
                want = (it.get('id') in ALL_MODE_PRESET_IDS)
                if bool(it.get('active')) != want:
                    it['active'] = want
                    changed = True
            if changed:
                cls._save_all(items)
        elif mode in ('AUTO', 'FUNDING_SQUEEZE', 'CARRY_ONLY'):
            changed = False
            for it in items:
                if it.get('active'):
                    it['active'] = False
                    changed = True
            if changed:
                cls._save_all(items)

    @classmethod
    def _load_bars(cls, pair: TradingPair, timeframe: str, limit: int = 500) -> list[Bar]:
        rows = list(
            Candle.objects.filter(
                pair=pair,
                timeframe=timeframe,
                timestamp__lte=closed_candle_cutoff(timeframe),
            ).order_by('-timestamp')[:limit]
        )
        rows.reverse()
        return [
            Bar(c.timestamp, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
            for c in rows
        ]

    @classmethod
    def evaluate_live(
        cls, raw_cfg: dict, pair: TradingPair,
        market_context: dict | None = None,
    ) -> dict:
        cfg = _sanitize_strategy(raw_cfg)
        bars = cls._load_bars(pair, cfg['timeframe'], limit=300)
        if len(bars) < 30:
            return {
                'action': 'HOLD',
                'symbol': pair.symbol,
                'timeframe': cfg['timeframe'],
                'bars_count': len(bars),
                'long_votes': 0,
                'short_votes': 0,
                'rule_votes': [],
                'arbiter': None,
                'reason': f"Недостаточно закрытых свечей ({len(bars)} < 30). Загрузите историю в Сводке.",
            }

        series = _precompute_series(bars, cfg, market_context=market_context)
        if cfg['rules']['dca_pifagor']['enabled']:
            from apps.market_data.indicators import _load_deep_btc_daily_bars, compute_dca_pifagor
            from apps.market_data.onchain_dca import load_cached_onchain_snapshot

            daily_bars = bars if cfg['timeframe'] == '1d' and len(bars) >= 1400 else cls._load_bars(pair, '1d', limit=1600)
            macro_btc = None if len(daily_bars) >= 1400 else _load_deep_btc_daily_bars(limit=1600)
            series['dca_pifagor_live'] = compute_dca_pifagor(
                bars,
                daily_bars=daily_bars,
                macro_btc_daily_bars=macro_btc,
                onchain_snapshot=load_cached_onchain_snapshot(trigger_async_refresh=False),
            )
        i = len(bars) - 1
        action, lv, sv, details = _score_bar(i, bars, series, cfg)
        entry = round(bars[i].close, 6)
        stop, tp = (None, None)
        if action in ('LONG', 'SHORT'):
            stop, tp = _compute_stop_tp(action, entry, series['atr'][i], cfg, series=series, i=i)

        # Сила сетапа: насколько цена ушла от EMA-тренда в единицах ATR.
        # Чем дальше, тем сильнее направленное движение — так планировщик
        # выбирает, какие карточки создавать при лимите на цикл.
        setup_strength = 0.0
        atr_val = series['atr'][i] if series.get('atr') else None
        ema_val = series['ema'][i] if series.get('ema') else None
        if atr_val and atr_val > 0 and ema_val is not None:
            setup_strength = round(abs(entry - ema_val) / atr_val, 4)

        rules = cfg['rules']
        metrics: dict = {}
        if rules['alts_vwma']['enabled']:
            metrics['alts_vwma'] = round(series['alts_vwma'][i], 6) if series['alts_vwma'][i] is not None else None
            metrics['alts_upper'] = round(series['alts_upper'][i], 6) if series['alts_upper'][i] is not None else None
            metrics['alts_lower'] = round(series['alts_lower'][i], 6) if series['alts_lower'][i] is not None else None
        if rules['safety_trade']['enabled']:
            metrics['safety_sma12'] = round(series['st_sma12'][i], 6) if series['st_sma12'][i] is not None else None
            metrics['safety_long1'] = round(series['st_long1'][i], 6) if series['st_long1'][i] is not None else None
            metrics['safety_long2'] = round(series['st_long2'][i], 6) if series['st_long2'][i] is not None else None
            metrics['safety_short1'] = round(series['st_short1'][i], 6) if series['st_short1'][i] is not None else None
            metrics['safety_short2'] = round(series['st_short2'][i], 6) if series['st_short2'][i] is not None else None
        if rules['trader_01']['enabled']:
            metrics['trader01_vwma'] = round(series['t01_vwma'][i], 6) if series['t01_vwma'][i] is not None else None
            metrics['trader01_u1'] = round(series['t01_u1'][i], 6) if series['t01_u1'][i] is not None else None
            metrics['trader01_u2'] = round(series['t01_u2'][i], 6) if series['t01_u2'][i] is not None else None
            metrics['trader01_l1'] = round(series['t01_l1'][i], 6) if series['t01_l1'][i] is not None else None
            metrics['trader01_l2'] = round(series['t01_l2'][i], 6) if series['t01_l2'][i] is not None else None
        dca_payload = series.get('dca_pifagor_live') or series.get('dca_pifagor_stub')
        if rules['dca_pifagor']['enabled'] and dca_payload:
            metrics['dca_pifagor'] = {
                'score': dca_payload['score'],
                'threshold': dca_payload['threshold'],
                'total': dca_payload['total'],
                'available_metrics': dca_payload.get('available_metrics', 0),
                'status': dca_payload['status'],
            }

        # Арбитр намеренно не вызывается здесь: resolver.py уже использует этот
        # контур, а terminal_api.py применяет арбитр позже с полным контекстом.
        # Превью Studio получает арбитр через evaluate_with_arbiter().
        arbiter = None

        return {
            'action': action,
            'symbol': pair.symbol,
            'timeframe': cfg['timeframe'],
            'signal_at': bars[i].ts.isoformat(),
            'bars_count': len(bars),
            'entry_price': entry,
            'stop_loss': stop,
            'take_profit': tp,
            'long_votes': lv,
            'short_votes': sv,
            'min_votes': cfg['min_votes'],
            'setup_strength': setup_strength,
            'require_reduce_only_stop': bool(rules['safety_trade']['enabled']),
            'enforce_arbiter_veto': bool(rules['alts_vwma']['enabled'] and rules['rag_arbiter']['enabled']),
            'metrics': metrics,
            'rule_votes': details,
            'arbiter': arbiter,
        }

    @classmethod
    def evaluate_with_arbiter(
        cls,
        raw_cfg: dict,
        pair: TradingPair,
        account,
        settings=None,
    ) -> dict:
        """Сигнал для превью Studio с арбитром, получившим реальный контекст.

        `settings` сохранён в сигнатуре для единообразия с evaluate_active_strategy;
        арбитр сам читает глобальные настройки, базу знаний и контекст источников.
        """
        cfg = _sanitize_strategy(raw_cfg)
        try:
            snapshot = get_pair_market_snapshot(pair)
            funding_pct = snapshot.get('funding_pct')
        except Exception:
            snapshot = {}
            funding_pct = None
        # Блок фандинга работает в живом сигнале; в бэктесте исторический
        # фандинг/OI в Studio не загружается, поэтому голоса он не даёт.
        live = cls.evaluate_live(cfg, pair, market_context=snapshot)
        funding_available = funding_pct is not None
        if not funding_available:
            note = 'Нет данных о фандинге по паре: арбитр использует значение 0.'
            live['reason'] = ' '.join(
                part for part in (str(live.get('reason') or '').strip(), note) if part
            )
            live['funding_note'] = note

        signal = {
            **live,
            'pair': pair.symbol,
            'strategy': cfg['id'],
            'metrics': {'funding_rate_pct': float(funding_pct) if funding_available else 0.0},
        }

        try:
            from apps.decision.fundamentals import FundamentalRegimeService

            fundamental_snapshot = FundamentalRegimeService.get_snapshot()
        except Exception:
            fundamental_snapshot = None
        try:
            from apps.decision.influencer_context import InfluencerContextService

            influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
        except Exception:
            influencer_ctx = None

        arbiter = SignalArbiter.evaluate(
            signal,
            account=account,
            fundamental_snapshot=fundamental_snapshot,
            influencer_ctx=influencer_ctx,
        )
        return {**live, 'arbiter': arbiter}

    @classmethod
    def backtest(cls, raw_cfg: dict, pair: TradingPair, limit: int = 500, fee_pct: float = 0.05) -> dict:
        cfg = _sanitize_strategy(raw_cfg)
        bars = cls._load_bars(pair, cfg['timeframe'], limit=limit)
        if len(bars) < 60:
            return {
                'ok': False,
                'error': f"Недостаточно свечей для бэктеста ({len(bars)} < 60). Загрузите историю в Сводке.",
                'bars_count': len(bars),
            }

        series = _precompute_series(bars, cfg)
        equity = 1000.0
        peak = equity
        max_dd = 0.0
        risk_pct = 0.01
        fee_rate = fee_pct / 100.0
        step_r = float(cfg['trailing_step_r'])

        pos = None
        trades: list[dict] = []

        for i in range(30, len(bars)):
            b = bars[i]
            if pos is not None:
                hit_exit = None
                exit_reason = ''
                if pos['side'] == 'LONG':
                    if b.low <= pos['stop']:
                        hit_exit, exit_reason = pos['stop'], 'Stop'
                    elif pos['tp'] and b.high >= pos['tp']:
                        hit_exit, exit_reason = pos['tp'], 'TP'
                    else:
                        # Stepped trailing
                        r_now = (b.high - pos['entry']) / pos['risk']
                        steps = math.floor(r_now / step_r)
                        if steps >= 1:
                            new_stop = pos['entry'] + (steps - 1) * step_r * pos['risk']
                            if new_stop > pos['stop']:
                                pos['stop'] = new_stop
                else:
                    if b.high >= pos['stop']:
                        hit_exit, exit_reason = pos['stop'], 'Stop'
                    elif pos['tp'] and b.low <= pos['tp']:
                        hit_exit, exit_reason = pos['tp'], 'TP'
                    else:
                        r_now = (pos['entry'] - b.low) / pos['risk']
                        steps = math.floor(r_now / step_r)
                        if steps >= 1:
                            new_stop = pos['entry'] - (steps - 1) * step_r * pos['risk']
                            if new_stop < pos['stop']:
                                pos['stop'] = new_stop

                if hit_exit is not None:
                    raw_r = (
                        (hit_exit - pos['entry']) / pos['risk']
                        if pos['side'] == 'LONG'
                        else (pos['entry'] - hit_exit) / pos['risk']
                    )
                    notional = (equity * risk_pct) / (pos['risk'] / pos['entry'])
                    notional = min(notional, equity * 3.0)
                    gross = notional * ((hit_exit - pos['entry']) / pos['entry'] if pos['side'] == 'LONG' else (pos['entry'] - hit_exit) / pos['entry'])
                    fees = notional * fee_rate * 2.0
                    pnl = gross - fees
                    equity += pnl
                    peak = max(peak, equity)
                    dd = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
                    max_dd = max(max_dd, dd)
                    trades.append({
                        'side': pos['side'],
                        'entry': round(pos['entry'], 4),
                        'exit': round(hit_exit, 4),
                        'r': round(raw_r, 2),
                        'pnl': round(pnl, 2),
                        'reason': exit_reason,
                        'time': b.ts.isoformat() if hasattr(b.ts, 'isoformat') else str(b.ts),
                    })
                    pos = None
                continue

            action, _, _, _ = _score_bar(i, bars, series, cfg)
            if action in ('LONG', 'SHORT'):
                entry = b.close
                stop, tp = _compute_stop_tp(action, entry, series['atr'][i], cfg, series=series, i=i)
                risk = abs(entry - stop)
                if risk > 0:
                    pos = {'side': action, 'entry': entry, 'stop': stop, 'tp': tp, 'risk': risk}

        wins = [t for t in trades if t['pnl'] > 0]
        losses = [t for t in trades if t['pnl'] <= 0]
        gross_win = sum(t['pnl'] for t in wins)
        gross_loss = abs(sum(t['pnl'] for t in losses))
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        avg_r = sum(t['r'] for t in trades) / len(trades) if trades else 0.0

        return {
            'ok': True,
            'symbol': pair.symbol,
            'timeframe': cfg['timeframe'],
            'bars_count': len(bars),
            'trades_count': len(trades),
            'winrate_pct': round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
            'net_return_pct': round((equity - 1000.0) / 1000.0 * 100.0, 2),
            'max_drawdown_pct': round(max_dd, 2),
            'profit_factor': round(pf, 2),
            'avg_r': round(avg_r, 2),
            'recent_trades': trades[-15:][::-1],
        }
