"""Перенос старых настроек провайдера в реестр профилей."""

from apps.decision.models import AdvisorCredential, LLMProviderProfile

_PROVIDER_KINDS = {
    'openai': 'openai_compat',
    'google': 'google',
    'anthropic': 'anthropic',
}

_KIND_NAMES = dict(LLMProviderProfile.KIND_CHOICES)


def seed_profile_from_settings():
    """Создать профиль из старых настроек, если реестр ещё пуст.

    Профиль без ключа создаётся, но не активируется: иначе система
    решит, что провайдер настроен, и вердикты начнут падать.
    """
    from apps.accounts.models import SystemGlobalSettings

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
    existing = LLMProviderProfile.objects.filter(
        kind=kind, default_model=model,
    ).first()
    if existing is not None:
        return existing

    key = (AdvisorCredential.get_key() or '').strip()
    profile = LLMProviderProfile.objects.create(
        name=_KIND_NAMES[kind],
        kind=kind,
        base_url='',
        api_key=key,
        default_model=model,
    )
    if key:
        settings.active_llm_profile = profile
        settings.save(update_fields=['active_llm_profile', 'updated_at'])
    return profile
