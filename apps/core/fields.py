from django.db import models

from apps.core.crypto import decrypt_value, encrypt_value, is_encrypted


class EncryptedCharField(models.CharField):
    """
    CharField с прозрачным шифрованием значения в БД (Fernet).
    В коде и шаблонах значение всегда доступно в открытом виде;
    в базе хранится токен с префиксом enc:v1:.
    """

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value in (None, ''):
            return value
        return value if is_encrypted(value) else encrypt_value(value)

    def from_db_value(self, value, expression, connection):
        if value in (None, ''):
            return value
        if not is_encrypted(value):
            return value  # legacy plaintext — вернём как есть
        return decrypt_value(value)

    def to_python(self, value):
        # Значение уже расшифровано в from_db_value; повторная расшифровка не нужна.
        return value
