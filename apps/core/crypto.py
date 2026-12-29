import base64
import hashlib
import logging
import os
import sys

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_prefix = 'enc:v1:'


def _local_dev_mode() -> bool:
    """
    Явный локальный/тестовый режим (H-05).

    Источник истины — settings.LOCAL_DEV_MODE (NAUTILUS_LOCAL_DEV=1 или
    тестовый запуск: 'test' in sys.argv / pytest in sys.modules). Если
    settings-модуль маркер не знает (legacy/minimal settings), прежнее
    поведение сохраняется только для тестовых запусков.
    """
    marker = getattr(settings, 'LOCAL_DEV_MODE', None)
    if marker is None:
        marker = 'test' in sys.argv or 'pytest' in sys.modules
    return bool(marker)


def _get_fernet() -> Fernet:
    """
    Ключ шифрования берется из FERNET_KEY (env/settings).

    Вне явного локального/тестового режима детерминированный вывод ключа
    из SECRET_KEY запрещен: при отсутствии FERNET_KEY выбрасывается
    RuntimeError, продакшен-ключ никогда не выводится из SECRET_KEY (H-05).
    В локальном/тестовом режиме fallback сохранен, чтобы текущие тесты и
    legacy локальные данные продолжали работать.
    """
    raw_key = getattr(settings, 'FIELD_ENCRYPTION_KEY', '') or os.getenv('FERNET_KEY', '')
    if raw_key:
        key = raw_key.encode() if isinstance(raw_key, str) else raw_key
        return Fernet(key)

    if not _local_dev_mode():
        raise RuntimeError(
            'FERNET_KEY/FIELD_ENCRYPTION_KEY is not configured outside local/test mode; '
            'refusing to derive a production encryption key from SECRET_KEY. '
            'Set NAUTILUS_LOCAL_DEV=1 only for explicit local development.'
        )

    digest = hashlib.sha256(settings.SECRET_KEY.encode('utf-8')).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def encrypt_value(value: str) -> str:
    """Шифрует строку. Пустые значения остаются пустыми (без крипто-мусора в БД)."""
    if value is None or value == '':
        return value
    if is_encrypted(value):
        return value
    token = _get_fernet().encrypt(str(value).encode('utf-8')).decode('utf-8')
    return _prefix + token


def decrypt_value(value: str) -> str:
    """
    Расшифровывает строку. Нераспознанные (legacy plaintext) значения
    возвращаются как есть — это позволяет мигрировать старые записи бесшовно.
    """
    if value is None or value == '':
        return value
    if not is_encrypted(value):
        return value
    token = value[len(_prefix):]
    try:
        return _get_fernet().decrypt(token.encode('utf-8')).decode('utf-8')
    except (InvalidToken, ValueError) as e:
        logger.error(f"Не удалось расшифровать секрет (ключ шифрования мог измениться): {e}")
        raise


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(_prefix)
