"""Вывод команды run_verdicts: проверяется без сети и без ключа."""

from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount


class RunVerdictsCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='op', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Op', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=False, is_active=True,
        )

    def test_disabled_flag_reports_and_exits(self):
        # get_settings() берёт первую строку, а не id=1: правим именно её,
        # иначе тест создал бы вторую настройку и проверял не тот объект
        s = SystemGlobalSettings.get_settings()
        s.ai_verdict_enabled = False
        s.save()
        out = StringIO()
        call_command('run_verdicts', stdout=out)
        self.assertIn('выключен в настройках', out.getvalue())

    def test_unknown_account_raises_command_error(self):
        with self.assertRaises(CommandError):
            call_command('run_verdicts', account=999999, stdout=StringIO())

    def test_negative_limit_is_rejected(self):
        with self.assertRaises(CommandError):
            call_command('run_verdicts', limit=-1, stdout=StringIO())

    def test_negative_limit_is_rejected_before_run(self):
        # Отказ должен случиться до обращения к сервису: иначе при выключенном
        # флаге run вернёт нули, и оператор прочитает «очередь пуста» вместо
        # ошибки в аргументе.
        with patch(
            'apps.decision.management.commands.run_verdicts.SignalVerdictService.run',
        ) as run:
            with self.assertRaises(CommandError):
                call_command('run_verdicts', limit=-1, stdout=StringIO())
        run.assert_not_called()
