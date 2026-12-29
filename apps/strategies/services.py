import logging
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone

from apps.market_data.derivatives_admission import load_admitted_derivatives
from apps.market_data.oi_admission import load_admitted_oi
from apps.market_data.quality import DataQualityChecker, load_admitted_candles
from apps.exchanges.models import TradingPair

logger = logging.getLogger(__name__)


class FundingOISqueezeStrategy:
    """
    Стратегия «Funding + OI Squeeze» (сжатие перегретого фандинга с фильтром Open Interest).

    Логика:
    1. Funding <= low_funding_threshold  → LONG (перегрев шортистов, short squeeze).
    2. Funding >= high_funding_threshold → SHORT (перегрев лонгистов, long liquidation cascade).
    3. Если min_oi_change_24h_pct > 0, вход подтверждается ростом Open Interest за 24ч >= порога.

    Пороги и проценты стопа/тейка берутся из активных StrategyParams (если есть),
    иначе — значения по умолчанию.
    """

    DEFAULT_HIGH_FUNDING = Decimal('0.0003')    # 0.03%
    DEFAULT_LOW_FUNDING = Decimal('-0.0002')    # -0.02%
    DEFAULT_MIN_OI_CHANGE_24H_PCT = Decimal('0.0')
    DEFAULT_STOP_LOSS_PCT = Decimal('0.015')
    DEFAULT_TAKE_PROFIT_PCT = Decimal('0.045')

    def __init__(
        self,
        high_funding_threshold=DEFAULT_HIGH_FUNDING,
        low_funding_threshold=DEFAULT_LOW_FUNDING,
        stop_loss_pct=DEFAULT_STOP_LOSS_PCT,
        take_profit_pct=DEFAULT_TAKE_PROFIT_PCT,
        min_oi_change_24h_pct=DEFAULT_MIN_OI_CHANGE_24H_PCT,
    ):
        self.high_funding = Decimal(str(high_funding_threshold))
        self.low_funding = Decimal(str(low_funding_threshold))
        self.stop_loss_pct = Decimal(str(stop_loss_pct))
        self.take_profit_pct = Decimal(str(take_profit_pct))
        self.min_oi_change_24h_pct = Decimal(str(min_oi_change_24h_pct))

    timeframe = '1h'
    STRATEGY_KEY = 'funding_squeeze'

    @property
    def params(self):
        return {
            'high_threshold': float(self.high_funding), 'low_threshold': float(self.low_funding),
            'sl_pct': float(self.stop_loss_pct), 'tp_pct': float(self.take_profit_pct),
            'min_oi_change_24h_pct': float(self.min_oi_change_24h_pct),
        }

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
            strategy.min_oi_change_24h_pct = getattr(params, 'min_oi_change_24h_pct', Decimal('0.0')) or Decimal('0.0')
            logger.debug(f"Загружены StrategyParams для {pair.symbol}: {params}")
        return strategy

    @staticmethod
    def _compute_oi_change_24h_pct(pair: TradingPair, current_ts, current_oi_usd: Decimal) -> float | None:
        """Вычисляет изменение Open Interest (%) за последние ~24 часа через admitted OI API."""
        if not current_oi_usd or current_oi_usd <= 0 or current_ts is None:
            return None
        ref_utc = (
            current_ts.astimezone(dt_timezone.utc)
            if getattr(current_ts, 'tzinfo', None) is not None
            else current_ts.replace(tzinfo=dt_timezone.utc)
        )
        target_ts = ref_utc - timedelta(hours=24)
        window_start = ref_utc - timedelta(hours=30)
        window_end = ref_utc - timedelta(hours=18)

        try:
            o_res = load_admitted_oi(
                pair,
                evaluation_time=ref_utc,
                lookback=200,
                max_age_hours=36.0,
            )
        except Exception:
            return None
        if not o_res.trusted or not o_res.points:
            return None

        hist_candidates = [
            pt for pt in o_res.points
            if window_start <= pt.event_timestamp <= window_end
            and (pt.open_interest_usd or pt.open_interest)
        ]
        if not hist_candidates:
            return None
        best = min(hist_candidates, key=lambda r: abs((r.event_timestamp - target_ts).total_seconds()))
        prev_oi = best.open_interest_usd or best.open_interest
        if not prev_oi or prev_oi <= 0:
            return None
        return float((Decimal(str(current_oi_usd)) - Decimal(str(prev_oi))) / Decimal(str(prev_oi)) * Decimal('100'))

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

        now_utc = timezone.now().astimezone(dt_timezone.utc)
        try:
            d_res = load_admitted_derivatives(pair, evaluation_time=now_utc, lookback=5)
        except Exception:
            d_res = None
        if not (
            d_res is not None
            and d_res.trusted
            and d_res.latest_point is not None
            and d_res.latest_point.funding_trusted
            and d_res.latest_point.funding_rate is not None
        ):
            return {"action": "HOLD", "reason": "Нет доверенных данных Funding/OI"}
        metric = d_res.latest_point

        c_res = load_admitted_candles(pair, '1h', lookback=1, evaluation_time=now_utc)
        closed_1h = c_res.bars if c_res.trusted else ()
        last_close = Decimal(str(closed_1h[-1][4])) if closed_1h else Decimal('0.0')
        current_price = metric.mark_price or last_close

        funding = metric.funding_rate
        oi_usd = metric.open_interest_usd or Decimal('0.0')
        oi_change_24h_pct = self._compute_oi_change_24h_pct(pair, metric.event_timestamp, oi_usd)

        base_metrics = {
            "funding_rate_pct": float(funding * 100),
            "oi_usd": float(oi_usd),
            "oi_change_24h_pct": round(oi_change_24h_pct, 2) if oi_change_24h_pct is not None else None,
        }

        def _passes_oi_filter() -> tuple[bool, str]:
            if self.min_oi_change_24h_pct <= 0:
                return True, ""
            if oi_change_24h_pct is None:
                return False, (
                    f"Фильтр OI включён (>={self.min_oi_change_24h_pct}% за 24ч), "
                    f"но истории OI за 24ч недостаточно."
                )
            if Decimal(str(oi_change_24h_pct)) < self.min_oi_change_24h_pct:
                return False, (
                    f"Фандинг перегрет ({funding*100:.4f}%), но OI за 24ч ({oi_change_24h_pct:+.2f}%) "
                    f"ниже порога {self.min_oi_change_24h_pct}% — недостаточно топлива для сквиза."
                )
            return True, ""

        # 1. Сетап на Short Squeeze (перегрев шортистов)
        if funding <= self.low_funding:
            ok_oi, oi_reason = _passes_oi_filter()
            if not ok_oi:
                return {
                    "pair": symbol,
                    "action": "HOLD",
                    "confidence": 0.0,
                    "reason": oi_reason,
                    "metrics": base_metrics,
                }
            stop_loss = current_price * (Decimal('1.0') - self.stop_loss_pct)
            take_profit = current_price * (Decimal('1.0') + self.take_profit_pct)
            oi_note = f" OI 24ч: {oi_change_24h_pct:+.2f}%." if oi_change_24h_pct is not None else ""
            return {
                "pair": symbol,
                "action": "LONG",
                "confidence": 0.82,
                "entry_price": current_price,
                "entry_type": "MARKET",
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "reason": (
                    f"Отрицательный фандинг ({funding*100:.4f}%). "
                    f"Ритейл агрессивно шортит дно. Риск выноса шортов вверх.{oi_note}"
                ),
                "metrics": base_metrics,
            }

        # 2. Сетап на Long Liquidation Cascade (перегрев лонгистов)
        elif funding >= self.high_funding:
            ok_oi, oi_reason = _passes_oi_filter()
            if not ok_oi:
                return {
                    "pair": symbol,
                    "action": "HOLD",
                    "confidence": 0.0,
                    "reason": oi_reason,
                    "metrics": base_metrics,
                }
            stop_loss = current_price * (Decimal('1.0') + self.stop_loss_pct)
            take_profit = current_price * (Decimal('1.0') - self.take_profit_pct)
            oi_note = f" OI 24ч: {oi_change_24h_pct:+.2f}%." if oi_change_24h_pct is not None else ""
            return {
                "pair": symbol,
                "action": "SHORT",
                "confidence": 0.85,
                "entry_price": current_price,
                "entry_type": "MARKET",
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "reason": (
                    f"Экстремально высокий фандинг ({funding*100:.4f}%). "
                    f"Лонги платят огромную премию, открытый интерес перегружен. "
                    f"Высокая вероятность каскада ликвидаций вниз.{oi_note}"
                ),
                "metrics": base_metrics,
            }

        return {
            "pair": symbol,
            "action": "HOLD",
            "confidence": 0.0,
            "reason": f"Фандинг в нейтральной зоне ({funding*100:.4f}%). Явного перекоса ликвидности нет.",
            "metrics": base_metrics,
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
    timeframe = '1h'
    STRATEGY_KEY = 'moderate_trend'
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

    @property
    def params(self):
        return {
            'ema_fast': self.DEFAULT_EMA_FAST, 'ema_slow': self.DEFAULT_EMA_SLOW,
            'ema_trend': self.DEFAULT_EMA_TREND, 'rsi_buy_max': self.DEFAULT_RSI_BUY_MAX,
            'rsi_sell_min': self.DEFAULT_RSI_SELL_MIN, 'atr_stop_mult': self.DEFAULT_ATR_STOP_MULT,
            'atr_tp_mult': self.DEFAULT_ATR_TP_MULT, 'min_atr_pct': self.DEFAULT_MIN_ATR_PCT,
            'max_atr_pct': self.DEFAULT_MAX_ATR_PCT, 'max_funding_long': float(self.DEFAULT_MAX_FUNDING_LONG),
            'min_funding_short': float(self.DEFAULT_MIN_FUNDING_SHORT),
        }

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

        now_utc = timezone.now().astimezone(dt_timezone.utc)
        c_res = load_admitted_candles(pair, '1h', lookback=260, evaluation_time=now_utc)
        candles = c_res.bars if c_res.trusted else ()
        if len(candles) < 220:
            return {
                "action": "HOLD", "strategy": "moderate_trend", "pair": symbol,
                "reason": f"Недостаточно доверенных свечей для тренда: {len(candles)} < 220.",
            }

        bars = [Bar(ts, o, h, l, c, v) for ts, o, h, l, c, v in candles]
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

        try:
            d_res = load_admitted_derivatives(pair, evaluation_time=now_utc, lookback=5)
        except Exception:
            d_res = None
        metric = d_res.latest_point if (d_res is not None and d_res.trusted) else None
        price = float(metric.mark_price) if (metric and metric.mark_trusted and metric.mark_price) else closes[i]
        funding = Decimal(str(metric.funding_rate if (metric and metric.funding_trusted and metric.funding_rate is not None) else 0))
        oi_usd = float(metric.open_interest_usd or 0) if (metric and metric.oi_trusted) else 0.0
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
                "entry_type": "MARKET",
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
                "entry_type": "MARKET",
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
        timeframe: str = TIMEFRAME,
    ):
        self.min_confirm = min_confirm
        self.trend_filter = trend_filter
        self.step_r = step_r
        self.timeframe = timeframe or self.TIMEFRAME

    @property
    def params(self):
        return {
            'ema_trend': self.DEFAULT_EMA_TREND, 'min_confirm': self.min_confirm,
            'trend_filter': self.trend_filter, 'step_r': self.step_r,
            'max_funding_long': float(self.DEFAULT_MAX_FUNDING_LONG),
            'min_funding_short': float(self.DEFAULT_MIN_FUNDING_SHORT),
        }

    @classmethod
    def from_db(cls, symbol: str, account=None):
        return cls()

    def _resolve_pair(self, symbol: str, account=None) -> TradingPair | None:
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return pair_qs.filter(exchange=account).first()
        return pair_qs.filter(exchange__isnull=False).order_by('id').first() or pair_qs.first()

    def analyze(self, symbol="BTC/USDT:USDT", account=None, *, manual=False) -> dict:
        from apps.strategies.backtest import Bar, _ema, _supertrend

        tf = self.timeframe
        # WATCHLIST execution historically selects evidence using TIMEFRAME.
        # Only the manual desk identifies actionable signals by the input bars.
        signal_tf = tf if manual else self.TIMEFRAME
        pair = self._resolve_pair(symbol, account)
        if not pair:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": tf, "reason": "Пара не найдена",
            }

        quality = DataQualityChecker.check_pair(pair, tf, lookback=260)
        if not quality['ok']:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": tf, "pair": symbol,
                "reason": f"Данные {tf} не прошли проверку качества: " + "; ".join(
                    i['message'] for i in quality['issues'] if i['severity'] == 'ERROR'
                ),
                "quality": quality,
            }

        now_utc = timezone.now().astimezone(dt_timezone.utc)
        c_res = load_admitted_candles(pair, tf, lookback=260, evaluation_time=now_utc)
        candles = c_res.bars if c_res.trusted else ()
        if len(candles) < 220:
            return {
                "action": "HOLD", "strategy": "triple_supertrend",
                "timeframe": tf, "pair": symbol,
                "reason": f"Недостаточно доверенных {tf} свечей: {len(candles)} < 220.",
            }

        bars = [Bar(ts, o, h, l, c, v) for ts, o, h, l, c, v in candles]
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
                "timeframe": tf, "pair": symbol,
                "reason": f"Индикаторы Triple SuperTrend ({tf}) ещё не прогрелись.",
            }

        try:
            d_res = load_admitted_derivatives(pair, evaluation_time=now_utc, lookback=5)
        except Exception:
            d_res = None
        metric = d_res.latest_point if (d_res is not None and d_res.trusted) else None
        price = float(metric.mark_price) if (metric and metric.mark_trusted and metric.mark_price) else closes[i]
        funding = Decimal(str(metric.funding_rate if (metric and metric.funding_trusted and metric.funding_rate is not None) else 0))
        oi_usd = float(metric.open_interest_usd or 0) if (metric and metric.oi_trusted) else 0.0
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
                        "timeframe": signal_tf,
                        "action": "LONG",
                        "confidence": 0.75,
                        "entry_price": price,
                        "entry_type": "MARKET",
                        "stop_loss": stop_loss,
                        "take_profit": take_profit,
                        "stop_pct": round(stop_pct * 100.0, 2),
                        "step_r": self.step_r,
                        "trailing_ladder": ladder,
                        "reason": (
                            f"Triple SuperTrend {signal_tf} LONG: {bull_now}/3 линий вверх (было {bull_prev}/3), "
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
                        "timeframe": signal_tf,
                        "action": "SHORT",
                        "confidence": 0.75,
                        "entry_price": price,
                        "entry_type": "MARKET",
                        "stop_loss": stop_loss,
                        "take_profit": take_profit,
                        "stop_pct": round(stop_pct * 100.0, 2),
                        "step_r": self.step_r,
                        "trailing_ladder": ladder,
                        "reason": (
                            f"Triple SuperTrend {signal_tf} SHORT: {bear_now}/3 линий вниз (было {bear_prev}/3), "
                            f"цена < EMA200 ({ema_trend[i]:.2f}), funding={funding*100:.4f}%. "
                            f"Начальный стоп {stop_pct*100:.2f}%, ступенчатый трейлинг {self.step_r:g}R."
                        ),
                        "metrics": metrics_payload,
                    }

        trend_txt = "выше EMA200" if close > ema_trend[i] else "ниже EMA200"
        return {
            "action": "HOLD",
            "strategy": "triple_supertrend",
            "timeframe": tf,
            "pair": symbol,
            "reason": (
                f"Ожидание свежего разворота {tf}: SuperTrend {bull_now}↑/{bear_now}↓ "
                f"(пред. {bull_prev}↑/{bear_prev}↓), цена {trend_txt} ({ema_trend[i]:.2f})."
            ),
            "metrics": metrics_payload,
        }


class _BacktestParityLiveStrategy:
    """Обёртка для live-сканера, использующая ровно те же правила, что и BacktestEngine."""

    STRATEGY_KEY = ''
    LABEL = ''
    USE_TRAILING_LADDER = True
    DEFAULT_STEP_R = 1.0
    DEFAULT_PARAMS: dict = {}

    def __init__(self, timeframe: str = '4h', params: dict | None = None):
        self.timeframe = timeframe or '4h'
        self.params = dict(self.DEFAULT_PARAMS)
        if params:
            self.params.update(params)

    def _resolve_pair(self, symbol: str, account=None) -> TradingPair | None:
        pair_qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return pair_qs.filter(exchange=account).first()
        return pair_qs.filter(exchange__isnull=False).order_by('id').first() or pair_qs.first()

    def analyze(self, symbol="BTC/USDT:USDT", account=None) -> dict:
        from apps.strategies.backtest import BacktestEngine, Bar, FundingPoint

        tf = self.timeframe
        pair = self._resolve_pair(symbol, account)
        if not pair:
            return {"action": "HOLD", "strategy": self.STRATEGY_KEY, "timeframe": tf, "reason": "Пара не найдена"}

        quality = DataQualityChecker.check_pair(pair, tf, lookback=260)
        if not quality['ok']:
            return {
                "action": "HOLD", "strategy": self.STRATEGY_KEY, "timeframe": tf, "pair": symbol,
                "reason": f"Данные {tf} не прошли проверку качества: " + "; ".join(
                    i['message'] for i in quality['issues'] if i['severity'] == 'ERROR'
                ),
            }

        now_utc = timezone.now().astimezone(dt_timezone.utc)
        c_res = load_admitted_candles(pair, tf, lookback=260, evaluation_time=now_utc)
        candles = c_res.bars if c_res.trusted else ()
        min_need = 220 if self.STRATEGY_KEY == 'trend_breakout' else 60
        if len(candles) < min_need:
            return {
                "action": "HOLD", "strategy": self.STRATEGY_KEY, "timeframe": tf, "pair": symbol,
                "reason": f"Недостаточно доверенных {tf} свечей ({len(candles)} < {min_need}).",
            }

        bars = [Bar(ts, o, h, l, c, v) for ts, o, h, l, c, v in candles]
        try:
            d_res = load_admitted_derivatives(pair, evaluation_time=now_utc, lookback=5)
        except Exception:
            d_res = None
        metric = d_res.latest_point if (d_res is not None and d_res.trusted) else None
        funding_rate = (
            float(metric.funding_rate)
            if (metric and metric.funding_trusted and metric.funding_rate is not None)
            else 0.0
        )
        oi_usd = float(metric.open_interest_usd or 0) if (metric and metric.oi_trusted) else 0.0
        funding = [FundingPoint(bars[-1].ts, funding_rate, 8)]
        funding_ts = [bars[-1].ts]
        indicators = BacktestEngine._build_indicators(bars, self.STRATEGY_KEY, self.params)
        i = len(bars) - 1

        if self.STRATEGY_KEY == 'trend_breakout':
            sig = BacktestEngine._signal_breakout(bars, funding, i, self.params, indicators, timeframe=tf, funding_ts=funding_ts)
        elif self.STRATEGY_KEY == 'volatility_squeeze':
            sig = BacktestEngine._signal_volatility_squeeze(bars, funding, funding_ts, i, self.params, indicators, timeframe=tf)
        elif self.STRATEGY_KEY == 'mean_reversion':
            sig = BacktestEngine._signal_mean_reversion(bars, funding, funding_ts, i, self.params, indicators, timeframe=tf)
        else:
            sig = None

        metrics_payload = {
            "funding_rate_pct": round(funding_rate * 100.0, 4),
            "oi_usd": oi_usd,
            "timeframe": tf,
        }
        if not sig:
            return {
                "pair": symbol,
                "strategy": self.STRATEGY_KEY,
                "timeframe": tf,
                "action": "HOLD",
                "confidence": 0.0,
                "reason": f"{self.LABEL} ({tf}): условий входа нет.",
                "metrics": metrics_payload,
            }

        price = Decimal(str(metric.mark_price)) if metric and metric.mark_price else Decimal(str(bars[-1].close))
        stop_pct = Decimal(str(sig['stop_pct']))
        tp_pct = Decimal(str(sig['tp_pct']))
        if sig['side'] == 1:
            action = 'LONG'
            stop_loss = price * (Decimal('1.0') - stop_pct)
            take_profit = price * (Decimal('1.0') + tp_pct)
        else:
            action = 'SHORT'
            stop_loss = price * (Decimal('1.0') + stop_pct)
            take_profit = price * (Decimal('1.0') - tp_pct)

        def _fmt_lvl(val: float) -> str:
            if val >= 1000:
                return f"${val:,.2f}"
            if val >= 1:
                return f"${val:.4f}".rstrip('0').rstrip('.')
            return f"${val:.6f}".rstrip('0').rstrip('.')

        if self.STRATEGY_KEY == 'mean_reversion':
            adx_v = indicators['adx'][i]
            z_v = indicators['bb_z'][i]
            rsi_v = indicators['rsi'][i]
            mid_v = indicators['bb_mid'][i]
            state_txt = "перекуплена" if action == 'SHORT' else "перепродана"
            reason_txt = (
                f"Боковик (сила тренда ADX {adx_v:.0f}), цена {state_txt} и отклонилась от средней "
                f"на {z_v:+.1f}σ (RSI {rsi_v:.0f}) — ожидаем возврат к средней (~{_fmt_lvl(mid_v)})."
            )
        elif self.STRATEGY_KEY == 'trend_breakout':
            lb = int(self.params.get('lookback', 20))
            ema_v = indicators['ema_trend'][i]
            dir_txt = "верхнюю границу (вверх)" if action == 'LONG' else "нижнюю границу (вниз)"
            trend_txt = "выше" if action == 'LONG' else "ниже"
            reason_txt = (
                f"Пробой канала за {lb} свечей: закрытие пробило {dir_txt} "
                f"по направлению основного тренда (цена {trend_txt} EMA200 {_fmt_lvl(ema_v)})."
            )
        elif self.STRATEGY_KEY == 'volatility_squeeze':
            vol_sma_v = indicators['vol_sma'][i]
            vol_ratio = (bars[i].volume / vol_sma_v) if vol_sma_v else 1.0
            dir_txt = "верхнюю" if action == 'LONG' else "нижнюю"
            reason_txt = (
                f"Выход из сжатия волатильности (Bollinger внутри Keltner): "
                f"пробой {dir_txt} границы с объёмом {vol_ratio:.1f}× от среднего."
            )
        else:
            reason_txt = f"{self.LABEL} ({tf}): сигнал {action}, стоп {stop_pct*100:.2f}%, тейк {tp_pct*100:.2f}%."

        step_r = float(sig.get('step_r') or self.DEFAULT_STEP_R) if self.USE_TRAILING_LADDER else None
        ladder = (
            build_trailing_ladder(action, float(price), float(stop_loss), step_r=step_r)
            if step_r is not None
            else []
        )
        return {
            "pair": symbol,
            "strategy": self.STRATEGY_KEY,
            "strategy_label": self.LABEL,
            "timeframe": tf,
            "action": action,
            "confidence": 0.78,
            "entry_price": price,
            "entry_type": "MARKET",
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "step_r": step_r,
            "trailing_ladder": ladder,
            "reason": reason_txt,
            "metrics": metrics_payload,
        }


class TrendBreakoutStrategy(_BacktestParityLiveStrategy):
    STRATEGY_KEY = 'trend_breakout'
    LABEL = 'Пробой канала по тренду'
    DEFAULT_PARAMS = {
        'lookback': 20, 'ema_trend': 200,
        'atr_stop_mult': 2.5, 'atr_tp_mult': 5.0,
        'min_atr_pct': 0.004, 'max_atr_pct': 0.08,
        'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
    }


class VolatilitySqueezeStrategy(_BacktestParityLiveStrategy):
    STRATEGY_KEY = 'volatility_squeeze'
    LABEL = 'Пробой сжатия волатильности'
    DEFAULT_PARAMS = {
        'bb_period': 20, 'bb_std': 2.0, 'kc_mult': 1.5,
        'min_squeeze_bars': 3, 'vol_mult': 1.2,
        'atr_stop_mult': 1.8, 'atr_tp_mult': 4.5, 'step_r': 1.0,
        'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
    }


class MeanReversionStrategy(_BacktestParityLiveStrategy):
    STRATEGY_KEY = 'mean_reversion'
    LABEL = 'Возврат к среднему во флэте'
    USE_TRAILING_LADDER = False
    DEFAULT_PARAMS = {
        'bb_period': 20, 'bb_std': 2.0, 'max_adx': 24.0,
        'z_entry': 2.0, 'rsi_low': 35.0, 'rsi_high': 65.0,
        'atr_stop_mult': 1.8, 'atr_tp_mult': 2.0,
        'max_funding_long': 0.0008, 'min_funding_short': -0.0008,
    }

