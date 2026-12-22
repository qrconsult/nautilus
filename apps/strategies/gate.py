from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.strategies.dsr import TRIALS_MULTIPLICITY, effective_dsr, quantize_dsr
from apps.strategies.models import BacktestResult, SignalValidation


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str
    result: BacktestResult | SignalValidation | None = None


class ResearchGate:
    """
    Единая точка допуска к реальным деньгам.

    LIVE разрешён только если для пары есть свежий walk-forward результат,
    у которого:
    - статус PASSED и положительный OOS net return;
    - достаточно OOS-сделок;
    - OOS-просадка не выше лимита;
    - deflated Sharpe не ниже порога;
    - данные не старше research_max_age_days;
    - версия движка совпадает с текущей.
    """
    ENGINE_VERSION = 'wf-v1'

    # Все стратегии режима ALL: LIVE разрешён, только если каждая из них
    # прошла свежий walk-forward. Набор соответствует шести стратегиям
    # из resolver._builtin_strategies('ALL').
    ALL_STRATEGIES = (
        'trend_breakout',
        'volatility_squeeze',
        'mean_reversion',
        'triple_supertrend',
        'moderate_trend',
        'funding_squeeze',
    )

    STRATEGY_BY_MODE = {
        'ALL': 'all',
        'AUTO': 'trend_breakout',
        'TREND_BREAKOUT': 'trend_breakout',
        'VOLATILITY_SQUEEZE': 'volatility_squeeze',
        'MEAN_REVERSION': 'mean_reversion',
        'TRIPLE_SUPERTREND': 'triple_supertrend',
        'MODERATE_TREND': 'moderate_trend',
        'FUNDING_SQUEEZE': 'funding_squeeze',
        'STUDIO_ACTIVE': 'studio_rules',
        'WATCHLIST': 'trend_breakout',
        'CARRY_ONLY': 'funding_squeeze',
    }

    @classmethod
    def strategy_for_mode(cls, mode: str | None) -> str:
        return cls.STRATEGY_BY_MODE.get(mode or '', 'moderate_trend')

    @classmethod
    def evaluate(cls, pair, settings: SystemGlobalSettings | None = None,
                 now=None, strategy: str = 'funding_squeeze',
                 timeframe: str | None = None) -> GateDecision:
        settings = settings or SystemGlobalSettings.get_settings()
        if not settings.require_research_approval:
            return GateDecision(True, "Research gate отключён администратором.")

        if strategy == 'all':
            return cls._evaluate_all(pair, settings=settings, now=now)

        result = cls._latest_result(pair, strategy, timeframe=timeframe)
        if result is None:
            if strategy == 'studio_rules':
                return GateDecision(
                    False,
                    "Нет ни одного бэктеста Strategy Studio (studio_rules) для этой пары.",
                )
            return GateDecision(False, "Нет ни одного бэктеста для этой пары.")

        return cls.evaluate_result(result, settings=settings, now=now)

    @classmethod
    def _latest_result(cls, pair, strategy: str, timeframe: str | None = None):
        qs = BacktestResult.objects.filter(pair=pair, strategy=strategy)
        if timeframe:
            # Связка рабочего набора живёт на своём таймфрейме: результат
            # другого ТФ не должен ни одобрять её, ни блокировать.
            qs = qs.filter(timeframe=timeframe)
        return qs.order_by('-created_at').first()

    @classmethod
    def _evaluate_all(cls, pair, settings: SystemGlobalSettings, now=None) -> GateDecision:
        """ALL fail-closed: каждая из шести стратегий должна пройти гейт отдельно."""
        failed = []
        for strategy in cls.ALL_STRATEGIES:
            result = cls._latest_result(pair, strategy)
            if result is None:
                failed.append(f"{strategy}: нет бэктеста для этой пары")
                continue
            decision = cls.evaluate_result(result, settings=settings, now=now)
            if not decision.allowed:
                failed.append(f"{strategy}: {decision.reason}")

        if failed:
            return GateDecision(
                False,
                "Режим ALL: LIVE заблокирован, не прошли гейт: " + "; ".join(failed) + ".",
            )
        return GateDecision(
            True,
            "Режим ALL: все стратегии прошли свежий walk-forward с положительным OOS.",
        )

    @classmethod
    def evaluate_result(cls, result: BacktestResult,
                        settings: SystemGlobalSettings | None = None,
                        now=None) -> GateDecision:
        settings = settings or SystemGlobalSettings.get_settings()
        if not settings.require_research_approval:
            return GateDecision(True, "Research gate отключён администратором.", result)

        return cls.evaluate_evidence(result, settings, now)

    @classmethod
    def evaluate_evidence(cls, result: BacktestResult | SignalValidation, settings: SystemGlobalSettings,
                          now=None, *, active_studio=None) -> GateDecision:
        """Проверка статистики независимо от административного разрешения LIVE."""
        if result.engine_version != cls.ENGINE_VERSION:
            return GateDecision(
                False,
                f"Бэктест сделан устаревшим движком {result.engine_version}; нужен {cls.ENGINE_VERSION}.",
                result,
            )
        if result.strategy == 'studio_rules':
            # Рецепт мог измениться после бэктеста: LIVE разрешён только для
            # того же самого набора правил, который проходил walk-forward.
            from apps.strategies.studio import StrategyStudioService

            active = active_studio if active_studio is not None else StrategyStudioService.get_active_strategy()
            active_hash = str((active or {}).get('config_hash') or '')
            result_hash = str((result.params or {}).get('config_hash') or '')
            if not active_hash or not result_hash or active_hash != result_hash:
                return GateDecision(
                    False,
                    "Strategy Studio: конфигурация изменена после бэктеста "
                    "(хэш активной конфигурации не совпадает с хэшом результата). "
                    "Запустите walk-forward заново.",
                    result,
                )
        if result.status != 'PASSED' or not result.is_oos_positive:
            return GateDecision(False, f"Последний бэктест не прошёл OOS (статус {result.status}).", result)
        if result.oos_trades < settings.min_oos_trades:
            return GateDecision(
                False,
                f"Мало OOS-сделок: {result.oos_trades} < {settings.min_oos_trades}.",
                result,
            )
        if result.oos_max_drawdown_pct > settings.max_oos_drawdown_pct:
            return GateDecision(
                False,
                f"OOS-просадка {result.oos_max_drawdown_pct}% > {settings.max_oos_drawdown_pct}%.",
                result,
            )
        dsr = effective_dsr(result)
        if dsr is None:
            return GateDecision(
                False,
                f"DSR с поправкой на множественность (N={TRIALS_MULTIPLICITY}) "
                f"не посчитан: требуется пересчёт бэктеста.",
                result,
            )
        min_dsr = quantize_dsr(settings.min_deflated_sharpe)
        if min_dsr is not None and dsr < min_dsr:
            return GateDecision(
                False,
                f"Deflated Sharpe {dsr:.4f} < {min_dsr:.4f} (N={TRIALS_MULTIPLICITY}).",
                result,
            )
        if result.data_end is None:
            return GateDecision(False, "В бэктесте не зафиксирована дата окончания данных.", result)

        now = now or timezone.now()
        max_age = timedelta(days=int(settings.research_max_age_days))
        if result.data_end < now - max_age:
            return GateDecision(
                False,
                f"Данные бэктеста устарели: {result.data_end.date()} (лимит {settings.research_max_age_days} дней).",
                result,
            )
        if result.oos_net_return_pct <= 0:
            return GateDecision(False, "OOS net return не положительный.", result)

        return GateDecision(True, "Research gate пройден: положительный свежий OOS.", result)

    @classmethod
    def status_for_pair(cls, pair, strategy: str = 'funding_squeeze') -> dict:
        decision = cls.evaluate(pair, strategy=strategy)
        result = decision.result
        settings = SystemGlobalSettings.get_settings()
        dsr = effective_dsr(result)
        min_dsr = quantize_dsr(settings.min_deflated_sharpe)
        blocked = None
        if not decision.allowed:
            blocked = decision.reason
            if result and dsr is not None and min_dsr is not None and dsr < min_dsr:
                blocked = (
                    f"DSR {dsr:.4f} < {min_dsr:.4f}: {decision.reason}"
                )
        return {
            "allowed": decision.allowed,
            "reason": decision.reason,
            "created_at": result.created_at.isoformat() if result else None,
            "oos_net_return_pct": float(result.oos_net_return_pct) if result else None,
            "oos_max_drawdown_pct": float(result.oos_max_drawdown_pct) if result else None,
            "oos_trades": result.oos_trades if result else None,
            "deflated_sharpe": float(dsr) if dsr is not None else None,
            "live_blocked_reason": blocked,
        }
