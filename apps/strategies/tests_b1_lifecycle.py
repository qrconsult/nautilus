"""Тесты B1: версионирование стратегий, жизненный цикл, DSR-гейт и аудит.

Изолированы от торгового исполнения: не активируют LIVE, планировщик и ордера.
"""

import json
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.dsr import TRIALS_MULTIPLICITY, effective_dsr, quantize_dsr
from apps.strategies.gate import ResearchGate
from apps.strategies.lifecycle import StrategyLifecycleService
from apps.strategies.models import (
    BacktestResult,
    ImmutableVersionError,
    InvalidTransitionError,
    QuantitativeGateError,
    Strategy,
    StrategyLifecycleError,
    StrategyLifecycleEvent,
    StrategyVersion,
    canonical_config_hash,
)


class B1TestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='b1-owner', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='B1', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.strategy = Strategy.objects.create(key='trend_breakout', name='Trend Breakout')
        self.settings = SystemGlobalSettings.get_settings()

    def grant(self, user, *codenames):
        for codename in codenames:
            user.user_permissions.add(Permission.objects.get(codename=codename))
        # Очистка кэша прав пользователя между шагами теста.
        if hasattr(user, '_perm_cache'):
            del user._perm_cache
        if hasattr(user, '_user_perm_cache'):
            del user._user_perm_cache
        return user

    def make_version(self, number=1, config=None, **kwargs):
        return StrategyVersion.objects.create(
            strategy=self.strategy,
            version_number=number,
            config_snapshot=config if config is not None else {'threshold': 0.4},
            created_by=self.user,
            **kwargs,
        )

    def link_valid_backtest(self, version, actor, score='0.9682', **kwargs):
        result = self.make_backtest(score=score, **kwargs)
        StrategyLifecycleService.link_backtest_to_version(result, version, actor)
        return result

    def make_backtest(self, *, score='0.9682', trials=TRIALS_MULTIPLICITY,
                      status='PASSED', params=None, **overrides):
        result = BacktestResult.objects.create(
            pair=self.pair, strategy='trend_breakout',
            engine_version=ResearchGate.ENGINE_VERSION,
            status=status, is_oos_positive=True, oos_trades=50,
            oos_max_drawdown_pct=Decimal('5'),
            oos_net_return_pct=Decimal('3'),
            deflated_sharpe=Decimal(score) if score is not None else Decimal('0'),
            deflated_sharpe_multiplicity=Decimal(score) if score is not None else None,
            deflated_sharpe_trials=trials,
            data_end=timezone.now(),
            params=params or {},
        )
        if overrides:
            for field, value in overrides.items():
                setattr(result, field, value)
            result.save(update_fields=list(overrides))
        return result


class B1ModelConstraintsTests(B1TestBase):
    def test_canonical_config_hash_on_create(self):
        version = self.make_version(config={'b': 2, 'a': 1})
        self.assertEqual(version.config_hash, canonical_config_hash({'a': 1, 'b': 2}))
        self.assertEqual(len(version.config_hash), 64)
        self.assertEqual(version.status, StrategyVersion.STATUS_DRAFT)

    def test_version_number_unique_per_strategy(self):
        self.make_version(number=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_version(number=1)

    def test_same_version_number_allowed_for_different_strategy(self):
        other = Strategy.objects.create(key='mean_reversion')
        self.make_version(number=1)
        StrategyVersion.objects.create(
            strategy=other, version_number=1, config_snapshot={'x': 1},
        )
        self.assertEqual(StrategyVersion.objects.count(), 2)

    def test_strategy_key_immutable(self):
        with self.assertRaises(ImmutableVersionError):
            self.strategy.key = 'renamed'
            self.strategy.save()
        self.strategy.refresh_from_db()
        self.assertEqual(self.strategy.key, 'trend_breakout')

    def test_version_direct_mutation_blocked(self):
        version = self.make_version()
        with self.assertRaises(ImmutableVersionError):
            version.config_snapshot = {'tampered': True}
            version.save()
        version.refresh_from_db()
        self.assertEqual(version.config_snapshot, {'threshold': 0.4})

    def test_version_direct_status_change_blocked(self):
        version = self.make_version()
        with self.assertRaises(ImmutableVersionError):
            version.status = StrategyVersion.STATUS_ACTIVE
            version.save()

    def test_version_queryset_update_and_delete_blocked(self):
        version = self.make_version()
        with self.assertRaises(ImmutableVersionError):
            StrategyVersion.objects.filter(pk=version.pk).update(status='ACTIVE')
        with self.assertRaises(ImmutableVersionError):
            StrategyVersion.objects.filter(pk=version.pk).delete()
        with self.assertRaises(ImmutableVersionError):
            version.delete()
        self.assertEqual(StrategyVersion.objects.count(), 1)

    def test_transition_matrix_is_fail_closed(self):
        self.assertEqual(
            set(StrategyVersion.ALLOWED_TRANSITIONS[StrategyVersion.STATUS_DRAFT]),
            {'PASSED', 'ARCHIVED'},
        )
        self.assertEqual(
            set(StrategyVersion.ALLOWED_TRANSITIONS[StrategyVersion.STATUS_PASSED]),
            {'ACTIVE', 'ARCHIVED'},
        )
        self.assertEqual(
            set(StrategyVersion.ALLOWED_TRANSITIONS[StrategyVersion.STATUS_ACTIVE]),
            {'ARCHIVED'},
        )
        self.assertEqual(StrategyVersion.ALLOWED_TRANSITIONS[StrategyVersion.STATUS_ARCHIVED], ())

    def test_model_transition_validation_allows_only_declared_edges(self):
        version = self.make_version()
        for target in ('PASSED', 'ARCHIVED'):
            self.assertTrue(version.can_transition_to(target))
            version.validate_transition(target)
        for target in ('ACTIVE', 'DRAFT', 'UNKNOWN'):
            self.assertFalse(version.can_transition_to(target))
            with self.assertRaises(InvalidTransitionError):
                version.validate_transition(target)

    def test_internal_transition_flag_still_rejects_invalid_edges(self):
        version = self.make_version()
        version.status = StrategyVersion.STATUS_ACTIVE
        version._b1_transition_allowed = True
        with self.assertRaises(InvalidTransitionError):
            version.save()
        version.refresh_from_db()
        self.assertEqual(version.status, StrategyVersion.STATUS_DRAFT)


ALL_PERMS = (
    'add_strategy', 'add_strategyversion', 'change_strategyversion',
    'edit_draft_strategyversion', 'submit_strategyversion',
    'activate_strategyversion', 'archive_strategyversion',
    'link_backtest_strategyversion', 'view_strategyversion',
)


class B1VersioningAndNumberingTests(B1TestBase):
    def test_create_strategy_and_sequential_versions(self):
        actor = self.grant(self.user, *ALL_PERMS)
        strategy = StrategyLifecycleService.create_strategy('mean_reversion', actor, name='Mean Reversion')
        versions = [
            StrategyLifecycleService.create_strategy_version(strategy, {'n': i}, actor)
            for i in range(3)
        ]
        self.assertEqual([v.version_number for v in versions], [1, 2, 3])
        self.assertEqual([v.status for v in versions], ['DRAFT'] * 3)
        self.assertEqual(len({v.config_hash for v in versions}), 3)

    def test_draft_config_update_allowed_and_published_immutable(self):
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        updated = StrategyLifecycleService.update_draft_config(version, {'a': 2}, actor)
        self.assertEqual(updated.config_snapshot, {'a': 2})
        self.assertEqual(updated.config_hash, canonical_config_hash({'a': 2}))

        self.link_valid_backtest(updated, actor)
        StrategyLifecycleService.submit_version_for_approval(updated, actor)
        with self.assertRaises(ImmutableVersionError):
            StrategyLifecycleService.update_draft_config(updated, {'a': 3}, actor)
        updated.refresh_from_db()
        self.assertEqual(updated.config_snapshot, {'a': 2})

    def test_history_reproducible(self):
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        history = StrategyLifecycleService.retrieve_version_history(self.strategy, actor)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['version_number'], 1)
        self.assertEqual(history[0]['config_hash'], version.config_hash)
        self.assertEqual(history[0]['audit'][0]['action'], 'VERSION_CREATED')
        self.assertEqual(history[0]['audit'][0]['actor_id'], actor.pk)
        self.assertEqual(
            StrategyLifecycleEvent.objects.get(action='VERSION_CREATED').actor_username,
            actor.username,
        )


class B1LifecycleTransitionTests(B1TestBase):
    def _actor(self):
        return self.grant(self.user, *ALL_PERMS)

    def test_full_happy_path_transitions(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        self.link_valid_backtest(version, actor, score='0.9682')
        StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'PASSED')
        self.assertEqual(version.dsr_score, Decimal('0.9682'))
        self.assertEqual(version.dsr_trials, TRIALS_MULTIPLICITY)

        StrategyLifecycleService.activate_version(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'ACTIVE')
        self.assertEqual(version.approved_by_id, actor.pk)
        self.assertIsNotNone(version.published_at)

        StrategyLifecycleService.archive_version(version, actor, reason='retired')
        version.refresh_from_db()
        self.assertEqual(version.status, 'ARCHIVED')
        self.assertIsNotNone(version.archived_at)

        actions = list(StrategyLifecycleEvent.objects.filter(version=version).values_list('action', flat=True))
        self.assertEqual(actions, [
            'VERSION_CREATED', 'BACKTEST_LINKED', 'SUBMITTED_FOR_APPROVAL',
            'VERSION_ACTIVATED', 'VERSION_ARCHIVED',
        ])

    def test_invalid_transitions_fail_closed(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.activate_version(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')

        self.link_valid_backtest(version, actor)
        StrategyLifecycleService.submit_version_for_approval(version, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        self.assertEqual(
            StrategyLifecycleEvent.objects.filter(action='SUBMITTED_FOR_APPROVAL').count(), 1,
        )

        StrategyLifecycleService.activate_version(version, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.activate_version(version, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)

        StrategyLifecycleService.archive_version(version, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.archive_version(version, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.activate_version(version, actor)

    def test_draft_to_archived_discard_path(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        StrategyLifecycleService.archive_version(version, actor, reason='discarded draft')
        version.refresh_from_db()
        self.assertEqual(version.status, 'ARCHIVED')


class B1QuantitativeGateTests(B1TestBase):
    def _actor(self):
        return self.grant(self.user, *ALL_PERMS)

    def test_missing_evidence_fails_closed(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')
        self.assertEqual(StrategyLifecycleEvent.objects.filter(version=version).count(), 1)

    def test_wrong_trials_fails_closed(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        result = self.link_valid_backtest(version, actor, trials=384)
        result.refresh_from_db()
        self.assertEqual(result.validation_status, 'FAILED')
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')

    def test_low_dsr_rejected(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        result = self.link_valid_backtest(version, actor, score='0.8100')
        result.refresh_from_db()
        self.assertEqual(result.validation_status, 'FAILED')
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')

    def test_arbitrary_dsr_evidence_rejected(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(
                version, actor,
                dsr_evidence={'deflated_sharpe_multiplicity': Decimal('0.9999'),
                              'deflated_sharpe_trials': TRIALS_MULTIPLICITY},
            )
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')
        self.assertEqual(StrategyLifecycleEvent.objects.filter(version=version).count(), 1)
        self.assertEqual(BacktestResult.objects.count(), 0)

    def test_historical_rows_cannot_authorize_version(self):
        actor = self._actor()
        # Исторические строки: version=None, validation_status='PASSED', validation_evidence={}
        self.make_backtest(score='0.9682')
        self.make_backtest(
            deflated_sharpe_multiplicity=None, deflated_sharpe_trials=None,
            validation_evidence={'dsr': '0.9999', 'trials': TRIALS_MULTIPLICITY},
        )
        self.make_backtest(trials=384)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {'a': 1}, actor)
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')

    def test_activation_rechecks_linked_results(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        result = self.link_valid_backtest(version, actor)
        StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'PASSED')
        # Имитация потери/порчи доказательства после одобрения.
        result.deflated_sharpe_multiplicity = None
        result.deflated_sharpe_trials = None
        result.save(update_fields=['deflated_sharpe_multiplicity', 'deflated_sharpe_trials'])
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.activate_version(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'PASSED')

    def test_linked_backtest_evidence_used(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        result = self.make_backtest(score='0.9682')
        StrategyLifecycleService.link_backtest_to_version(result, version, actor)
        StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'PASSED')
        self.assertEqual(version.dsr_trials, TRIALS_MULTIPLICITY)

    def test_linked_backtest_requires_full_research_gate(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        result = self.make_backtest(score='0.9682')
        result.oos_trades = 1  # ниже порога min_oos_trades=30
        result.save(update_fields=['oos_trades'])
        StrategyLifecycleService.link_backtest_to_version(result, version, actor)
        result.refresh_from_db()
        self.assertEqual(result.validation_status, 'FAILED')
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')

    def test_p13_invariants_unchanged(self):
        self.assertEqual(TRIALS_MULTIPLICITY, 776)
        self.assertEqual(quantize_dsr(self.settings.min_deflated_sharpe), Decimal('0.9500'))
        self.assertIsNone(effective_dsr(self.make_backtest(trials=384)))
        self.assertEqual(effective_dsr(self.make_backtest(score='0.9682')), Decimal('0.9682'))


class B1BacktestTraceabilityTests(B1TestBase):
    def _actor(self):
        return self.grant(self.user, *ALL_PERMS)

    def test_historical_rows_compatible(self):
        result = self.make_backtest()
        self.assertIsNone(result.version)
        self.assertEqual(result.validation_status, 'PASSED')
        self.assertEqual(result.validation_evidence, {})
        self.assertTrue(ResearchGate.evaluate_result(result, settings=self.settings).allowed)

    def test_link_backtest_records_config_and_dsr_evidence(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(
            self.strategy, {'threshold': 0.4}, actor,
        )
        result = self.make_backtest(score='0.9682')
        approved_before = result.approved_for_live
        StrategyLifecycleService.link_backtest_to_version(result, version, actor)
        result.refresh_from_db()
        self.assertEqual(result.version_id, version.pk)
        self.assertEqual(result.validation_status, 'PASSED')
        self.assertEqual(result.validation_evidence['config_hash'], version.config_hash)
        self.assertEqual(result.validation_evidence['dsr'], '0.9682')
        self.assertEqual(result.validation_evidence['trials'], TRIALS_MULTIPLICITY)
        self.assertEqual(result.approved_for_live, approved_before)
        self.assertEqual(result.deflated_sharpe_multiplicity, Decimal('0.9682'))

    def test_link_backtest_without_dsr_marks_failed(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        result = self.make_backtest(trials=384)
        StrategyLifecycleService.link_backtest_to_version(result, version, actor)
        result.refresh_from_db()
        self.assertEqual(result.validation_status, 'FAILED')
        self.assertIsNone(result.validation_evidence['dsr'])

    def test_link_rejects_strategy_or_config_mismatch(self):
        actor = self._actor()
        version = StrategyLifecycleService.create_strategy_version(
            self.strategy, {'threshold': 0.4}, actor,
        )
        wrong_strategy = self.make_backtest(params={'config_hash': version.config_hash})
        wrong_strategy.strategy = 'mean_reversion'
        wrong_strategy.save(update_fields=['strategy'])
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.link_backtest_to_version(wrong_strategy, version, actor)

        hash_mismatch = self.make_backtest(params={'config_hash': '0' * 64})
        with self.assertRaises(QuantitativeGateError):
            StrategyLifecycleService.link_backtest_to_version(hash_mismatch, version, actor)


class B1AuthorizationAuditAndConcurrencyTests(B1TestBase):
    def test_authorization_boundaries(self):
        forbidden = User.objects.create_user(username='b1-noperm', password='x')
        version = self.make_version()
        with self.assertRaises(PermissionDenied):
            StrategyLifecycleService.create_strategy('no-perm', forbidden)
        with self.assertRaises(PermissionDenied):
            StrategyLifecycleService.create_strategy_version(self.strategy, {}, forbidden)
        with self.assertRaises(PermissionDenied):
            StrategyLifecycleService.submit_version_for_approval(version, forbidden)
        with self.assertRaises(PermissionDenied):
            StrategyLifecycleService.retrieve_version_history(self.strategy, forbidden)
        with self.assertRaises(PermissionDenied):
            StrategyLifecycleService.archive_version(version, forbidden)
        self.assertEqual(StrategyLifecycleEvent.objects.count(), 0)

    def test_audit_is_append_only(self):
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        event = StrategyLifecycleEvent.objects.get(version=version)
        with self.assertRaises(ImmutableVersionError):
            event.reason = 'tampered'
            event.save()
        with self.assertRaises(ImmutableVersionError):
            StrategyLifecycleEvent.objects.filter(pk=event.pk).update(reason='tampered')
        with self.assertRaises(ImmutableVersionError):
            StrategyLifecycleEvent.objects.filter(pk=event.pk).delete()
        with self.assertRaises(ImmutableVersionError):
            event.delete()

    def test_transaction_rollback_on_audit_failure(self):
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        self.link_valid_backtest(version, actor)
        with __import__('unittest.mock', fromlist=['patch']).patch(
            'apps.strategies.lifecycle.StrategyLifecycleService._record_audit',
            side_effect=RuntimeError('audit unavailable'),
        ):
            with self.assertRaises(RuntimeError):
                StrategyLifecycleService.submit_version_for_approval(version, actor)
        version.refresh_from_db()
        self.assertEqual(version.status, 'DRAFT')
        self.assertIsNone(version.dsr_score)

    def test_concurrent_transition_only_one_wins(self):
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        first = StrategyVersion.objects.get(pk=version.pk)
        second = StrategyVersion.objects.get(pk=version.pk)
        self.link_valid_backtest(version, actor)
        StrategyLifecycleService.submit_version_for_approval(first, actor)
        with self.assertRaises(InvalidTransitionError):
            StrategyLifecycleService.submit_version_for_approval(second, actor)
        self.assertEqual(
            StrategyLifecycleEvent.objects.filter(action='SUBMITTED_FOR_APPROVAL').count(), 1,
        )


class B1AuditDatabaseGuardTests(B1TestBase):
    def test_db_triggers_enforce_append_only(self):
        if connection.vendor != 'sqlite':
            self.skipTest('Проверка триггеров SQLite специфична для текущей тестовой БД.')
        actor = self.grant(self.user, *ALL_PERMS)
        version = StrategyLifecycleService.create_strategy_version(self.strategy, {}, actor)
        event = StrategyLifecycleEvent.objects.get(version=version)
        with self.assertRaises(DatabaseError):
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE strategies_strategylifecycleevent SET reason = %s WHERE id = %s',
                    ['tampered', event.pk],
                )
        with self.assertRaises(DatabaseError):
            with connection.cursor() as cursor:
                cursor.execute(
                    'DELETE FROM strategies_strategylifecycleevent WHERE id = %s',
                    [event.pk],
                )
        self.assertTrue(StrategyLifecycleEvent.objects.filter(pk=event.pk).exists())

