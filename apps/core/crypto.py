import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

_prefix = 'enc:v1:'


def _get_fernet() -> Fernet:
    """
    Ключ шифрования берется из FERNET_KEY (env/settings). Если ключ не задан —
    детерминированно выводится из SECRET_KEY (для локальной разработки).
    Внимание: смена SECRET_KEY при отсутствии FERNET_KEY делает старые секреты
    нечитаемыми — в продакшене FERNET_KEY обязателен.
    """
    raw_key = getattr(settings, 'FIELD_ENCRYPTION_KEY', '') or os.getenv('FERNET_KEY', '')
    if raw_key:
        key = raw_key.encode() if isinstance(raw_key, str) else raw_key
        return Fernet(key)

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
