import os

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.exchanges.models import ExchangeAccount


class EncryptionTests(TestCase):
    def test_api_keys_are_encrypted_in_db_and_decrypted_in_model(self):
        account = ExchangeAccount.objects.create(
            name="Enc Test", exchange_id='bybit', api_key='plain-key', api_secret='plain-secret',
            api_password='plain-pass',
        )
        with connection.cursor() as cur:
            cur.execute(
                "SELECT api_key, api_secret, api_password FROM exchanges_exchangeaccount WHERE id=%s",
                [account.id],
            )
            raw_key, raw_secret, raw_pass = cur.fetchone()

        self.assertTrue(raw_key.startswith('enc:v1:'))
        self.assertTrue(raw_secret.startswith('enc:v1:'))
        self.assertTrue(raw_pass.startswith('enc:v1:'))
        self.assertNotIn('plain-key', raw_key)

        account.refresh_from_db()
        self.assertEqual(account.api_key, 'plain-key')
        self.assertEqual(account.api_secret, 'plain-secret')
        self.assertEqual(account.api_password, 'plain-pass')

    def test_profile_and_global_secrets_are_encrypted(self):
        user = User.objects.create_user(username='enc-user', password='x')
        profile = UserTradingProfile.objects.create(user=user, custom_api_key='llm-secret')
        settings_obj = SystemGlobalSettings.get_settings()
        settings_obj.telegram_bot_token = 'tg-secret'
        settings_obj.save()

        with connection.cursor() as cur:
            cur.execute("SELECT custom_api_key FROM accounts_usertradingprofile WHERE id=%s", [profile.id])
            self.assertTrue(cur.fetchone()[0].startswith('enc:v1:'))
            cur.execute("SELECT telegram_bot_token FROM accounts_systemglobalsettings WHERE id=%s", [settings_obj.id])
            self.assertTrue(cur.fetchone()[0].startswith('enc:v1:'))

        profile.refresh_from_db()
        settings_obj.refresh_from_db()
        self.assertEqual(profile.custom_api_key, 'llm-secret')
        self.assertEqual(settings_obj.telegram_bot_token, 'tg-secret')

    def test_empty_secrets_stay_empty(self):
        account = ExchangeAccount.objects.create(name="Empty", exchange_id='okx', api_key='', api_secret='')
        with connection.cursor() as cur:
            cur.execute("SELECT api_key FROM exchanges_exchangeaccount WHERE id=%s", [account.id])
            self.assertEqual(cur.fetchone()[0], '')


class SQLitePragmaTests(TestCase):
    def test_busy_timeout_is_configured(self):
        from django.conf import settings

        expected_ms = int(settings.DATABASES['default'].get('OPTIONS', {}).get('timeout', 5) * 1000)
        with connection.cursor() as cur:
            cur.execute('PRAGMA busy_timeout')
            self.assertEqual(cur.fetchone()[0], expected_ms)

    def test_secret_key_fallback_produces_valid_fernet(self):
        from apps.core.crypto import decrypt_value, encrypt_value

        token = encrypt_value('roundtrip')
        self.assertTrue(token.startswith('enc:v1:'))
        self.assertEqual(decrypt_value(token), 'roundtrip')

    def test_plaintext_legacy_value_is_returned_as_is(self):
        from apps.core.crypto import decrypt_value

        self.assertEqual(decrypt_value('legacy-plaintext'), 'legacy-plaintext')


class SchedulerVerdictHookTests(TestCase):
    """In-app цикл (кнопка запуска) зовёт теневой проход, как и внешний воркер.

    Без этого карточки в этом режиме создаются, а вердиктов нет: тень молча
    не наполняется.
    """

    def test_run_scheduler_once_calls_verdict_pass(self):
        from unittest.mock import patch

        from apps.core.runtime_manager import RuntimeServiceManager

        with patch(
            'apps.market_data.tasks.run_market_data_scheduler', return_value=0,
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts',
        ) as verdicts:
            message = RuntimeServiceManager._run_scheduler_once()
        verdicts.assert_called_once()
        self.assertIn('выполнен', message)

    def test_verdict_pass_runs_after_market_data(self):
        from unittest.mock import patch

        from apps.core.runtime_manager import RuntimeServiceManager

        order = []

        def collect(*, include_study):
            self.assertFalse(include_study)
            order.append('data')
            return 0

        with patch(
            'apps.market_data.tasks.run_market_data_scheduler', side_effect=collect,
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts',
            side_effect=lambda: order.append('verdicts'),
        ):
            RuntimeServiceManager._run_scheduler_once()
        self.assertEqual(order, ['data', 'verdicts'])
