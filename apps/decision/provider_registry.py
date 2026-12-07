"""Перенос старых настроек провайдера в реестр профилей."""

# Импорт нужен только для аннотации возврата: сама работа идёт с моделями,
# которые передаёт вызывающая сторона (миграция — исторические).
from apps.decision.models import LLMProviderProfile

CLI_PROVIDER_BINARIES: dict[str, str] = {
    'opencode_cli': 'opencode',
    'hermes_cli': 'hermes',
    'agy_cli': 'agy',
}
CLI_PROVIDER_KINDS: tuple[str, ...] = tuple(CLI_PROVIDER_BINARIES.keys())


def is_cli_provider_kind(kind: str) -> bool:
    """True, если тип провайдера использует локальный CLI без API-ключа."""
    return str(kind or '').strip() in CLI_PROVIDER_BINARIES


def cli_binary_for_kind(kind: str) -> str:
    """Имя исполняемого файла CLI для типа провайдера (или пустая строка)."""
    return CLI_PROVIDER_BINARIES.get(str(kind or '').strip(), '')


_PROVIDER_KINDS = {
    'openai': 'openai_compat',
    'google': 'google',
    'anthropic': 'anthropic',
}


def _resolve_models(models):
    """Вернуть тройку моделей и признак «настоящие, а не исторические».

    Миграция передаёт `apps` реестра, чтобы читать схему своего места в
    графе, а не текущую. Обычный вызов работает с настоящими моделями.
    """
    if models is None:
        from apps.accounts.models import SystemGlobalSettings
        from apps.decision.models import AdvisorCredential

        return SystemGlobalSettings, AdvisorCredential, LLMProviderProfile, True
    return (
        models.get_model('accounts', 'SystemGlobalSettings'),
        models.get_model('decision', 'AdvisorCredential'),
        models.get_model('decision', 'LLMProviderProfile'),
        False,
    )


def _read_legacy_key(credential_model, is_real):
    """Прочитать старый ключ провайдера; на нечитаемом секрете вернуть пусто.

    Перехват намеренно широкий: при смене FERNET_KEY/SECRET_KEY расшифровка
    бросает InvalidToken, и миграция упала бы так же при каждом повторе,
    заблокировав все остальные миграции. Нечитаемый ключ не должен мешать
    переносу профиля: профиль просто останется неактивированным. Сам секрет
    не логируется и в текст ошибки не попадает.
    """
    try:
        if is_real:
            return (credential_model.get_key() or '').strip()
        row = credential_model.objects.first()
        value = row.api_key if row is not None else ''
        return (value or '').strip()
    except Exception:
        return ''


def clear_active_profile(profile) -> bool:
    """Отключённый профиль не должен остаться системным.

    Иначе советник продолжал бы брать ключ из профиля, который считают
    удалённым: `get_config` смотрит только на FK, без признака `is_active`.
    Возвращает True, если FK действительно был снят.
    """
    from apps.accounts.models import SystemGlobalSettings

    settings_obj = SystemGlobalSettings.get_settings()
    if settings_obj.active_llm_profile_id == profile.pk:
        settings_obj.active_llm_profile = None
        settings_obj.save(update_fields=['active_llm_profile'])
        return True
    return False


def seed_profile_from_settings(models=None) -> LLMProviderProfile | None:
    """Создать профиль из старых настроек, если реестр ещё пуст.

    Профиль без ключа создаётся, но не активируется: иначе система
    решит, что провайдер настроен, и вердикты начнут падать.
    """
    SystemGlobalSettings, Credential, Profile, is_real = _resolve_models(models)

    settings = SystemGlobalSettings.objects.first()
    if settings is None:
        return None
    if settings.active_llm_profile_id:
        return None

    provider = str(settings.default_llm_provider or '').strip().lower()
    kind = _PROVIDER_KINDS.get(provider)
    if kind is None:
        return None

    model = str(settings.default_model_name or '').strip()
    existing = Profile.objects.filter(kind=kind, default_model=model).first()
    if existing is not None:
        return existing

    key = _read_legacy_key(Credential, is_real)
    profile = Profile.objects.create(
        name=dict(Profile.KIND_CHOICES)[kind],
        kind=kind,
        base_url='',
        api_key=key,
        default_model=model,
    )
    if key:
        settings.active_llm_profile = profile
        settings.save(update_fields=['active_llm_profile', 'updated_at'])
    return profile
