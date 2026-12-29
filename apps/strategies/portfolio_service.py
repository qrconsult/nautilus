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
from django.utils import timezone

from apps.strategies.b2_observations import (
    B2QueryError,
    load_b2_window,
    resolve_b2_scope,
)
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
    InsufficientOverlapError,
    InvalidObservationError,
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
    def allocate(cls, portfolio, versions, method, *, actor=None,
                 now_utc=None, settings=None, approved_protocols=None):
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
        now = now_utc or timezone.now()
        with transaction.atomic():
            locked = Portfolio.objects.select_for_update().get(pk=portfolio.pk)
            # Owner-scoped access control (M-10 Phase A correction):
            # - Owned portfolio (owner_id set): actor must be the owner or staff.
            #   actor=None can never authorize an owned portfolio (fail-closed).
            # - Legacy owner=NULL portfolio: actor=None is allowed as the
            #   explicitly trusted internal service path (existing B2 internal
            #   callers omit actor). A staff actor is also allowed. Any
            #   non-None non-staff actor is rejected (fail-closed).
            #   No HTTP caller can supply actor=None: the view always passes
            #   request.user and already rejects non-staff legacy rows.
            if locked.owner_id is not None:
                if actor is None:
                    raise ConstraintViolationError(
                        'Allocation rejected: actor=None cannot authorize an '
                        'owned portfolio (fail-closed).'
                    )
                if locked.owner_id != actor.id and not actor.is_staff:
                    raise ConstraintViolationError(
                        'Allocation rejected: actor does not own this portfolio '
                        'and is not staff (fail-closed).'
                    )
            else:
                # Legacy owner=NULL row: trusted internal path (actor=None)
                # or staff actor allowed; non-staff actor rejected.
                if actor is not None and not actor.is_staff:
                    raise ConstraintViolationError(
                        'Allocation rejected: legacy owner=NULL portfolio '
                        'rejects non-staff actor (fail-closed).'
                    )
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
            cls._validate_observations(
                versions, now_utc=now, settings=settings,
                approved_protocols=approved_protocols,
            )
            weights, metrics = cls._compute_weights(
                locked, versions, method, now_utc=now, settings=settings,
                approved_protocols=approved_protocols,
            )
            if method != 'M1':
                validate_versions_correlation(
                    versions, now_utc=now, settings=settings,
                    approved_protocols=approved_protocols,
                )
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
    def _validate_observations(versions, *, now_utc=None, settings=None,
                               approved_protocols=None):
        """Every participant must have one strictly validated obs-v2 source."""
        now = now_utc or timezone.now()
        insufficient_codes = {
            'NO_VALIDATED_OBSERVATIONS', 'INCOMPLETE_WINDOW',
            'INSUFFICIENT_WINDOW', 'INCOMPLETE_720_WINDOW',
        }
        invalid_codes = {
            'PAIR_ID_AMBIGUOUS', 'MIXED_SOURCES', 'MIXED_PROVENANCE',
            'PAIR_SCOPE_MISMATCH', 'PROVENANCE_HASH_MISMATCH',
            'SOURCE_EVIDENCE_MISMATCH', 'INVALID_OBSERVATION',
            'DUPLICATE_TIMESTAMP', 'OBSERVATION_NOT_HOUR_ALIGNED',
            'END_TS_NOT_HOUR_ALIGNED', 'TIER_NOT_B2_ELIGIBLE',
        }
        for version in versions:
            try:
                scope = resolve_b2_scope(version.pk, pair_id=None)
                load_b2_window(
                    strategy_version_id=version.pk,
                    pair_id=scope.pair_id,
                    period='1h',
                    source_result_id=scope.source_result_id,
                    now_utc=now,
                    settings=settings,
                    approved_protocols=approved_protocols,
                )
            except B2QueryError as exc:
                code = getattr(exc, 'code', '')
                if code in insufficient_codes:
                    raise InsufficientOverlapError(str(exc)) from exc
                if code in invalid_codes:
                    raise InvalidObservationError(str(exc)) from exc
                raise

    @staticmethod
    def _compute_weights(portfolio, versions, method, *, now_utc=None,
                         settings=None, approved_protocols=None):
        kwargs = dict(
            min_strategies=portfolio.min_strategies,
            max_strategies=portfolio.max_strategies,
            min_weight=CONST_WEIGHT_MIN,
            max_weight=portfolio.const_weight_max,
        )
        window_kwargs = dict(
            now_utc=now_utc, settings=settings,
            approved_protocols=approved_protocols,
        )
        if method == 'M1':
            weights = equal_weight_weights(
                [v.strategy.key for v in versions], **kwargs
            )
            return weights, {}
        if method == 'M2':
            _, weights, sigmas = m2_weights_from_versions(
                versions, **kwargs, **window_kwargs)
            return weights, {'sigmas': [str(s) for s in sigmas]}
        if method == 'M3':
            _, weights = m3_erc_from_versions(
                versions, **kwargs, **window_kwargs)
            return weights, {}
        if method == 'M4':
            _, weights = m4_min_variance_from_versions(
                versions, **kwargs, **window_kwargs)
            return weights, {}
        if method == 'M5':
            result = m5_weights_from_versions(versions, **window_kwargs)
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
