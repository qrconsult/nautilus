from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.services import update_account_deposit_and_risk
from apps.exchanges.models import ExchangeAccount

from .models import SystemGlobalSettings, UserTradingProfile


class TradingModeGateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='mode-user', password='x')
        self.client.force_login(self.user)
        UserTradingProfile.objects.create(user=self.user, trading_mode='PAPER')

    @override_settings(SINGLE_ADMIN_MODE=False)
    def test_switch_requires_staff(self):
        resp = self.client.post(reverse('user_settings'), {
            'action': 'switch_trading_mode', 'trading_mode': 'LIVE',
        })
        self.assertEqual(resp.status_code, 302)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.trading_mode, 'PAPER')

    @override_settings(SINGLE_ADMIN_MODE=True)
    def test_single_admin_can_switch_with_explicit_opt_in(self):
        settings = SystemGlobalSettings.get_settings()
        settings.allow_live_trading = True
        settings.save(update_fields=['allow_live_trading'])
        resp = self.client.post(reverse('user_settings'), {
            'action': 'switch_trading_mode', 'trading_mode': 'LIVE',
        })
        self.assertEqual(resp.status_code, 302)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.trading_mode, 'LIVE')


class LiveBalanceSettingsTests(TestCase):
    def test_live_exchange_balance_cannot_be_edited_manually(self):
        user = User.objects.create_user(username='live-balance-user', password='x')
        account = ExchangeAccount.objects.create(
            user=user, name='Live account', exchange_id='bybit',
            api_key='key', api_secret='secret', is_testnet=False,
            balance_usdt=Decimal('500'),
        )

        with self.assertRaisesRegex(ValueError, 'баланс LIVE-аккаунта'):
            update_account_deposit_and_risk(account, balance_raw='900')
        account.refresh_from_db()
        self.assertEqual(account.balance_usdt, Decimal('500'))


class AllowLiveTradingDefaultTests(TestCase):
    def test_new_settings_forbid_live_trading_by_default(self):
        settings = SystemGlobalSettings.get_settings()
        self.assertFalse(settings.allow_live_trading)


class ExecutionModeSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='settings-user', password='x', is_staff=True,
        )
        self.client.force_login(self.user)
        self.settings = SystemGlobalSettings.get_settings()

    def test_settings_page_renders_execution_mode_form(self):
        response = self.client.get(reverse('user_settings'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'update_execution_mode')
        self.assertContains(response, 'yolo_cash_buffer_pct')
        self.assertContains(response, 'carry_execution_enabled')
        self.assertContains(response, 'carry_max_basis_pct')

    def test_yolo_settings_are_validated_and_saved(self):
        response = self.client.post(reverse('user_settings'), {
            'action': 'update_execution_mode',
            'execution_mode': 'YOLO',
            'yolo_cash_buffer_pct': '25',
            'yolo_max_gross_pct': '80',
            'yolo_max_path_pct': '40',
        })
        self.assertRedirects(response, reverse('user_settings'))
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.execution_mode, 'YOLO')
        self.assertEqual(self.settings.yolo_cash_buffer_pct, Decimal('25'))
        # cash + gross may not exceed 100, so gross is clamped to 75.
        self.assertEqual(self.settings.yolo_max_gross_pct, Decimal('75'))
        self.assertEqual(self.settings.yolo_max_path_pct, Decimal('40'))

    def test_carry_settings_are_validated_and_saved(self):
        response = self.client.post(reverse('user_settings'), {
            'action': 'update_execution_mode',
            'execution_mode': 'YOLO',
            'yolo_cash_buffer_pct': '30',
            'yolo_max_gross_pct': '70',
            'yolo_max_path_pct': '35',
            'carry_execution_enabled': 'on',
            'carry_min_net_apr_pct': '5',
            'carry_max_basis_pct': '99',
            'carry_margin_buffer_pct': '30',
            'carry_max_leverage': '9',
            'carry_max_positions': '2',
            'carry_max_price_age_minutes': '30',
        })
        self.assertRedirects(response, reverse('user_settings'))
        self.settings.refresh_from_db()
        self.assertTrue(self.settings.carry_execution_enabled)
        self.assertEqual(self.settings.carry_min_net_apr_pct, Decimal('5'))
        self.assertEqual(self.settings.carry_max_basis_pct, Decimal('5'))
        self.assertEqual(self.settings.carry_max_leverage, Decimal('2'))
        self.assertEqual(self.settings.carry_margin_buffer_pct, Decimal('30'))
        self.assertEqual(self.settings.carry_max_positions, 2)
        self.assertEqual(self.settings.carry_max_price_age_minutes, 30)

    def test_non_staff_cannot_change_global_mode(self):
        self.user.is_staff = False
        self.user.save(update_fields=['is_staff'])
        self.client.post(reverse('user_settings'), {
            'action': 'update_execution_mode',
            'execution_mode': 'YOLO',
        })
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.execution_mode, 'EXPERT')

    def test_invalid_mode_falls_back_to_expert(self):
        self.client.post(reverse('user_settings'), {
            'action': 'update_execution_mode',
            'execution_mode': 'NOT_A_MODE',
            'yolo_cash_buffer_pct': 'abc',
            'yolo_max_gross_pct': '70',
            'yolo_max_path_pct': '35',
        })
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.execution_mode, 'EXPERT')
