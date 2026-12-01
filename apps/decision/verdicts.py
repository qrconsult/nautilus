"""Вход теневого вердикта ИИ: что видела система в момент сигнала.

Модуль собирает плоский словарь «как выглядел сетап на момент создания
карточки» и считает его отпечаток. Сети здесь нет: вызов провайдера и
запись вердикта — следующий слой.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from decimal import Decimal

from apps.decision.historical_stats import HistoricalStatsService
from apps.market_data.indicators import indicator_snapshot

logger = logging.getLogger(__name__)

PROMPT_VERSION = 'v1'

_BASE_RATES_UNAVAILABLE = {'available': False, 'sample_size': 0, 'summary_line': ''}

# Контракт пустого ряда индикаторов из Task 1 — ровно то, что возвращает
# indicator_snapshot, когда закрытых свечей нет.
_INDICATORS_UNAVAILABLE = {
    'close': None,
    'ema200': None,
    'ema50': None,
    'rsi14': None,
    'supertrend': [None, None, None],
    'atr_pct': None,
    'bars': 0,
    'last_candle_at': None,
}


def _empty_indicators() -> dict:
    """Свежая копия пустого снимка: список внутри не должен быть общим."""
    snapshot = dict(_INDICATORS_UNAVAILABLE)
    snapshot['supertrend'] = [None, None, None]
    return snapshot


def _as_float(value) -> float | None:
    """Decimal/строка/число → float; None, если значение отсутствует или битое."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_iso(value) -> str | None:
    """datetime → ISO-строка; строки и None пропускаются как есть."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _rr_ratio(side: str, entry, stop, take_profit) -> float | None:
    """Отношение прибыли к риску; None, если тейка/стопа нет или риск нулевой."""
    entry_f = _as_float(entry)
    stop_f = _as_float(stop)
    take_f = _as_float(take_profit)
    if entry_f is None or stop_f is None or take_f is None:
        return None
    if side == 'SHORT':
        numerator = entry_f - take_f
        denominator = stop_f - entry_f
    else:
        numerator = take_f - entry_f
        denominator = entry_f - stop_f
    if not denominator:
        return None
    return numerator / denominator


class SignalVerdictService:
    """Сбор входа теневого вердикта; вызов провайдера — в следующей задаче."""

    @staticmethod
    def build_input(proposal) -> dict:
        signal = proposal.signal or {}
        metrics = signal.get('metrics') or {}
        timeframe = str(signal.get('timeframe') or '1h')
        side = str(proposal.side or '').upper()

        entry_price = _as_float(proposal.entry_price)
        stop_loss = _as_float(proposal.stop_loss_price)
        take_profit = _as_float(proposal.take_profit_price)

        # Статистика может не посчитаться (нет истории, битые данные) — вход
        # обязан собраться всё равно, иначе одна пара роняет весь теневой проход.
        base_rates = dict(_BASE_RATES_UNAVAILABLE)
        try:
            computed = HistoricalStatsService.compute_setup_base_rates(
                proposal.pair,
                action=side,
                funding_rate_pct=_as_float(metrics.get('funding_rate_pct')),
                oi_change_24h_pct=_as_float(metrics.get('oi_change_24h_pct')),
                timeframe=timeframe,
                now=proposal.created_at,
            )
            base_rates = {
                'available': bool(computed.get('available')),
                'sample_size': int(computed.get('sample_size') or 0),
                'summary_line': str(computed.get('summary_line') or ''),
            }
        except Exception as exc:
            logger.debug("Базовые ставки недоступны для %s: %s", proposal.pair, exc)

        # Снимок индикаторов может упасть на битой свече — по той же причине,
        # что и базовые ставки: одна пара не должна ронять теневой проход.
        try:
            indicators = indicator_snapshot(
                proposal.pair, timeframe, now=proposal.created_at,
            )
        except Exception as exc:
            logger.debug("Индикаторы недоступны для %s: %s", proposal.pair, exc)
            indicators = _empty_indicators()

        return {
            'pair': proposal.pair.symbol,
            'side': side,
            'strategy': str(signal.get('strategy') or ''),
            'timeframe': timeframe,
            'entry_price': entry_price,
            'stop_loss': stop_loss,
            'take_profit': take_profit,
            'stop_pct': _as_float(signal.get('stop_pct')),
            'rr_ratio': _rr_ratio(side, entry_price, stop_loss, take_profit),
            'rules_reason': str(proposal.reason or ''),
            'signal_at': _as_iso(signal.get('signal_at')) or _as_iso(proposal.created_at),
            'derivatives': {
                'funding_rate_pct': _as_float(metrics.get('funding_rate_pct')),
                'oi_usd': _as_float(metrics.get('oi_usd')),
                'oi_change_24h_pct': _as_float(metrics.get('oi_change_24h_pct')),
            },
            'indicators': indicators,
            'base_rates': base_rates,
        }

    @staticmethod
    def input_digest(snapshot: dict) -> str:
        payload = json.dumps(
            snapshot, sort_keys=True, ensure_ascii=False, default=str,
        )
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()
