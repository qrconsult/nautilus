"""Доменный сервис B1: версионирование стратегий и жизненный цикл.

Принципы:
- единая точка допусков, fail-closed при отсутствии доказательств;
- переиспользование ``effective_dsr()`` и порога ``min_deflated_sharpe`` без
  параллельной реализации математики;
- все переходы атомарны (CAS по состоянию) и порождают запись в append-only журнал;
- сервис не активирует LIVE, не запускает планировщик и не меняет исполнение ордеров.
"""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.strategies.dsr import TRIALS_MULTIPLICITY, effective_dsr, quantize_dsr
from apps.strategies.gate import ResearchGate
from apps.strategies.models import (
    BacktestResult,
    ImmutableVersionError,
    InvalidTransitionError,
    QuantitativeGateError,
    Strategy,
    StrategyLifecycleError,
    StrategyVersion,
    canonical_config_hash,
)


class StrategyLifecycleService:
    """Операции жизненного цикла. Все изменения статуса — только через этот класс."""

    @staticmethod
    def _require_permission(actor: User | None, codename: str) -> None:
        if actor is None or not getattr(actor, 'is_authenticated', False):
            raise PermissionDenied('Требуется аутентифицированный оператор.')
        if not actor.has_perm(f'strategies.{codename}'):
            raise PermissionDenied(f'Недостаточно прав: strategies.{codename}.')

    @staticmethod
    def _min_dsr() -> Decimal:
        min_dsr = quantize_dsr(SystemGlobalSettings.get_settings().min_deflated_sharpe)
        if min_dsr is None:
            raise QuantitativeGateError('Порог min_deflated_sharpe недоступен (fail-closed).')
        return min_dsr

    @classmethod
    def _evaluate_linked_evidence(cls, version: StrategyVersion) -> tuple[Decimal, int]:
        """Проверяет ТОЛЬКО персистентные BacktestResult, связанные с версией.

        Произвольные данные вызывающего кода не принимаются: доказательство
        должно быть реляционно привязано к конкретной StrategyVersion и пройти
        существующий P13-гейт (ResearchGate.evaluate_evidence + effective_dsr).
        """
        min_dsr = cls._min_dsr()
        results = list(version.backtest_results.all())
        if not results:
            raise QuantitativeGateError(
                'Версия не связана ни с одним бэктестом: доказательство отсутствует (fail-closed).'
            )
        settings = SystemGlobalSettings.get_settings()
        dsr: Decimal | None = None
        trials: int | None = None
        for result in results:
            # Полный P13-гейт (OOS, сделки, просадка, свежесть, движок, DSR),
            # независимо от административного флага require_research_approval.
            decision = ResearchGate.evaluate_evidence(result, settings)
            if not decision.allowed:
                raise QuantitativeGateError(
                    f'Бэктест {result.pk} не прошёл ResearchGate: {decision.reason}'
                )
            candidate = effective_dsr(result)
            if candidate is None:
                raise QuantitativeGateError(
                    f'Бэктест {result.pk} не имеет DSR с N={TRIALS_MULTIPLICITY} (fail-closed).'
                )
            if candidate < min_dsr:
                raise QuantitativeGateError(
                    f'Бэктест {result.pk}: DSR {candidate} < {min_dsr}.'
                )
            if trials is not None and result.deflated_sharpe_trials != TRIALS_MULTIPLICITY:
                raise QuantitativeGateError(
                    f'Бэктест {result.pk}: число испытаний != {TRIALS_MULTIPLICITY} (fail-closed).'
                )
            if dsr is None or candidate < dsr:
                dsr = candidate
                trials = result.deflated_sharpe_trials

        if dsr is None or dsr < min_dsr or trials != TRIALS_MULTIPLICITY:
            raise QuantitativeGateError(
                f'Нет допустимого DSR >= {min_dsr} с N={TRIALS_MULTIPLICITY} (fail-closed).'
            )
        return dsr, trials

    @staticmethod
    def _record_audit(*, version: StrategyVersion, action: str, from_status: str,
                      to_status: str, actor: User | None, reason: str = '',
                      evidence: dict | None = None) -> None:
        from apps.strategies.models import StrategyLifecycleEvent

        StrategyLifecycleEvent.objects.create(
            version=version,
            action=action,
            from_status=from_status,
            to_status=to_status,
            actor=actor,
            actor_username=getattr(actor, 'username', '') or '',
            reason=reason or '',
            evidence=evidence or {},
        )

    @staticmethod
    def _atomic_transition(version: StrategyVersion, from_status: str, to_status: str,
                           **fields) -> None:
        """CAS-переход: UPDATE ... WHERE status=from_status; 0 строк = конфликт."""
        updated = (
            StrategyVersion.objects.filter(pk=version.pk, status=from_status)
            ._b1_internal()
            .update(**fields)
        )
        if updated != 1:
            raise InvalidTransitionError(
                f'Конфликт параллельного изменения версии {version.pk}: '
                f'ожидалось состояние {from_status}.'
            )
        version.refresh_from_db()

    @classmethod
    def create_strategy(cls, key: str, actor: User | None, *, name: str = '',
                        description: str = '') -> Strategy:
        cls._require_permission(actor, 'add_strategy')
        key = (key or '').strip()
        if not key:
            raise ValueError('Ключ стратегии не может быть пустым.')
        return Strategy.objects.create(key=key, name=name, description=description)

    @classmethod
    def create_strategy_version(cls, strategy: Strategy, config: dict,
                                actor: User | None, *, description: str = '') -> StrategyVersion:
        cls._require_permission(actor, 'add_strategyversion')
        if not isinstance(config, dict):
            raise ValueError('config_snapshot должен быть словарём.')
        config_hash = canonical_config_hash(config)

        for _attempt in range(3):
            try:
                with transaction.atomic():
                    locked = Strategy.objects.select_for_update().get(pk=strategy.pk)
                    last = locked.versions.order_by('-version_number').first()
                    number = (last.version_number + 1) if last else 1
                    version = StrategyVersion.objects.create(
                        strategy=locked,
                        version_number=number,
                        config_snapshot=config,
                        config_hash=config_hash,
                        description=description,
                        created_by=actor,
                    )
                    cls._record_audit(
                        version=version, action='VERSION_CREATED',
                        from_status='', to_status=StrategyVersion.STATUS_DRAFT,
                        actor=actor, evidence={'config_hash': config_hash},
                    )
                    return version
            except IntegrityError:
                continue
        raise StrategyLifecycleError('Не удалось назначить уникальный номер версии после повторов.')

    @classmethod
    def update_draft_config(cls, version: StrategyVersion, config: dict,
                            actor: User | None, *, description: str | None = None) -> StrategyVersion:
        cls._require_permission(actor, 'edit_draft_strategyversion')
        if not isinstance(config, dict):
            raise ValueError('config_snapshot должен быть словарём.')
        with transaction.atomic():
            locked = StrategyVersion.objects.select_for_update().get(pk=version.pk)
            if locked.status != StrategyVersion.STATUS_DRAFT:
                raise ImmutableVersionError('Изменение конфигурации возможно только для DRAFT.')
            locked.config_snapshot = config
            locked.config_hash = canonical_config_hash(config)
            if description is not None:
                locked.description = description
            locked._b1_draft_edit_allowed = True
            locked.save(update_fields=['config_snapshot', 'config_hash', 'description', 'updated_at'])
            cls._record_audit(
                version=locked, action='DRAFT_CONFIG_UPDATED',
                from_status=StrategyVersion.STATUS_DRAFT,
                to_status=StrategyVersion.STATUS_DRAFT,
                actor=actor, evidence={'config_hash': locked.config_hash},
            )
        return locked

    @classmethod
    def submit_version_for_approval(cls, version: StrategyVersion, actor: User | None,
                                    *, dsr_evidence: dict | None = None,
                                    reason: str = '') -> StrategyVersion:
        cls._require_permission(actor, 'submit_strategyversion')
        if dsr_evidence is not None:
            raise QuantitativeGateError(
                'Произвольные dsr_evidence запрещены: требуется персистентный '
                'BacktestResult, связанный с этой StrategyVersion (fail-closed).'
            )
        with transaction.atomic():
            locked = StrategyVersion.objects.select_for_update().get(pk=version.pk)
            locked.validate_transition(StrategyVersion.STATUS_PASSED)
            dsr, trials = cls._evaluate_linked_evidence(locked)
            cls._atomic_transition(
                locked, StrategyVersion.STATUS_DRAFT, StrategyVersion.STATUS_PASSED,
                status=StrategyVersion.STATUS_PASSED,
                dsr_score=dsr, dsr_trials=trials,
            )
            cls._record_audit(
                version=locked, action='SUBMITTED_FOR_APPROVAL',
                from_status=StrategyVersion.STATUS_DRAFT,
                to_status=StrategyVersion.STATUS_PASSED,
                actor=actor, reason=reason,
                evidence={
                    'dsr': str(dsr), 'trials': trials,
                    'config_hash': locked.config_hash,
                    'min_dsr': str(cls._min_dsr()),
                },
            )
        return locked

    @classmethod
    def activate_version(cls, version: StrategyVersion, actor: User | None,
                         *, reason: str = '') -> StrategyVersion:
        cls._require_permission(actor, 'activate_strategyversion')
        with transaction.atomic():
            locked = StrategyVersion.objects.select_for_update().get(pk=version.pk)
            locked.validate_transition(StrategyVersion.STATUS_ACTIVE)
            # Повторная проверка связанных результатов: сохранённый dsr_score
            # не является самостоятельным доказательством.
            dsr, trials = cls._evaluate_linked_evidence(locked)
            cls._atomic_transition(
                locked, StrategyVersion.STATUS_PASSED, StrategyVersion.STATUS_ACTIVE,
                status=StrategyVersion.STATUS_ACTIVE,
                published_at=timezone.now(), approved_by=actor,
            )
            cls._record_audit(
                version=locked, action='VERSION_ACTIVATED',
                from_status=StrategyVersion.STATUS_PASSED,
                to_status=StrategyVersion.STATUS_ACTIVE,
                actor=actor, reason=reason,
                evidence={'dsr': str(dsr), 'trials': trials},
            )
        return locked

    @classmethod
    def archive_version(cls, version: StrategyVersion, actor: User | None,
                        *, reason: str = '') -> StrategyVersion:
        cls._require_permission(actor, 'archive_strategyversion')
        with transaction.atomic():
            locked = StrategyVersion.objects.select_for_update().get(pk=version.pk)
            from_status = locked.status
            locked.validate_transition(StrategyVersion.STATUS_ARCHIVED)
            cls._atomic_transition(
                locked, from_status, StrategyVersion.STATUS_ARCHIVED,
                status=StrategyVersion.STATUS_ARCHIVED,
                archived_at=timezone.now(),
            )
            cls._record_audit(
                version=locked, action='VERSION_ARCHIVED',
                from_status=from_status,
                to_status=StrategyVersion.STATUS_ARCHIVED,
                actor=actor, reason=reason,
                evidence={'config_hash': locked.config_hash},
            )
        return locked

    @classmethod
    def retrieve_version_history(cls, strategy: Strategy, actor: User | None) -> list[dict]:
        cls._require_permission(actor, 'view_strategyversion')
        from apps.strategies.models import StrategyLifecycleEvent

        history = []
        for version in StrategyVersion.objects.filter(strategy=strategy).prefetch_related('audit_events'):
            history.append({
                'version_id': str(version.pk),
                'version_number': version.version_number,
                'status': version.status,
                'config_snapshot': version.config_snapshot,
                'config_hash': version.config_hash,
                'dsr_score': str(version.dsr_score) if version.dsr_score is not None else None,
                'dsr_trials': version.dsr_trials,
                'created_by_id': version.created_by_id,
                'approved_by_id': version.approved_by_id,
                'published_at': version.published_at,
                'archived_at': version.archived_at,
                'created_at': version.created_at,
                'audit': [
                    {
                        'id': event.id, 'action': event.action,
                        'from_status': event.from_status, 'to_status': event.to_status,
                        'actor_id': event.actor_id, 'actor_username': event.actor_username,
                        'reason': event.reason,
                        'evidence': event.evidence, 'created_at': event.created_at,
                    }
                    for event in version.audit_events.all()
                ],
            })
        return history

    @classmethod
    def link_backtest_to_version(cls, result: BacktestResult, version: StrategyVersion,
                                 actor: User | None) -> BacktestResult:
        """Связывает бэктест с точной версией и фиксирует доказательство.

        Не изменяет ``approved_for_live``, DSR-поля и решения ResearchGate.
        """
        cls._require_permission(actor, 'link_backtest_strategyversion')
        if getattr(result, 'sealed_at', None) is not None:
            raise QuantitativeGateError(
                'BacktestResult already sealed: immutable evidence cannot be relinked.'
            )
        locked_version = StrategyVersion.objects.get(pk=version.pk)
        if result.strategy != locked_version.strategy.key:
            raise QuantitativeGateError(
                f'Бэктест стратегии {result.strategy!r} не соответствует '
                f'версии {locked_version.strategy.key!r}.'
            )
        result_hash = (result.params or {}).get('config_hash')
        if result_hash and result_hash != locked_version.config_hash:
            raise QuantitativeGateError(
                'Хэш конфигурации бэктеста не совпадает с хэшом версии стратегии.'
            )
        min_dsr = cls._min_dsr()
        with transaction.atomic():
            locked = BacktestResult.objects.select_for_update().get(pk=result.pk)
            decision = ResearchGate.evaluate_evidence(locked, SystemGlobalSettings.get_settings())
            dsr = effective_dsr(locked)
            passed = decision.allowed and dsr is not None and dsr >= min_dsr
            locked.version = locked_version
            locked.validation_status = 'PASSED' if passed else 'FAILED'
            locked.validation_evidence = {
                'config_hash': locked_version.config_hash,
                'dsr': str(dsr) if dsr is not None else None,
                'trials': locked.deflated_sharpe_trials,
                'min_dsr': str(min_dsr),
                'gate_passed': passed,
                'gate_reason': decision.reason,
            }
            locked.save(update_fields=['version', 'validation_status', 'validation_evidence'])
            cls._record_audit(
                version=locked_version, action='BACKTEST_LINKED',
                from_status=locked_version.status, to_status=locked_version.status,
                actor=actor,
                evidence={'backtest_id': locked.pk, 'validation_status': locked.validation_status},
            )
        return locked
