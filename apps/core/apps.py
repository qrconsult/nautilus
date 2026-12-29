from django.apps import AppConfig
from django.conf import settings
from django.db.backends.signals import connection_created

_DEFAULT_BUSY_TIMEOUT_SEC = 30


def _busy_timeout_ms() -> int:
    """Ожидание блокировки в мс, взятое из DATABASES['default']['OPTIONS']['timeout'].

    Раньше здесь стояло жёсткое 5000 мс, хотя в settings заявлено 30 с —
    подключение ждало блокировку в 6 раз меньше ожидаемого, и сбор данных
    падал с 'database is locked' вместо того, чтобы дождаться освобождения.
    """
    try:
        timeout = settings.DATABASES['default'].get('OPTIONS', {}).get(
            'timeout', _DEFAULT_BUSY_TIMEOUT_SEC,
        )
        return max(1000, int(float(timeout) * 1000))
    except Exception:
        return _DEFAULT_BUSY_TIMEOUT_SEC * 1000


def configure_sqlite(sender, connection, **kwargs):
    """
    PRAGMA-настройки SQLite на каждое новое подключение:
    - journal_mode=WAL — реальный режим Write-Ahead Logging (параллельное чтение при записи);
    - busy_timeout — ожидание блокировки вместо мгновенного 'database is locked'
      (значение берётся из settings, чтобы не расходиться с OPTIONS.timeout);
    - synchronous=NORMAL — баланс скорости и надежности в WAL-режиме.
    """
    if connection.vendor != 'sqlite':
        return
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute(f'PRAGMA busy_timeout={_busy_timeout_ms()};')
        cursor.execute('PRAGMA synchronous=NORMAL;')
        cursor.execute('PRAGMA recursive_triggers=ON;')


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'

    def ready(self):
        connection_created.connect(configure_sqlite, dispatch_uid='apps.core.configure_sqlite')
