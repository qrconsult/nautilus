"""Shared validated helpers for account deposits, risk policy, credentials, and IDs."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import transaction

from apps.risk.services import RiskManager


def safe_int(value) -> int | None:
    """Safely parse a scalar integer ID; return None on invalid types or text."""
    if value is None or isinstance(value, (bool, list, dict, tuple, set)):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_decimal_input(raw, field_label: str) -> Decimal:
    """Parse human-entered decimal (accepting comma separator) or raise ValueError."""
    if raw is None or isinstance(raw, (bool, list, dict, tuple, set)):
        raise ValueError(f"Некорректное числовое значение поля {field_label}.")
    text = str(raw).strip().replace(',', '.')
    if not text:
        raise ValueError(f"Укажите значение для {field_label}.")
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Некорректное число для {field_label}.") from exc


@transaction.atomic
def update_account_deposit_and_risk(
    account,
    *,
    balance_raw=None,
    risk_pct_raw=None,
    policy_updates: dict | None = None,
    can_edit_global_risk: bool = True,
):
    """Validate and apply deposit & RiskSettings changes atomically for settings/signals/terminal."""
    updated: list[str] = []
    policy = RiskManager.get_active_policy()

    if balance_raw not in (None, ''):
        if account.api_key and not account.is_testnet:
            raise ValueError(
                "Нельзя вручную менять баланс LIVE-аккаунта; "
                "баланс должен поступать из биржи и reconciliation."
            )
        deposit = parse_decimal_input(balance_raw, 'баланса счёта')
        if deposit <= 0:
            raise ValueError("Депозит счёта должен быть больше 0.")
        account.balance_usdt = deposit.quantize(Decimal('0.01'))
        account.save(update_fields=['balance_usdt'])
        updated.append('balance_usdt')

    policy_fields: list[str] = []
    if risk_pct_raw not in (None, ''):
        if not can_edit_global_risk:
            raise PermissionError("Изменение глобального риска доступно только администратору (staff).")
        risk_pct = parse_decimal_input(risk_pct_raw, 'риска на сделку')
        if risk_pct < Decimal('0.1') or risk_pct > Decimal('10.0'):
            raise ValueError("Риск на сделку должен быть в диапазоне от 0.1% до 10.0%.")
        policy.max_risk_per_trade_pct = risk_pct.quantize(Decimal('0.01'))
        policy_fields.append('max_risk_per_trade_pct')
        updated.append('max_risk_per_trade_pct')

    if policy_updates:
        if not can_edit_global_risk:
            raise PermissionError("Изменение параметров политики риска доступно только администратору (staff).")
        if 'max_position_pct' in policy_updates and policy_updates['max_position_pct'] not in (None, ''):
            val = parse_decimal_input(policy_updates['max_position_pct'], 'макс. размера позиции (%)')
            if val < Decimal('1') or val > Decimal('100'):
                raise ValueError("Макс. размер позиции должен быть от 1% до 100%.")
            policy.max_position_pct = val.quantize(Decimal('0.01'))
            policy_fields.append('max_position_pct')
        if 'max_leverage' in policy_updates and policy_updates['max_leverage'] not in (None, ''):
            lev = safe_int(policy_updates['max_leverage'])
            if lev is None or lev < 1 or lev > 50:
                raise ValueError("Макс. плечо должно быть целым числом от 1 до 50.")
            policy.max_leverage = lev
            policy_fields.append('max_leverage')
        if 'max_open_positions' in policy_updates and policy_updates['max_open_positions'] not in (None, ''):
            pos_lim = safe_int(policy_updates['max_open_positions'])
            if pos_lim is None or pos_lim < 1 or pos_lim > 30:
                raise ValueError("Макс. открытых позиций должно быть целым числом от 1 до 30.")
            policy.max_open_positions = pos_lim
            policy_fields.append('max_open_positions')

    if policy_fields:
        policy.save(update_fields=list(dict.fromkeys(policy_fields)))

    return account, policy, updated


def update_exchange_credentials(
    account,
    *,
    api_key: str = '',
    api_secret: str = '',
    api_password: str = '',
    is_testnet: bool = False,
    clear_keys: bool = False,
    keep_existing_when_empty: bool = False,
) -> list[str]:
    """Persist ExchangeAccount API credentials safely without accidental wipes."""
    changed: list[str] = ['is_testnet']
    account.is_testnet = bool(is_testnet)
    if clear_keys:
        account.api_key = ''
        account.api_secret = ''
        account.api_password = ''
        changed.extend(['api_key', 'api_secret', 'api_password'])
    else:
        if api_key or not keep_existing_when_empty:
            account.api_key = api_key.strip()
            changed.append('api_key')
        if api_secret or not keep_existing_when_empty:
            account.api_secret = api_secret.strip()
            changed.append('api_secret')
        if api_password or not keep_existing_when_empty:
            account.api_password = api_password.strip()
            changed.append('api_password')
    account.save(update_fields=list(dict.fromkeys(changed)))
    return changed


def update_telegram_settings(
    global_settings,
    *,
    raw_token: str = '',
    chat_id: str = '',
    enabled: bool = False,
    clear_token: bool = False,
) -> list[str]:
    """Update SystemGlobalSettings Telegram configuration cleanly."""
    update_fields = ['telegram_chat_id', 'telegram_alerts_enabled']
    global_settings.telegram_chat_id = str(chat_id or '').strip()
    global_settings.telegram_alerts_enabled = bool(enabled)
    if clear_token:
        global_settings.telegram_bot_token = ''
        update_fields.append('telegram_bot_token')
    elif str(raw_token or '').strip():
        global_settings.telegram_bot_token = str(raw_token).strip()
        update_fields.append('telegram_bot_token')
    global_settings.save(update_fields=update_fields)
    return update_fields
