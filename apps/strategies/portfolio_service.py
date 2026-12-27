"""B2-6/B2-7 PortfolioService: integration of the accepted methods M1-M5 with
constraint checks, B1 P13 evidence validation, C-10 service-level
uniqueness and controlled DB writes.

M5 maximum diversification is now available (B2-7) via the standalone
M5 implementation; it is called from the service stream without
changing its mathematical specification.

Scope boundaries: writes happen only on the test database inside a single
transaction.atomic() (recompute weights -> check all constraints -> write
memberships -> append-only PortfolioEvent; any error rolls back everything).
No production DB operations, no scheduler, no orders, no LIVE, no Git.
"""

from decimal import Decimal

from django.db import transaction

from apps.strategies.lifecycle import StrategyLifecycleService
from apps.strategies.models import (
    ImmutableVersionError,
    Portfolio,
    PortfolioEvent,
    PortfolioMembership,
    QuantitativeGateError,
    StrategyVersion,
)
from apps.strategies.portfolio_alloc import (
    CONST_WEIGHT_MIN,
    ConstraintViolationError,
    equal_weight_weights,
    m2_weights_from_versions,
    m3_erc_from_versions,
    m4_min_variance_from_versions,
    validate_participant_count,
    validate_versions_correlation,
    validate_weight_bounds,
    validate_weight_sum,
    weights_to_pct,
)
from apps.strategies.portfolio_m5 import m5_weights_from_versions

AVAILABLE_METHODS = ('M1', 'M2', 'M3', 'M4', 'M5')


class PortfolioService:
    """Controlled portfolio allocation service (B2-6/B2-7)."""

    @classmethod
    def allocate(cls, portfolio, versions, method, *, actor=None):
        """Allocate a DRAFT portfolio with an accepted method (M1-M5).

        All steps run in one transaction.atomic(): on any domain error the
        whole transaction rolls back and nothing is written.
        Returns a dict with method, fractional/percent weights, the created
        memberships and the append-only PortfolioEvent.
        """
        if method not in AVAILABLE_METHODS:
            raise ConstraintViolationError(
                f'Method {method!r} is not available '
                f"(available: {', '.join(AVAILABLE_METHODS)})."
            )
        versions = sorted(
            versions, key=lambda v: (v.strategy.key, v.version_number)
        )
        with transaction.atomic():
            locked = Portfolio.objects.select_for_update().get(pk=portfolio.pk)
            if locked.status != 'DRAFT':
                raise ImmutableVersionError(
                    'Allocation is allowed only for DRAFT portfolios.'
                )
            if PortfolioMembership.objects.filter(portfolio=locked).exists():
                raise ConstraintViolationError(
                    'Portfolio already has memberships: one-time initial '
                    'allocation semantics (B2-6 F-2). Rebalance is a '
                    'separate feature and is not implemented.'
                )
            for version in versions:
                if version.status not in (
                    StrategyVersion.STATUS_PASSED,
                    StrategyVersion.STATUS_ACTIVE,
                ):
                    raise QuantitativeGateError(
                        f'Participant {version.strategy.key} '
                        f'v{version.version_number} has status '
                        f'{version.status!r}: PASSED or ACTIVE required '
                        '(fail-closed).'
                    )
            for version in versions:
                StrategyLifecycleService._evaluate_linked_evidence(version)
            cls._check_uniqueness(locked, versions)
            validate_participant_count(
                len(versions), locked.min_strategies,
                locked.max_strategies, locked.const_weight_max,
            )
            weights, metrics = cls._compute_weights(locked, versions, method)
            if method != 'M1':
                validate_versions_correlation(versions)
            pcts = weights_to_pct(weights)
            memberships = [
                PortfolioMembership.objects.create(
                    portfolio=locked, strategy_version=version,
                    weight_pct=pct,
                )
                for version, pct in zip(versions, pcts)
            ]
            locked.total_allocated_pct = sum(pcts, Decimal(0))
            locked.save(update_fields=['total_allocated_pct'])
            event = PortfolioEvent.objects.create(
                portfolio=locked, event_type='ALLOCATION',
                old_value={},
                new_value={
                    'method': method,
                    'weights': [str(w) for w in weights],
                    'weights_pct': [str(p) for p in pcts],
                    'metrics': metrics,
                    'actor': getattr(actor, 'username', '') or '',
                },
                reason=f'B2-6 allocation {method}',
            )
            return {
                'method': method,
                'weights': weights,
                'weights_pct': pcts,
                'memberships': memberships,
                'event': event,
            }

    @staticmethod
    def _check_uniqueness(portfolio, versions):
        strategy_ids = [v.strategy_id for v in versions]
        if len(set(strategy_ids)) != len(strategy_ids):
            raise ConstraintViolationError(
                'C-10: two versions of the same Strategy in one allocation.'
            )
        existing_strategy_ids = {
            m.strategy_version.strategy_id
            for m in PortfolioMembership.objects.filter(
                portfolio=portfolio
            ).select_related('strategy_version__strategy')
        }
        if existing_strategy_ids & set(strategy_ids):
            raise ConstraintViolationError(
                'C-10: Strategy already present in this portfolio '
                '(service-level uniqueness).'
            )

    @staticmethod
    def _compute_weights(portfolio, versions, method):
        kwargs = dict(
            min_strategies=portfolio.min_strategies,
            max_strategies=portfolio.max_strategies,
            min_weight=CONST_WEIGHT_MIN,
            max_weight=portfolio.const_weight_max,
        )
        if method == 'M1':
            weights = equal_weight_weights(
                [v.strategy.key for v in versions], **kwargs
            )
            return weights, {}
        if method == 'M2':
            _, weights, sigmas = m2_weights_from_versions(versions, **kwargs)
            return weights, {'sigmas': [str(s) for s in sigmas]}
        if method == 'M3':
            _, weights = m3_erc_from_versions(versions, **kwargs)
            return weights, {}
        if method == 'M4':
            _, weights = m4_min_variance_from_versions(versions, **kwargs)
            return weights, {}
        if method == 'M5':
            result = m5_weights_from_versions(versions)
            weights = [Decimal(w) for w in result.weights]
            validate_weight_bounds(
                weights, CONST_WEIGHT_MIN, portfolio.const_weight_max,
            )
            validate_weight_sum(weights)
            return weights, {
                'raw_weights': [str(w) for w in result.raw_weights],
                'raw_dr_std': str(result.raw_dr_std),
                'dr_std': str(result.dr_std),
                'passes': result.passes,
                'common_observations': result.common_observations,
            }
        raise ConstraintViolationError(
            f'Method {method!r} is not handled in _compute_weights.'
        )
