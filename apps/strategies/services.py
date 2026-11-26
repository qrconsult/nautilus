import logging
from decimal import Decimal

from apps.market_data.models import DerivativesMetric, Candle
from apps.market_data.quality import DataQualityChecker, closed_candle_cutoff
from apps.exchanges.models import TradingPair

logger = logging.getLogger(__name__)


class FundingOISqueezeStrategy:
    """
    Стратегия «Funding Squeeze» (сжатие перегретого фандинга).

    Логика (фактическая):
    1. Funding <= low_funding_threshold  → LONG (перегрев шортистов, short squeeze).
    2. Funding >= high_funding_threshold → SHORT (перегрев лонгистов, long liquidation cascade).

    Open Interest собирается и отдается в metrics, но в правиле входа пока НЕ участвует.
    Пороги и проценты стопа/тейка берутся из активных StrategyParams (если есть),
    иначе — значения по умолчанию.
    """

    DEFAULT_HIGH_FUNDING = Decimal('0.0003')    # 0.03%
    DEFAULT_LOW_FUNDING = Decimal('-0.0002')    # -0.02%
    DEFAULT_STOP_LOSS_PCT = Decimal('0.015')
    DEFAULT_TAKE_PROFIT_PCT = Decimal('0.045')

    def __init__(
        self,
        high_funding_threshold=DEFAULT_HIGH_FUNDING,
        low_funding_threshold=DEFAULT_LOW_FUNDING,
        stop_loss_pct=DEFAULT_STOP_LOSS_PCT,
        take_profit_pct=DEFAULT_TAKE_PROFIT_PCT,
    ):
        self.high_funding = Decimal(str(high_funding_threshold))
        self.low_funding = Decimal(str(low_funding_threshold))
        self.stop_loss_pct = Decimal(str(stop_loss_pct))
        self.take_profit_pct = Decimal(str(take_profit_pct))

    @classmethod
    def from_db(cls, symbol: str, account=None):
        """
        Создает стратегию с параметрами, сохраненными для этой пары
        (последние активные StrategyParams), иначе — с дефолтами.
        """
        from apps.strategies.models import StrategyParams

        strategy = cls()
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        pair = pair_qs.filter(exchange=account).first() if account is not None else pair_qs.first()
        if not pair:
            return strategy

        params = StrategyParams.objects.filter(pair=pair, is_active=True).order_by('-created_at').first()
        if params:
            strategy.high_funding = params.high_funding_threshold
            strategy.low_funding = params.low_funding_threshold
            strategy.stop_loss_pct = params.stop_loss_pct
            strategy.take_profit_pct = params.take_profit_pct
            logger.debug(f"Загружены StrategyParams для {pair.symbol}: {params}")
        return strategy

    def _resolve_pair(self, symbol: str, account=None) -> TradingPair | None:
        """
        Пара ищется строго по бирже: метрики одной биржи не должны
        анализироваться на паре другой.
        """
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return pair_qs.filter(exchange=account).first()
        return pair_qs.filter(exchange__isnull=False).order_by('id').first() or pair_qs.first()

    def analyze(self, symbol="BTC/USDT:USDT", account=None) -> dict:
        pair = self._resolve_pair(symbol, account)
        if not pair:
            return {"action": "HOLD", "reason": "Пара не найдена"}

        quality = DataQualityChecker.check_pair(pair, '1h', lookback=120)
        if not quality['ok']:
            return {
                "action": "HOLD",
                "reason": "Данные не прошли проверку качества: " + "; ".join(
                    i['message'] for i in quality['issues'] if i['severity'] == 'ERROR'
                ),
                "quality": quality,
            }

        # Последняя метрика деривативов
        metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
        if not metric:
            return {"action": "HOLD", "reason": "Нет данных Funding/OI"}

        # Только закрытая свеча: текущая формирующаяся не должна влиять на решение.
        last_candle = (
            Candle.objects.filter(
                pair=pair, timeframe='1h',
                timestamp__lte=closed_candle_cutoff('1h'),
            ).order_by('-timestamp').first()
        )
        current_price = metric.mark_price or (last_candle.close if last_candle else Decimal('0.0'))

        funding = metric.funding_rate
        oi_usd = metric.open_interest_usd or Decimal('0.0')

        # 1. Сетап на Short Squeeze (перегрев шортистов)
        if funding <= self.low_funding:
            stop_loss = current_price * (Decimal('1.0') - self.stop_loss_pct)
            take_profit = current_price * (Decimal('1.0') + self.take_profit_pct)
            return {
                "pair": symbol,
                "action": "LONG",
                "confidence": 0.82,
                "entry_price": current_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "reason": f"Отрицательный фандинг ({funding*100:.4f}%). Ритейл агрессивно шортит дно. Риск выноса шортов вверх.",
                "metrics": {
                    "funding_rate_pct": float(funding * 100),
                    "oi_usd": float(oi_usd),
                }
            }

        # 2. Сетап на Long Liquidation Cascade (перегрев лонгистов)
        elif funding >= self.high_funding:
            stop_loss = current_price * (Decimal('1.0') + self.stop_loss_pct)
            take_profit = current_price * (Decimal('1.0') - self.take_profit_pct)
            return {
                "pair": symbol,
                "action": "SHORT",
                "confidence": 0.85,
                "entry_price": current_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "reason": f"Экстремально высокий фандинг ({funding*100:.4f}%). Лонги платят огромную премию, открытый интерес перегружен. Высокая вероятность каскада ликвидаций вниз.",
                "metrics": {
                    "funding_rate_pct": float(funding * 100),
                    "oi_usd": float(oi_usd),
                }
            }

        return {
            "pair": symbol,
            "action": "HOLD",
            "confidence": 0.0,
            "reason": f"Фандинг в нейтральной зоне ({funding*100:.4f}%). Явного перекоса ликвидности нет.",
            "metrics": {
                "funding_rate_pct": float(funding * 100),
                "oi_usd": float(oi_usd),
            }
        }


class ModerateTrendStrategy:
    """
    Умеренный трендовый режим для 1h/4h: тренд + откат + ATR-стоп.

    Почему не «просто покупать всё, что растёт»:
    - вход только по направлению EMA50/EMA200;
    - RSI должен показать откат, а не погоню за ценой;
    - funding не должен быть перегрет в сторону входа;
    - стоп и тейк привязаны к ATR, а не к фиксированным процентам.

    Стратегия не обещает прибыль. Её задача — давать проверяемые,
    редкие сетапы, которые можно оценить walk-forward бэктестом.
    """
    DEFAULT_EMA_FAST = 20
    DEFAULT_EMA_SLOW = 50
    DEFAULT_EMA_TREND = 200
    DEFAULT_RSI_BUY_MAX = 45.0
    DEFAULT_RSI_SELL_MIN = 55.0
    DEFAULT_ATR_STOP_MULT = 2.0
    DEFAULT_ATR_TP_MULT = 3.0
    DEFAULT_MIN_ATR_PCT = 0.004
    DEFAULT_MAX_ATR_PCT = 0.08
    DEFAULT_MAX_FUNDING_LONG = Decimal('0.0008')
    DEFAULT_MIN_FUNDING_SHORT = Decimal('-0.0008')

    @classmethod
    def from_db(cls, symbol: str, account=None):
        # Параметры умеренного режима пока фиксированы; grid для walk-forward
        # находится в BacktestEngine._default_grid.
        return cls()

    def _resolve_pair(self, symbol: str, account=None) -> TradingPair | None:
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return pair_qs.filter(exchange=account).first()
        return pair_qs.filter(exchange__isnull=False).order_by('id').first() or pair_qs.first()

    def analyze(self, symbol="BTC/USDT:USDT", account=None) -> dict:
        from apps.strategies.backtest import Bar, _atr, _ema, _rsi

        pair = self._resolve_pair(symbol, account)
        if not pair:
            return {"action": "HOLD", "reason": "Пара не найдена", "strategy": "moderate_trend"}

        quality = DataQualityChecker.check_pair(pair, '1h', lookback=260)
        if not quality['ok']:
            return {
                "action": "HOLD", "strategy": "moderate_trend", "pair": symbol,
                "reason": "Данные не прошли проверку качества: " + "; ".join(
                    i['message'] for i in quality['issues'] if i['severity'] == 'ERROR'
                ),
                "quality": quality,
            }

        candles = list(
            Candle.objects.filter(
                pair=pair, timeframe='1h',
                timestamp__lte=closed_candle_cutoff('1h'),
            )
            .order_by('-timestamp')[:260]
        )
        candles.reverse()
        if len(candles) < 220:
            return {
                "action": "HOLD", "strategy": "moderate_trend", "pair": symbol,
                "reason": f"Недостаточно свечей для тренда: {len(candles)} < 220. Запустите sync_history.",
            }

        bars = [
            Bar(c.timestamp, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
            for c in candles
        ]
        closes = [b.close for b in bars]
        ema_fast = _ema(closes, self.DEFAULT_EMA_FAST)
        ema_slow = _ema(closes, self.DEFAULT_EMA_SLOW)
        ema_trend = _ema(closes, self.DEFAULT_EMA_TREND)
        rsi = _rsi(closes, 14)
        atr = _atr(bars, 14)
        i = len(bars) - 1

        if None in (ema_fast[i], ema_slow[i], ema_trend[i], rsi[i], atr[i]):
            return {
                "action": "HOLD", "strategy": "moderate_trend", "pair": symbol,
                "reason": "Индикаторы ещё не прогрелись.",
            }

        metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
        price = float(metric.mark_price) if metric and metric.mark_price else closes[i]
        funding = Decimal(str(metric.funding_rate if metric else 0))
        oi_usd = float(metric.open_interest_usd or 0) if metric else 0.0
        atr_pct = atr[i] / price if price > 0 else 0.0

        if atr_pct < self.DEFAULT_MIN_ATR_PCT or atr_pct > self.DEFAULT_MAX_ATR_PCT:
            return {
                "action": "HOLD", "strategy": "moderate_trend", "pair": symbol,
                "reason": f"Волатильность вне рабочего диапазона: ATR {atr_pct*100:.2f}%.",
                "metrics": {"funding_rate_pct": float(funding*100), "oi_usd": oi_usd, "atr_pct": atr_pct*100},
            }

        uptrend = ema_fast[i] > ema_slow[i] and closes[i] > ema_trend[i]
        downtrend = ema_fast[i] < ema_slow[i] and closes[i] < ema_trend[i]
        stop_pct = min(0.08, max(0.005, atr_pct * self.DEFAULT_ATR_STOP_MULT))
        tp_pct = min(0.20, max(0.01, atr_pct * self.DEFAULT_ATR_TP_MULT))

        if uptrend and rsi[i] <= self.DEFAULT_RSI_BUY_MAX and funding <= self.DEFAULT_MAX_FUNDING_LONG:
            return {
                "pair": symbol,
                "strategy": "moderate_trend",
                "action": "LONG",
                "confidence": 0.70,
                "entry_price": price,
                "stop_loss": price * (1 - stop_pct),
                "take_profit": price * (1 + tp_pct),
                "reason": (
                    f"Умеренный LONG: EMA20>EMA50, цена>EMA200, RSI={rsi[i]:.1f} (откат), "
                    f"funding={funding*100:.4f}%, ATR={atr_pct*100:.2f}%. "
                    f"Стоп {stop_pct*100:.2f}%, тейк {tp_pct*100:.2f}%."
                ),
                "metrics": {
                    "funding_rate_pct": float(funding * 100),
                    "oi_usd": oi_usd,
                    "atr_pct": atr_pct * 100,
                    "rsi": rsi[i],
                },
            }

        if downtrend and rsi[i] >= self.DEFAULT_RSI_SELL_MIN and funding >= self.DEFAULT_MIN_FUNDING_SHORT:
            return {
                "pair": symbol,
                "strategy": "moderate_trend",
                "action": "SHORT",
                "confidence": 0.70,
                "entry_price": price,
                "stop_loss": price * (1 + stop_pct),
                "take_profit": price * (1 - tp_pct),
                "reason": (
                    f"Умеренный SHORT: EMA20<EMA50, цена<EMA200, RSI={rsi[i]:.1f}, "
                    f"funding={funding*100:.4f}%, ATR={atr_pct*100:.2f}%. "
                    f"Стоп {stop_pct*100:.2f}%, тейк {tp_pct*100:.2f}%."
                ),
                "metrics": {
                    "funding_rate_pct": float(funding * 100),
                    "oi_usd": oi_usd,
                    "atr_pct": atr_pct * 100,
                    "rsi": rsi[i],
                },
            }

        return {
            "action": "HOLD",
            "strategy": "moderate_trend",
            "pair": symbol,
            "reason": (
                f"Нет сетапа: trend={'up' if uptrend else ('down' if downtrend else 'flat')}, "
                f"RSI={rsi[i]:.1f}, funding={funding*100:.4f}%, ATR={atr_pct*100:.2f}%."
            ),
            "metrics": {
                "funding_rate_pct": float(funding * 100),
                "oi_usd": oi_usd,
                "atr_pct": atr_pct * 100,
                "rsi": rsi[i],
            },
        }


def build_trailing_ladder(
    side: str,
    entry_price: float,
    initial_stop: float,
    step_r: float = 1.0,
    steps: int = 4,
) -> list[dict]:
    """
    Рассчитывает лесенку переноса стоп-лосса по ступенчатому трейлингу.

    Пример (step_r=1.0, LONG):
    - цена достигает +1.0R -> переносим стоп в безубыток (0R)
    - цена достигает +2.0R -> переносим стоп на +1.0R
    - цена достигает +3.0R -> переносим стоп на +2.0R
    """
    entry = float(entry_price)
    stop = float(initial_stop)
    risk = abs(entry - stop)
    if entry <= 0 or risk <= 0 or step_r <= 0:
        return []

    direction = 1.0 if side == 'LONG' else -1.0
    ladder: list[dict] = []
    for k in range(1, steps + 1):
        trigger_r = round(k * step_r, 2)
        lock_r = round((k - 1) * step_r, 2)
        trigger_price = entry + direction * trigger_r * risk
        new_stop = entry + direction * lock_r * risk
        label = "БУ (0R)" if lock_r == 0 else f"+{lock_r:g}R"
        ladder.append({
            'step': k,
            'trigger_r': trigger_r,
            'lock_r': lock_r,
            'label': label,
            'trigger_price': round(trigger_price, 4),
            'new_stop': round(new_stop, 4),
        })
    return ladder


class TripleSuperTrendStrategy:
    """
    Боевая трендовая стратегия 4h (Triple SuperTrend + EMA200 + ступенчатый трейлинг).

    Отобрана по результатам Walk-Forward и проверки устойчивости параметров на 3-летней
    истории BTC/ETH (4h): 3 линии SuperTrend (10,1.0), (11,2.0), (12,3.0) + EMA200 +
    фильтр фандинга + ступенчатый трейлинг 1.0R без жёсткого потолка профита.
    """
    TIMEFRAME = '4h'
    DEFAULT_EMA_TREND = 200
    DEFAULT_MIN_CONFIRM = 3
    DEFAULT_TREND_FILTER = True
    DEFAULT_STEP_R = 1.0
    DEFAULT_MAX_FUNDING_LONG = Decimal('0.0008')
    DEFAULT_MIN_FUNDING_SHORT = Decimal('-0.0008')

    def __init__(
        self,
        min_confirm: int = DEFAULT_MIN_CONFIRM,
        trend_filter: bool = DEFAULT_TREND_FILTER,
        step_r: float = DEFAULT_STEP_R,
    ):
        self.min_confirm = min_confirm
        self.trend_filter = trend_filter
        self.step_r = step_r

    @classmethod
    def from_db(cls, symbol: str, account=None):
        return cls()

    def _resolve_pair(self, symbol: str, account=None) -> TradingPair | None:
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return pair_qs.filter(exchange=account).first()
        return pair_qs.filter(exchange__isnull=False).order_by('id').first() or pair_qs.first()

    def analyze(self, symbol="BTC/USDT:USDT", account=None) -> dict:
        from apps.strategies.backtest import Bar, _ema, _supertrend

        pair = self._resolve_pair(symbol, account)
        if not pair:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": self.TIMEFRAME, "reason": "Пара не найдена",
            }

        quality = DataQualityChecker.check_pair(pair, self.TIMEFRAME, lookback=260)
        if not quality['ok']:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": self.TIMEFRAME, "pair": symbol,
                "reason": "Данные 4h не прошли проверку качества: " + "; ".join(
                    i['message'] for i in quality['issues'] if i['severity'] == 'ERROR'
                ),
                "quality": quality,
            }

        candles = list(
            Candle.objects.filter(
                pair=pair, timeframe=self.TIMEFRAME,
                timestamp__lte=closed_candle_cutoff(self.TIMEFRAME),
            )
            .order_by('-timestamp')[:260]
        )
        candles.reverse()
        if len(candles) < 220:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": self.TIMEFRAME, "pair": symbol,
                "reason": f"Недостаточно 4h свечей: {len(candles)} < 220. Запустите sync_history --timeframe 4h.",
            }

        bars = [
            Bar(c.timestamp, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume))
            for c in candles
        ]
        closes = [b.close for b in bars]
        ema_trend = _ema(closes, self.DEFAULT_EMA_TREND)
        b1, d1 = _supertrend(bars, 10, 1.0)
        b2, d2 = _supertrend(bars, 11, 2.0)
        b3, d3 = _supertrend(bars, 12, 3.0)

        i = len(bars) - 1
        dirs_now = [d1[i], d2[i], d3[i]]
        dirs_prev = [d1[i - 1], d2[i - 1], d3[i - 1]]
        bands_now = [b1[i], b2[i], b3[i]]
        if any(v is None for v in dirs_now + dirs_prev + bands_now) or ema_trend[i] is None:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": self.TIMEFRAME, "pair": symbol,
                "reason": "Индикаторы Triple SuperTrend (4h) ещё не прогрелись.",
            }

        metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
        price = float(metric.mark_price) if metric and metric.mark_price else closes[i]
        funding = Decimal(str(metric.funding_rate if metric else 0))
        oi_usd = float(metric.open_interest_usd or 0) if metric else 0.0
        close = closes[i]

        bull_now = sum(1 for d in dirs_now if d == 1)
        bull_prev = sum(1 for d in dirs_prev if d == 1)
        bear_now = sum(1 for d in dirs_now if d == -1)
        bear_prev = sum(1 for d in dirs_prev if d == -1)

        metrics_payload = {
            "funding_rate_pct": float(funding * 100),
            "oi_usd": oi_usd,
            "bull_supertrends": bull_now,
            "bear_supertrends": bear_now,
            "ema200": round(ema_trend[i], 4),
            "bar_ts": bars[i].ts.isoformat(),
            "step_r": self.step_r,
        }

        if bull_now >= self.min_confirm and bull_prev < self.min_confirm:
            if (not self.trend_filter or close > ema_trend[i]) and funding <= self.DEFAULT_MAX_FUNDING_LONG:
                support_bands = [b for b, d in zip(bands_now, dirs_now) if d == 1 and b < price]
                if support_bands:
                    stop_pct = min(0.08, max(0.008, (price - min(support_bands)) / price))
                    stop_loss = price * (1.0 - stop_pct)
                    take_profit = price * (1.0 + min(0.40, stop_pct * 10.0))
                    ladder = build_trailing_ladder('LONG', price, stop_loss, step_r=self.step_r)
                    return {
                        "pair": symbol,
                        "strategy": "triple_supertrend",
                        "timeframe": self.TIMEFRAME,
                        "action": "LONG",
                        "confidence": 0.75,
                        "entry_price": price,
                        "stop_loss": stop_loss,
                        "take_profit": take_profit,
                        "stop_pct": round(stop_pct * 100.0, 2),
                        "step_r": self.step_r,
                        "trailing_ladder": ladder,
                        "reason": (
                            f"Triple SuperTrend 4h LONG: {bull_now}/3 линий вверх (было {bull_prev}/3), "
                            f"цена > EMA200 ({ema_trend[i]:.2f}), funding={funding*100:.4f}%. "
                            f"Начальный стоп {stop_pct*100:.2f}%, ступенчатый трейлинг {self.step_r:g}R."
                        ),
                        "metrics": metrics_payload,
                    }

        if bear_now >= self.min_confirm and bear_prev < self.min_confirm:
            if (not self.trend_filter or close < ema_trend[i]) and funding >= self.DEFAULT_MIN_FUNDING_SHORT:
                resist_bands = [b for b, d in zip(bands_now, dirs_now) if d == -1 and b > price]
                if resist_bands:
                    stop_pct = min(0.08, max(0.008, (max(resist_bands) - price) / price))
                    stop_loss = price * (1.0 + stop_pct)
                    take_profit = price * (1.0 - min(0.40, stop_pct * 10.0))
                    ladder = build_trailing_ladder('SHORT', price, stop_loss, step_r=self.step_r)
                    return {
                        "pair": symbol,
                        "strategy": "triple_supertrend",
                        "timeframe": self.TIMEFRAME,
                        "action": "SHORT",
                        "confidence": 0.75,
                        "entry_price": price,
                        "stop_loss": stop_loss,
                        "take_profit": take_profit,
                        "stop_pct": round(stop_pct * 100.0, 2),
                        "step_r": self.step_r,
                        "trailing_ladder": ladder,
                        "reason": (
                            f"Triple SuperTrend 4h SHORT: {bear_now}/3 линий вниз (было {bear_prev}/3), "
                            f"цена < EMA200 ({ema_trend[i]:.2f}), funding={funding*100:.4f}%. "
                            f"Начальный стоп {stop_pct*100:.2f}%, ступенчатый трейлинг {self.step_r:g}R."
                        ),
                        "metrics": metrics_payload,
                    }

        trend_txt = "выше EMA200" if close > ema_trend[i] else "ниже EMA200"
        return {
            "action": "HOLD",
            "strategy": "triple_supertrend",
            "timeframe": self.TIMEFRAME,
            "pair": symbol,
            "reason": (
                f"Ожидание свежего разворота 4h: SuperTrend {bull_now}↑/{bear_now}↓ "
                f"(пред. {bull_prev}↑/{bear_prev}↓), цена {trend_txt} ({ema_trend[i]:.2f})."
            ),
            "metrics": metrics_payload,
        }

