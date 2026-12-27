"""B2-2 focused tests: Portfolio membership constraints and write protection,
PortfolioEvent database-level append-only triggers.

Isolated from trading execution: no LIVE, scheduler or order activation.
Uses the test database only (in-memory SQLite under `manage.py test`).
"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import TestCase

from apps.strategies.models import (
    ImmutableVersionError,
    Portfolio,
    PortfolioEvent,
    PortfolioMembership,
    Strategy,
    StrategyVersion,
)


class B2PortfolioTestCase(TestCase):
    def setUp(self):
        self.strategy = Strategy.objects.create(key='b2_test_strategy', name='B2 Test')
        self.version = StrategyVersion.objects.create(
            strategy=self.strategy, version_number=1, config_snapshot={'x': 1},
        )
        self.portfolio = Portfolio.objects.create(name='B2 Portfolio')

    def make_membership(self, weight='30.00', version=None):
        return PortfolioMembership.objects.create(
            portfolio=self.portfolio,
            strategy_version=version or self.version,
            weight_pct=Decimal(weight),
        )

    def make_event(self):
        return PortfolioEvent.objects.create(
            portfolio=self.portfolio, event_type='ALLOCATION',
            old_value={}, new_value={'weight_pct': 30}, reason='test',
        )

    def direct_execute(self, sql, params=()):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)

    def assert_sql_blocked(self, sql, params=()):
        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                self.direct_execute(sql, params)


class B2MembershipConstraintTests(B2PortfolioTestCase):
    """Items 1-2: uniqueness and weight range (DB level + service level)."""

    def test_duplicate_membership_rejected(self):
        self.make_membership()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.make_membership()

    def test_db_weight_range_rejects_out_of_range(self):
        for bad in ('0', '100.01', '-5'):
            with self.assertRaises(DatabaseError):
                with transaction.atomic():
                    self.direct_execute(
                        'INSERT INTO strategies_portfoliomembership '
                        '(portfolio_id, strategy_version_id, weight_pct) '
                        'VALUES (%s, %s, %s)',
                        [self.portfolio.pk, self.version.pk.hex, bad],
                    )

    def test_db_weight_range_accepts_within_0_100(self):
        # DB constraint allows the full (0, 100] range; the lower service-level
        # maximum (const_weight_max * 100 = 40) is enforced by validate_weight.
        self.direct_execute(
            'INSERT INTO strategies_portfoliomembership '
            '(portfolio_id, strategy_version_id, weight_pct) VALUES (%s, %s, %s)',
            [self.portfolio.pk, self.version.pk.hex, '100'],
        )
        self.assertEqual(PortfolioMembership.objects.count(), 1)

    def test_service_level_max_weight_enforced(self):
        with self.assertRaises(ValidationError):
            self.make_membership(weight='40.01')
        with self.assertRaises(ValidationError):
            self.make_membership(weight='0')

    def test_valid_weights_create(self):
        membership = self.make_membership(weight='40.00')
        self.assertEqual(membership.weight_pct, Decimal('40.00'))
        membership = self.make_membership(weight='0.01', version=self.make_second_version())
        self.assertEqual(membership.weight_pct, Decimal('0.01'))

    def make_second_version(self):
        return StrategyVersion.objects.create(
            strategy=self.strategy, version_number=2, config_snapshot={'y': 2},
        )


class B2MembershipWriteProtectionTests(B2PortfolioTestCase):
    """Item 4: PortfolioMembershipQuerySet (B1 ImmutableQuerySet pattern)."""

    def test_queryset_update_blocked(self):
        membership = self.make_membership()
        with self.assertRaises(ImmutableVersionError):
            PortfolioMembership.objects.filter(pk=membership.pk).update(
                weight_pct=Decimal('20')
            )

    def test_queryset_delete_blocked(self):
        membership = self.make_membership()
        with self.assertRaises(ImmutableVersionError):
            PortfolioMembership.objects.filter(pk=membership.pk).delete()
        self.assertTrue(PortfolioMembership.objects.filter(pk=membership.pk).exists())

    def test_bulk_update_blocked(self):
        membership = self.make_membership()
        with self.assertRaises(ImmutableVersionError):
            PortfolioMembership.objects.bulk_update([membership], ['weight_pct'])

    def test_model_save_existing_blocked(self):
        membership = self.make_membership()
        membership.weight_pct = Decimal('20')
        with self.assertRaises(ImmutableVersionError):
            membership.save()

    def test_model_delete_blocked(self):
        membership = self.make_membership()
        with self.assertRaises(ImmutableVersionError):
            membership.delete()

    def test_bulk_create_valid(self):
        version2 = self.make_second_version()
        PortfolioMembership.objects.bulk_create([
            PortfolioMembership(
                portfolio=self.portfolio, strategy_version=self.version,
                weight_pct=Decimal('20'),
            ),
            PortfolioMembership(
                portfolio=self.portfolio, strategy_version=version2,
                weight_pct=Decimal('20'),
            ),
        ])
        self.assertEqual(PortfolioMembership.objects.count(), 2)

    def test_bulk_create_invalid_weight_rejected(self):
        with self.assertRaises(ValidationError):
            PortfolioMembership.objects.bulk_create([
                PortfolioMembership(
                    portfolio=self.portfolio, strategy_version=self.version,
                    weight_pct=Decimal('50'),
                ),
            ])
        with self.assertRaises(ValidationError):
            PortfolioMembership.objects.bulk_create([
                PortfolioMembership(
                    portfolio=self.portfolio, strategy_version=self.version,
                    weight_pct=Decimal('0'),
                ),
            ])
        self.assertEqual(PortfolioMembership.objects.count(), 0)

    def test_duplicate_bulk_create_rejected(self):
        self.make_membership()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PortfolioMembership.objects.bulk_create([
                    PortfolioMembership(
                        portfolio=self.portfolio, strategy_version=self.version,
                        weight_pct=Decimal('20'),
                    ),
                ])

    def test_controlled_internal_update_path(self):
        membership = self.make_membership()
        updated = (
            PortfolioMembership.objects.filter(pk=membership.pk)
            ._b1_internal()
            .update(weight_pct=Decimal('20.00'))
        )
        self.assertEqual(updated, 1)
        membership.refresh_from_db()
        self.assertEqual(membership.weight_pct, Decimal('20.00'))

    def test_controlled_update_enforces_service_max(self):
        # C-1: even the controlled internal path must enforce the service
        # maximum (const_weight_max * 100 = 40). Writing 99% must fail and
        # must not change the stored data.
        membership = self.make_membership(weight='30.00')
        with self.assertRaises(ValidationError):
            (
                PortfolioMembership.objects.filter(pk=membership.pk)
                ._b1_internal()
                .update(weight_pct=Decimal('99'))
            )
        membership.refresh_from_db()
        self.assertEqual(membership.weight_pct, Decimal('30.00'))

    def test_controlled_update_enforces_db_range(self):
        # C-1: the controlled path also enforces the DB range (0, 100].
        membership = self.make_membership(weight='30.00')
        for bad in ('0', '100.01'):
            with self.assertRaises(ValidationError):
                (
                    PortfolioMembership.objects.filter(pk=membership.pk)
                    ._b1_internal()
                    .update(weight_pct=Decimal(bad))
                )
        membership.refresh_from_db()
        self.assertEqual(membership.weight_pct, Decimal('30.00'))

    def test_ordinary_callers_cannot_bypass(self):
        self.make_membership()
        with self.assertRaises(ImmutableVersionError):
            PortfolioMembership.objects.all().update(weight_pct=Decimal('10'))
        with self.assertRaises(ImmutableVersionError):
            PortfolioMembership.objects.all().delete()

    def make_second_version(self):
        return StrategyVersion.objects.create(
            strategy=self.strategy, version_number=2, config_snapshot={'y': 2},
        )


class B2PortfolioEventTriggerTests(B2PortfolioTestCase):
    """Item 5: PortfolioEvent database-level append-only triggers (direct SQL)."""

    def test_direct_sql_update_blocked(self):
        event = self.make_event()
        self.assert_sql_blocked(
            'UPDATE strategies_portfolioevent SET reason=%s WHERE id=%s',
            ['hacked', event.pk],
        )
        event.refresh_from_db()
        self.assertEqual(event.reason, 'test')

    def test_direct_sql_delete_blocked(self):
        event = self.make_event()
        self.assert_sql_blocked(
            'DELETE FROM strategies_portfolioevent WHERE id=%s', [event.pk],
        )
        self.assertTrue(PortfolioEvent.objects.filter(pk=event.pk).exists())

    def test_direct_sql_insert_allowed(self):
        self.direct_execute(
            'INSERT INTO strategies_portfolioevent '
            '(event_type, old_value, new_value, reason, created_at, '
            'portfolio_id, strategy_version_id) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s)',
            ['ALLOCATION', '{}', '{}', 'direct sql', '2026-12-26 18:00:00',
             self.portfolio.pk, self.version.pk.hex],
        )
        self.assertEqual(PortfolioEvent.objects.count(), 1)

    def test_orm_append_only_manager_blocked(self):
        event = self.make_event()
        with self.assertRaises(ImmutableVersionError):
            PortfolioEvent.append_only.filter(pk=event.pk).update(reason='x')
        with self.assertRaises(ImmutableVersionError):
            PortfolioEvent.append_only.filter(pk=event.pk).delete()
        with self.assertRaises(ImmutableVersionError):
            event.delete()
        event.reason = 'x'
        with self.assertRaises(ImmutableVersionError):
            event.save()

    def test_default_manager_orm_blocked(self):
        # C-2: the default manager is the protected QuerySet (B1 pattern),
        # so ORM-level update/delete are blocked at the ORM layer too.
        event = self.make_event()
        with self.assertRaises(ImmutableVersionError):
            PortfolioEvent.objects.filter(pk=event.pk).update(reason='x')
        with self.assertRaises(ImmutableVersionError):
            PortfolioEvent.objects.filter(pk=event.pk).delete()

    def test_related_manager_no_bypass(self):
        # C-2: portfolio.events derives from the protected default manager.
        event = self.make_event()
        with self.assertRaises(ImmutableVersionError):
            self.portfolio.events.filter(pk=event.pk).update(reason='x')
        with self.assertRaises(ImmutableVersionError):
            self.portfolio.events.filter(pk=event.pk).delete()

    def test_new_event_creation_allowed(self):
        # C-2: legitimate INSERT remains allowed through the default manager.
        event = PortfolioEvent.objects.create(
            portfolio=self.portfolio, event_type='REBALANCE',
            old_value={}, new_value={}, reason='new',
        )
        self.assertIsNotNone(event.pk)
        self.assertEqual(PortfolioEvent.objects.count(), 1)
