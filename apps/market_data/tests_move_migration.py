import uuid
from datetime import datetime, timezone

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class MoveRadarMigrationTests(TransactionTestCase):
    def test_0008_backfills_event_uuid_and_keeps_old_payload(self):
        executor = MigrationExecutor(connection)
        executor.migrate([('market_data', '0007_move_tracker')])
        old_apps = executor.loader.project_state(
            [('market_data', '0007_move_tracker')]
        ).apps
        Account = old_apps.get_model('exchanges', 'ExchangeAccount')
        OldMoveEvent = old_apps.get_model('market_data', 'MoveEvent')
        account = Account.objects.create(name='Migration test', exchange_id='bybit')
        old_evidence = {'reason': 'old reason', 'depth_usd': 42}
        old_observation = {'status': 'thin', 'thin_exit': True}
        old_control = {'status': 'miss'}
        old = OldMoveEvent.objects.create(
            account_id=account.pk, symbol='OLD/USDT:USDT',
            alerted_at=datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc),
            stage='early', evidence=old_evidence,
            observation=old_observation, control_symbol='CTRL/USDT:USDT',
            control=old_control, finished=True,
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('market_data', '0008_move_radar_foundation')])
        new_apps = executor.loader.project_state(
            [('market_data', '0008_move_radar_foundation')]
        ).apps
        NewMoveEvent = new_apps.get_model('market_data', 'MoveEvent')
        migrated = NewMoveEvent.objects.get(pk=old.pk)

        self.assertIsInstance(migrated.event_id, uuid.UUID)
        self.assertEqual(migrated.algorithm, 'PRICE_MOMENTUM_V1')
        self.assertEqual(migrated.model_version, 'v1')
        self.assertEqual(migrated.evidence, old_evidence)
        self.assertEqual(migrated.observation, old_observation)
        self.assertEqual(migrated.control, old_control)
        self.assertEqual(migrated.stage, 'early')
        self.assertEqual(migrated.observation['status'], 'thin')
