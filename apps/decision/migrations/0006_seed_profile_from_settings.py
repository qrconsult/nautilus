"""Перенос старых настроек провайдера в реестр профилей.

Профиль создаётся только при пустом реестре: повторный запуск не плодит
дубликаты и не перетирает выбор администратора.
"""

from django.db import migrations


def seed(apps, schema_editor):
    from apps.decision.provider_registry import seed_profile_from_settings

    seed_profile_from_settings()


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0025_active_llm_profile'),
        ('decision', '0005_llmproviderprofile'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
