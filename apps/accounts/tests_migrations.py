import importlib

from django.apps import apps
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings


class DisableLiveTradingMigrationTests(TestCase):
    def test_existing_installation_is_switched_to_live_off(self):
        settings = SystemGlobalSettings.get_settings()
        settings.allow_live_trading = True
        settings.save(update_fields=['allow_live_trading'])

        migration = importlib.import_module(
            'apps.accounts.migrations.0012_allow_live_trading_default_false'
        )
        migration.disable_live_trading(apps, None)

        settings.refresh_from_db()
        self.assertFalse(settings.allow_live_trading)
