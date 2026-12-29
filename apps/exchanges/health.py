import logging
from datetime import timedelta, timezone as dt_timezone

from django.utils import timezone

from apps.execution.models import Position
from apps.market_data.derivatives_admission import load_admitted_derivatives

logger = logging.getLogger(__name__)


class ExchangeHealth:
    """Быстрый срез состояния аккаунта без сетевых вызовов."""

    @classmethod
    def summary(cls, account) -> dict:
        now = timezone.now()
        now_utc = now.astimezone(dt_timezone.utc)
        pairs = account.pairs.all()
        active_pairs = pairs.filter(is_active=True).count()
        open_positions = Position.objects.filter(account=account, status='OPEN').count()
        last_event_ts = None
        for p in pairs[:50]:
            try:
                d_res = load_admitted_derivatives(
                    p, evaluation_time=now_utc, lookback=5, max_age_minutes=120.0,
                )
            except Exception:
                continue
            if d_res.trusted and d_res.last_event_timestamp is not None:
                if last_event_ts is None or d_res.last_event_timestamp > last_event_ts:
                    last_event_ts = d_res.last_event_timestamp
        data_age_minutes = None
        if last_event_ts is not None:
            data_age_minutes = max(0.0, (now_utc - last_event_ts).total_seconds() / 60.0)

        checks = []
        if account.api_key and account.api_secret:
            checks.append({'label': 'API-ключи', 'status': 'OK', 'message': 'ключи заданы и зашифрованы'})
        elif account.is_testnet:
            checks.append({'label': 'API-ключи', 'status': 'WARN', 'message': 'нет ключей — только публичные данные/Paper'})
        else:
            checks.append({'label': 'API-ключи', 'status': 'ERROR', 'message': 'для LIVE нужны ключи'})

        if active_pairs > 0:
            checks.append({'label': 'Торговые пары', 'status': 'OK', 'message': f'{active_pairs} активных'})
        else:
            checks.append({'label': 'Торговые пары', 'status': 'WARN', 'message': 'нет активных пар'})

        if data_age_minutes is None:
            checks.append({'label': 'Данные', 'status': 'ERROR', 'message': 'метрик ещё нет'})
        elif data_age_minutes > 120:
            checks.append({'label': 'Данные', 'status': 'ERROR', 'message': f'устарели на {data_age_minutes:.0f} мин'})
        elif data_age_minutes > 30:
            checks.append({'label': 'Данные', 'status': 'WARN', 'message': f'{data_age_minutes:.0f} мин назад'})
        else:
            checks.append({'label': 'Данные', 'status': 'OK', 'message': f'{data_age_minutes:.0f} мин назад'})

        if account.is_testnet:
            checks.append({'label': 'Режим', 'status': 'OK', 'message': 'DEMO/Testnet — реальные деньги не рискуют'})
        else:
            checks.append({'label': 'Режим', 'status': 'WARN', 'message': 'LIVE — реальные деньги'})

        statuses = [c['status'] for c in checks]
        overall = 'ERROR' if 'ERROR' in statuses else ('WARN' if 'WARN' in statuses else 'OK')
        return {
            'account': account,
            'checks': checks,
            'status': overall,
            'active_pairs': active_pairs,
            'total_pairs': pairs.count(),
            'open_positions': open_positions,
            'data_age_minutes': round(data_age_minutes, 1) if data_age_minutes is not None else None,
            'last_metric_at': last_event_ts,
        }

    @classmethod
    def check_api(cls, account) -> dict:
        """Проверка публичного и, если разрешено, приватного API. Только чтение."""
        from apps.execution.exchange_gateway import ExchangeGateway, real_trading_allowed
        from apps.market_data.services import CryptoCollector

        result = {'ok': False, 'public': 'ERROR', 'private': 'SKIP', 'messages': []}
        try:
            collector = CryptoCollector(account.exchange_id, account)
            markets = collector.fetch_markets(limit=1)
            if markets:
                result['public'] = 'OK'
                result['messages'].append(f'Публичный API: OK ({markets[0]["symbol"]})')
            else:
                result['messages'].append('Публичный API: пустой список рынков')
        except Exception as e:
            result['messages'].append(f'Публичный API: ошибка — {e}')

        if not account.api_key or not account.api_secret:
            result['private'] = 'SKIP'
            result['messages'].append('Приватный API: ключи не заданы')
        elif not account.is_testnet and not real_trading_allowed():
            result['private'] = 'BLOCKED'
            result['messages'].append('Приватный API: LIVE-проверка заблокирована (LIVE_TRADING_CONFIRM != YES)')
        else:
            try:
                gateway = ExchangeGateway(account)
                balance = gateway.fetch_balance_usdt()
                if balance is None:
                    result['private'] = 'WARN'
                    result['messages'].append('Приватный API: баланс USDT не получен')
                else:
                    result['private'] = 'OK'
                    result['messages'].append(f'Приватный API: OK, баланс USDT ≈ {balance}')
            except Exception as e:
                result['private'] = 'ERROR'
                result['messages'].append(f'Приватный API: ошибка — {e}')

        result['ok'] = result['public'] == 'OK' and result['private'] in ('OK', 'SKIP', 'BLOCKED')
        return result
