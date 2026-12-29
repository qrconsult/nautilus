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
    LEGACY_ENGINE_VERSION = 'wf-v1'
    OOS_V2_P2_ENGINE_VERSION = 'wf-oos-v2-p2'
    OOS_ENGINE_VERSION = OOS_V2_P2_ENGINE_VERSION
    OOS_P2_PROTOCOL = 'P2_FROZEN_TRAIN_CONTIGUOUS_V2'
    OOS_EVIDENCE_SCHEMA_VERSION = 'wf-oos-v2-evidence'
    ENGINE_IDENTITY_MAP = {
        (LEGACY_ENGINE_VERSION, '', ''): 'LEGACY_UNSEALED_WF_V1',
        (
            OOS_V2_P2_ENGINE_VERSION,
            OOS_P2_PROTOCOL,
            OOS_EVIDENCE_SCHEMA_VERSION,
        ): 'OOS_V2_P2_CANONICAL',
        (
            LEGACY_ENGINE_VERSION,
            OOS_P2_PROTOCOL,
            OOS_EVIDENCE_SCHEMA_VERSION,
        ): 'OOS_V2_P2_LEGACY_STAMP_COMPAT',
    }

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
    def engine_identity_error(cls, result) -> str | None:
        sealed = getattr(result, "sealed_at", None) is not None
        key = (
            getattr(result, "engine_version", None) or "",
            getattr(result, "protocol_version", None) or "",
            getattr(result, "evidence_schema_version", None) or "",
        )
        label = cls.ENGINE_IDENTITY_MAP.get(key)
        if not sealed:
            if label == 'LEGACY_UNSEALED_WF_V1':
                return None
            if key[0] == cls.OOS_V2_P2_ENGINE_VERSION:
                return (
                    "Engine identity mismatch: canonical OOS engine "
                    f"{cls.OOS_V2_P2_ENGINE_VERSION!r} requires sealed P2 "
                    f"evidence ({cls.OOS_P2_PROTOCOL!r} + "
                    f"{cls.OOS_EVIDENCE_SCHEMA_VERSION!r})."
                )
            return (
                "Engine identity mismatch: unsupported unsealed combination "
                f"engine={key[0]!r}, protocol={key[1]!r}, "
                f"evidence_schema={key[2]!r}."
            )
        if label in (
            'OOS_V2_P2_CANONICAL',
            'OOS_V2_P2_LEGACY_STAMP_COMPAT',
        ):
            return None
        return (
            "Engine identity mismatch: sealed evidence combination is not "
            f"approved engine={key[0]!r}, protocol={key[1]!r}, "
            f"evidence_schema={key[2]!r}."
        )

    @classmethod
    def evaluate(cls, pair, settings: SystemGlobalSettings | None = None,
                 now=None, strategy: str = 'funding_squeeze',
                 timeframe: str | None = None) -> GateDecision:
        settings = settings or SystemGlobalSettings.get_settings()
        if not settings.require_research_approval:
            return GateDecision(
                False,
                "Research gate отключён администратором: fail-closed, "
                "trusted/LIVE approval запрещён.",
            )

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
            return GateDecision(
                False,
                "Research gate отключён администратором: fail-closed, "
                "trusted/LIVE approval запрещён.",
                result,
            )

        return cls.evaluate_evidence(result, settings, now)


    @classmethod
    def evaluate_evidence(cls, result: BacktestResult | SignalValidation, settings: SystemGlobalSettings,
                          now=None, *, active_studio=None) -> GateDecision:
        """Проверка статистики независимо от административного разрешения LIVE."""
        # Sealed canonical evidence (wf-oos-v2): verify provenance/hashes and
        # protocol/numeric approvals before the unchanged statistical checks.
        if (getattr(result, "sealed_at", None) is not None
                or getattr(result, "evidence_schema_version", "")):
            from apps.strategies.oos_provenance import verify_sealed_result
            ok, errors = verify_sealed_result(result)
            if not ok:
                return GateDecision(
                    False,
                    "Sealed evidence invalid: %s." % ", ".join(errors[:5]),
                    result,
                )
            mc = result.multiplicity_contract if isinstance(
                result.multiplicity_contract, dict) else {}
            if result.protocol_version == "P1_ROLLING_ADAPTIVE":
                if mc.get("p1_protocol_approval") not in (
                        "PROTOCOL_APPROVAL_P1", "APPROVED"):
                    return GateDecision(
                        False,
                        "Protocol P1_ROLLING_ADAPTIVE is fail-closed for gate/B2/PAPER "
                        "without explicit protocol approval.",
                        result,
                    )
            if mc.get("protocol_eligibility_status") != "APPROVED_FOR_B2":
                return GateDecision(
                    False,
                    "Protocol eligibility is not APPROVED_FOR_B2 for sealed evidence.",
                    result,
                )
            if mc.get("multiplicity_approval_status") not in (
                    "APPROVED_WITH_776", "APPROVED_NEW_CONTRACT"):
                return GateDecision(
                    False,
                    "Multiplicity approval is missing for sealed evidence.",
                    result,
                )
            if not (
                result.numeric_contract == "decimal_engine_v2"
                or (result.numeric_contract == "float_sim+canonical_decimal_boundary_v2"
                    and mc.get("numeric_contract_approval_status") == "APPROVED")
            ):
                return GateDecision(
                    False,
                    "Numeric contract approval is missing for sealed evidence.",
                    result,
                )
            # Current protected settings must match the sealed snapshot; any
            # threshold/config drift invalidates old evidence (no threshold change).
            from apps.strategies.oos_contract import build_gate_settings_snapshot
            current_snapshot = build_gate_settings_snapshot(settings)
            sealed_snapshot = result.gate_settings_snapshot if isinstance(
                result.gate_settings_snapshot, dict) else {}
            for key in (
                "min_deflated_sharpe", "min_oos_trades",
                "max_oos_drawdown_pct", "research_max_age_days",
                "require_research_approval", "trials_multiplicity",
                "dsr_contract_version", "gate_engine_version",
                "dsr_impl_hash",
            ):
                if sealed_snapshot.get(key) != current_snapshot.get(key):
                    return GateDecision(
                        False,
                        "Protected settings snapshot mismatch: %s." % key,
                        result,
                    )
        identity_error = cls.engine_identity_error(result)
        if identity_error:
            return GateDecision(False, identity_error, result)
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
        if result.data_end > now:
            return GateDecision(
                False,
                "Данные бэктеста находятся в будущем (data_end > now_utc): fail-closed.",
                result,
            )
        is_sealed = (getattr(result, "sealed_at", None) is not None
                     or bool(getattr(result, "evidence_schema_version", "")))
        if is_sealed:
            from apps.strategies.oos_contract import (
                validate_evidence_timestamps_v2, validate_freshness_v2,
            )
            ev_data = result.validation_evidence if isinstance(
                result.validation_evidence, dict) else {}
            ts_ok, ts_code, _detail = validate_evidence_timestamps_v2(
                result.sealed_at, ev_data.get("evaluated_at"), now)
            if not ts_ok:
                return GateDecision(
                    False, "Sealed evidence timestamp invalid: %s." % ts_code, result)
            fresh_ok, fresh_code = validate_freshness_v2(
                result.data_end, now, settings.research_max_age_days)
            if not fresh_ok:
                return GateDecision(
                    False, "Freshness check failed: %s." % fresh_code, result)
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
