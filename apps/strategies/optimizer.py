import bisect
from datetime import timezone as dt_timezone
import logging

import optuna
from django.utils import timezone as django_timezone

from apps.market_data.funding_admission import load_admitted_funding
from apps.market_data.quality import load_admitted_candles
from apps.exchanges.models import TradingPair
from apps.strategies.models import StrategyParams

logger = logging.getLogger(__name__)
optuna.logging.set_verbosity(optuna.logging.WARNING)


class StrategyOptimizer:
    """
    Калибратор параметров стратегии «Funding Squeeze» на исторических данных.

    В отличие от прежней «витринной» версии:
    - симуляция использует реальные funding-снимки, привязанные к свечам;
    - оптимизируются оба порога фандинга, стоп и тейк;
    - результат сохраняется в StrategyParams и ДЕЙСТВИТЕЛЬНО применяется
      (FundingOISqueezeStrategy.from_db читает активные параметры).

    Ограничение: качество бэктеста зависит от накопленной истории сканирования.
    """

    MAX_HOLD_CANDLES = 24       # максимум удержания: 24 часа на 1h
    MIN_CANDLES = 50
    MIN_METRICS = 10
    TAKER_FEE = 0.0005          # 0.05% на сторону

    @classmethod
    def _resolve_pair(cls, symbol: str, account=None) -> TradingPair | None:
        qs = TradingPair.objects.filter(symbol=symbol)
        if account is not None:
            return qs.filter(exchange=account).first()
        return qs.filter(exchange__isnull=False).order_by('id').first() or qs.first()

    @classmethod
    def optimize_thresholds(cls, symbol: str = "BTC/USDT:USDT", n_trials: int = 20, account=None) -> dict:
        pair = cls._resolve_pair(symbol, account)
        if not pair:
            return {"error": f"Пара {symbol} не найдена."}

        now_utc = django_timezone.now().astimezone(dt_timezone.utc)
        c_res = load_admitted_candles(
            pair, timeframe='1h', lookback=500, evaluation_time=now_utc,
        )
        if not c_res.trusted or len(c_res.bars) < cls.MIN_CANDLES:
            return {
                "error": (
                    f"Недостаточно доверенных свечей для оптимизации: "
                    f"{len(c_res.bars)} (нужно минимум {cls.MIN_CANDLES}, "
                    f"state={c_res.derived_state or 'UNTRUSTED'})."
                )
            }
        f_res = load_admitted_funding(
            pair, lookback=500, evaluation_time=now_utc, max_age_hours=24.0 * 30.0,
        )
        if not f_res.trusted or len(f_res.points) < cls.MIN_METRICS:
            return {
                "error": (
                    f"Недостаточно доверенной истории Funding: "
                    f"{len(f_res.points)} замеров (нужно минимум {cls.MIN_METRICS}, "
                    f"state={f_res.derived_state})."
                )
            }

        # Снимки фандинга, привязанные к таймстемпам свечей (последний известный до свечи)
        metric_ts = [pt.event_timestamp for pt in f_res.points]
        metrics_funding = [float(pt.rate) for pt in f_res.points]
        candle_ts = [bar[0] for bar in c_res.bars]

        def funding_at(candle_index: int):
            pos = bisect.bisect_right(metric_ts, candle_ts[candle_index]) - 1
            return metrics_funding[pos] if pos >= 0 else None

        funding_by_candle = [funding_at(i) for i in range(len(c_res.bars))]
        closes = [float(bar[4]) for bar in c_res.bars]
        highs = [float(bar[2]) for bar in c_res.bars]
        lows = [float(bar[3]) for bar in c_res.bars]

        def simulate(high_threshold: float, low_threshold: float, sl_pct: float, tp_pct: float) -> tuple[float, int]:
            equity = 0.0
            trades = 0
            i = 1
            while i < len(c_res.bars):
                fr = funding_by_candle[i]
                if fr is None:
                    i += 1
                    continue
                if fr >= high_threshold:
                    side = -1  # SHORT
                elif fr <= low_threshold:
                    side = 1   # LONG
                else:
                    i += 1
                    continue

                entry = closes[i]
                if entry <= 0:
                    i += 1
                    continue
                stop = entry * (1 - sl_pct) if side == 1 else entry * (1 + sl_pct)
                take = entry * (1 + tp_pct) if side == 1 else entry * (1 - tp_pct)

                exit_pnl = None
                j = i + 1
                last = min(i + cls.MAX_HOLD_CANDLES, len(candles) - 1)
                while j <= last:
                    if side == 1:
                        if lows[j] <= stop:
                            exit_pnl = -sl_pct
                            break
                        if highs[j] >= take:
                            exit_pnl = tp_pct
                            break
                    else:
                        if highs[j] >= stop:
                            exit_pnl = -sl_pct
                            break
                        if lows[j] <= take:
                            exit_pnl = tp_pct
                            break
                    j += 1
                if exit_pnl is None:
                    if j >= len(candles):
                        break
                    exit_pnl = (closes[j] - entry) / entry * side

                equity += exit_pnl - 2 * cls.TAKER_FEE
                trades += 1
                i = j + 1
            return equity, trades

        def objective(trial):
            high_threshold = trial.suggest_float("high_funding_threshold", 0.0001, 0.0006)
            low_threshold = trial.suggest_float("low_funding_threshold", -0.0008, -0.00005)
            sl_pct = trial.suggest_float("stop_loss_pct", 0.008, 0.03)
            tp_pct = trial.suggest_float("take_profit_pct", 0.01, 0.06)

            equity, trades = simulate(high_threshold, low_threshold, sl_pct, tp_pct)
            if trades < 3:
                return -10.0
            return equity

        study = optuna.create_study(direction="maximize")
        study.optimize(objective, n_trials=max(1, min(200, int(n_trials))))

        best = study.best_params
        best_score = study.best_value
        best_trades = simulate(
            best['high_funding_threshold'], best['low_funding_threshold'],
            best['stop_loss_pct'], best['take_profit_pct'],
        )[1]

        # Сохраняем и применяем: старые активные параметры пары деактивируются
        StrategyParams.objects.filter(pair=pair, is_active=True).update(is_active=False)
        StrategyParams.objects.create(
            pair=pair,
            high_funding_threshold=best['high_funding_threshold'],
            low_funding_threshold=best['low_funding_threshold'],
            stop_loss_pct=best['stop_loss_pct'],
            take_profit_pct=best['take_profit_pct'],
            score=best_score,
            trials=n_trials,
            is_active=True,
        )

        logger.info(
            f"Оптимизация завершена для {symbol}: параметры сохранены и активны "
            f"(score={best_score:.4f}, сделок в симуляции={best_trades})."
        )
        return {
            "symbol": symbol,
            "best_params": best,
            "best_score": round(best_score, 4),
            "simulated_trades": best_trades,
            "trials_run": n_trials,
            "applied": True,
        }
