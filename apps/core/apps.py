from django.apps import AppConfig
from django.db.backends.signals import connection_created


def configure_sqlite(sender, connection, **kwargs):
    """
    PRAGMA-настройки SQLite на каждое новое подключение:
    - journal_mode=WAL — реальный режим Write-Ahead Logging (параллельное чтение при записи);
    - busy_timeout=5000 — ожидание блокировки вместо мгновенного 'database is locked';
    - synchronous=NORMAL — баланс скорости и надежности в WAL-режиме.
    """
    if connection.vendor != 'sqlite':
        return
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute('PRAGMA busy_timeout=5000;')
        cursor.execute('PRAGMA synchronous=NORMAL;')


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'

    def ready(self):
        connection_created.connect(configure_sqlite, dispatch_uid='apps.core.configure_sqlite')
