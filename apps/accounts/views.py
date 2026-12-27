from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.shortcuts import redirect, render
from django.urls import reverse

from .models import SystemGlobalSettings, UserTradingProfile
from .services import (
    update_account_deposit_and_risk,
    update_exchange_credentials,
    update_telegram_settings,
)


def effective_mode(user) -> str:
    """Действующий режим торговли пользователя (для UI и гейтов)."""
    profile = getattr(user, 'profile', None)
    if profile is None:
        profile = UserTradingProfile.objects.filter(user=user).first()
    return profile.trading_mode if profile else 'PAPER'


def can_switch_trading_mode(user) -> bool:
    if user.is_staff:
        return True
    if not getattr(settings, 'SINGLE_ADMIN_MODE', False):
        return False
    return user.id == User.objects.order_by('id').values_list('id', flat=True).first()


def login_view(request):
    """Авторизация в системе."""
    if request.user.is_authenticated:
        return redirect('home')

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "").strip()

        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            profile, _ = UserTradingProfile.objects.get_or_create(user=user)
            if not profile.has_completed_onboarding:
                return redirect('onboarding')
            return redirect('home')
        messages.error(request, "Неверное имя пользователя или пароль.")

    return render(request, 'login.html')


def logout_view(request):
    """Выход из системы."""
    logout(request)
    return redirect('login')


@login_required
def onboarding_view(request):
    """Инструктаж и первичная настройка при первом входе."""
    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    global_settings = SystemGlobalSettings.get_settings()
    can_switch = can_switch_trading_mode(request.user)

    if request.method == "POST":
        trading_mode = request.POST.get("trading_mode", "PAPER")
        if trading_mode not in {'PAPER', 'LIVE'}:
            trading_mode = 'PAPER'
        if trading_mode == 'LIVE' and not global_settings.allow_live_trading:
            trading_mode = 'PAPER'
        if trading_mode == 'LIVE' and not can_switch:
            trading_mode = profile.trading_mode or 'PAPER'
        override_ai = request.POST.get("override_ai") == "on"

        profile.trading_mode = trading_mode
        profile.override_global_ai = override_ai
        if override_ai:
            profile.custom_llm_provider = request.POST.get("custom_llm_provider", "google")
            profile.custom_model_name = request.POST.get("custom_model_name", "").strip()
            profile.custom_api_key = request.POST.get("custom_api_key", "").strip()
            profile.custom_prompt = request.POST.get("custom_prompt", "").strip()

        profile.has_completed_onboarding = True
        profile.save()

        messages.success(request, "🎉 Первичная настройка завершена! Добро пожаловать в торговый терминал.")
        return redirect('home')

    context = {
        'profile': profile,
        'can_switch_mode': can_switch,
        'global_settings': global_settings,
        'providers': SystemGlobalSettings.PROVIDER_CHOICES,
    }
    return render(request, 'onboarding.html', context)


@login_required
def user_settings_view(request):
    """Настройки профиля, депозита/риска, API-ключей счёта, Telegram и ИИ."""
    from apps.decision.telegram import TelegramNotifier
    from apps.execution.terminal_api import _resolve_user_account
    from apps.risk.services import RiskManager

    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    global_settings = SystemGlobalSettings.get_settings()
    accounts, account = _resolve_user_account(
        request.user, request.POST.get('account_id') or request.GET.get('account_id'),
    )
    risk_policy = RiskManager.get_active_policy()

    req_acc_id = request.POST.get('account_id') or request.GET.get('account_id')
    settings_url = (
        f"{reverse('user_settings')}?account_id={account.id}"
        if req_acc_id and account else reverse('user_settings')
    )

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "switch_trading_mode":
            if not can_switch_trading_mode(request.user):
                messages.error(request, "Смену режима торговли может выполнять только администратор.")
                return redirect(settings_url)
            new_mode = request.POST.get("trading_mode")
            if new_mode not in {'PAPER', 'LIVE'}:
                messages.error(request, "Недопустимый режим торговли.")
                return redirect(settings_url)
            if new_mode == 'LIVE' and not global_settings.allow_live_trading:
                messages.error(request, "LIVE-режим отключён в глобальных настройках.")
                return redirect(settings_url)
            profile.trading_mode = new_mode
            profile.save(update_fields=['trading_mode', 'updated_at'])
            mode_name = "Тестовый режим (Paper)" if new_mode == "PAPER" else "Живые деньги (LIVE)"
            messages.warning(request, f"Режим торговли переключен на: {mode_name}")
            return redirect(f"/?account_id={account.id}" if account else 'home')

        elif action == "update_account_risk":
            if account is None:
                messages.error(request, "Счёт не найден.")
                return redirect(settings_url)
            try:
                is_staff = bool(request.user.is_staff)
                update_account_deposit_and_risk(
                    account,
                    balance_raw=request.POST.get('balance_usdt'),
                    risk_pct_raw=request.POST.get('max_risk_per_trade_pct') if is_staff else None,
                    policy_updates={
                        'max_position_pct': request.POST.get('max_position_pct'),
                        'max_leverage': request.POST.get('max_leverage'),
                        'max_open_positions': request.POST.get('max_open_positions'),
                    } if is_staff else None,
                    can_edit_global_risk=is_staff,
                )
                messages.success(
                    request,
                    f"Параметры счёта {account.name} обновлены (баланс ${account.balance_usdt}).",
                )
            except (ValueError, PermissionError) as exc:
                messages.error(request, str(exc))
            return redirect(settings_url)

        elif action == "update_exchange_credentials":
            if account is None:
                messages.error(request, "Счёт не найден.")
                return redirect(settings_url)
            clear_keys = request.POST.get('clear_exchange_keys') == 'on'
            update_exchange_credentials(
                account,
                api_key=request.POST.get('api_key', ''),
                api_secret=request.POST.get('api_secret', ''),
                api_password=request.POST.get('api_password', ''),
                is_testnet=request.POST.get('is_testnet') == 'on',
                clear_keys=clear_keys,
                keep_existing_when_empty=True,
            )
            messages.success(
                request,
                f"API-ключи для счёта {account.name} {'очищены' if clear_keys else 'обновлены'}.",
            )
            return redirect(settings_url)

        elif action in ("update_telegram", "test_telegram"):
            if not request.user.is_staff:
                messages.error(request, "Настройка и тест Telegram доступны только администратору (staff).")
                return redirect(settings_url)
            if action == "update_telegram":
                update_telegram_settings(
                    global_settings,
                    raw_token=request.POST.get('telegram_bot_token', ''),
                    chat_id=request.POST.get('telegram_chat_id', ''),
                    enabled=request.POST.get('telegram_alerts_enabled') in ('on', 'true', '1'),
                    clear_token=request.POST.get('clear_telegram_token') == 'on',
                )
                messages.success(request, "Настройки Telegram-бота сохранены.")
            else:
                ok = TelegramNotifier.send_message(
                    "📡 <b>Nautilus — Настройки</b>\nТестовое сообщение доставлено успешно."
                )
                if ok:
                    messages.success(request, "Тестовое сообщение отправлено в Telegram.")
                else:
                    messages.warning(
                        request,
                        "Не удалось отправить сообщение в Telegram. Проверьте токен, Chat ID и галочку алертов.",
                    )
            return redirect(settings_url)

        elif action == "update_execution_mode":
            if not request.user.is_staff:
                messages.error(
                    request,
                    "Only staff can change the global execution mode and risk allocation.",
                )
                return redirect(settings_url)
            valid_modes = {choice[0] for choice in SystemGlobalSettings.EXECUTION_MODE_CHOICES}
            new_mode = request.POST.get("execution_mode", "EXPERT")
            if new_mode not in valid_modes:
                new_mode = "EXPERT"

            def pct(name, fallback):
                try:
                    value = Decimal(str(request.POST.get(name, fallback)))
                except (InvalidOperation, TypeError, ValueError):
                    value = Decimal(str(fallback))
                return max(Decimal('0'), min(Decimal('100'), value))

            def bounded_decimal(name, fallback, low, high):
                try:
                    value = Decimal(str(request.POST.get(name, fallback)))
                except (InvalidOperation, TypeError, ValueError):
                    value = Decimal(str(fallback))
                return max(Decimal(str(low)), min(Decimal(str(high)), value))

            def bounded_int(name, fallback, low, high):
                try:
                    value = int(request.POST.get(name, fallback))
                except (TypeError, ValueError):
                    value = int(fallback)
                return max(int(low), min(int(high), value))

            cash_buffer = pct('yolo_cash_buffer_pct', global_settings.yolo_cash_buffer_pct)
            max_gross = pct('yolo_max_gross_pct', global_settings.yolo_max_gross_pct)
            max_path = pct('yolo_max_path_pct', global_settings.yolo_max_path_pct)
            if cash_buffer + max_gross > 100:
                max_gross = max(Decimal('0'), Decimal('100') - cash_buffer)

            carry_enabled = request.POST.get('carry_execution_enabled') == 'on'
            carry_min_apr = bounded_decimal(
                'carry_min_net_apr_pct', global_settings.carry_min_net_apr_pct, 0, 1000,
            )
            carry_max_basis = bounded_decimal(
                'carry_max_basis_pct', global_settings.carry_max_basis_pct, 0, 5,
            )
            carry_margin_buffer = bounded_decimal(
                'carry_margin_buffer_pct', global_settings.carry_margin_buffer_pct, 0, 90,
            )
            carry_max_leverage = bounded_decimal(
                'carry_max_leverage', global_settings.carry_max_leverage, 1, 2,
            )
            carry_max_positions = bounded_int(
                'carry_max_positions', global_settings.carry_max_positions, 0, 5,
            )
            carry_max_age = bounded_int(
                'carry_max_price_age_minutes',
                global_settings.carry_max_price_age_minutes, 1, 1440,
            )

            global_settings.execution_mode = new_mode
            global_settings.yolo_cash_buffer_pct = cash_buffer
            global_settings.yolo_max_gross_pct = max_gross
            global_settings.yolo_max_path_pct = max_path
            global_settings.carry_execution_enabled = carry_enabled
            global_settings.carry_min_net_apr_pct = carry_min_apr
            global_settings.carry_max_basis_pct = carry_max_basis
            global_settings.carry_margin_buffer_pct = carry_margin_buffer
            global_settings.carry_max_leverage = carry_max_leverage
            global_settings.carry_max_positions = carry_max_positions
            global_settings.carry_max_price_age_minutes = carry_max_age
            global_settings.save(update_fields=[
                'execution_mode', 'yolo_cash_buffer_pct',
                'yolo_max_gross_pct', 'yolo_max_path_pct',
                'carry_execution_enabled', 'carry_min_net_apr_pct',
                'carry_max_basis_pct', 'carry_margin_buffer_pct',
                'carry_max_leverage', 'carry_max_positions',
                'carry_max_price_age_minutes',
            ])
            messages.success(
                request,
                f"Execution mode set to {new_mode}. "
                f"Cash buffer {cash_buffer}%, max gross {max_gross}%, max per path {max_path}%.",
            )
            return redirect(settings_url)

        elif action == "update_ai_profile":
            profile.override_global_ai = request.POST.get("override_global_ai") == "on"
            profile.custom_llm_provider = request.POST.get("custom_llm_provider", "google")
            profile.custom_model_name = request.POST.get("custom_model_name", "").strip()
            new_api_key = request.POST.get("custom_api_key", "").strip()
            if request.POST.get("clear_custom_api_key") == "on":
                profile.custom_api_key = ""
            elif new_api_key:
                profile.custom_api_key = new_api_key
            profile.custom_prompt = request.POST.get("custom_prompt", "").strip()
            profile.save()
            messages.success(request, "Индивидуальные настройки ИИ успешно сохранены!")
            return redirect(settings_url)

    context = {
        'nav_active': 'settings',
        'accounts': accounts,
        'account': account,
        'profile': profile,
        'risk_policy': risk_policy,
        'effective_mode': effective_mode(request.user),
        'can_switch_mode': can_switch_trading_mode(request.user),
        'has_custom_api_key': bool(profile.custom_api_key),
        'has_exchange_keys': bool(account and account.api_key),
        'has_tg_token': bool(global_settings.telegram_bot_token),
        'global_settings': global_settings,
        'providers': SystemGlobalSettings.PROVIDER_CHOICES,
        'execution_modes': SystemGlobalSettings.EXECUTION_MODE_CHOICES,
    }
    return render(request, 'user_settings.html', context)
