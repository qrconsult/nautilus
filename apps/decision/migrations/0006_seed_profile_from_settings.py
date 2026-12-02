"""Перенос старых настроек провайдера в реестр профилей.

Профиль создаётся, только если действующий профиль ещё не задан и такого же
профиля (вид и модель) нет в реестре: повторный запуск не плодит дубликаты и
не перетирает выбор администратора.
"""

from django.db import migrations


def seed(apps, schema_editor):
    from apps.decision.provider_registry import seed_profile_from_settings

    # Исторические модели: миграция читает схему своего места в графе,
    # а не текущую.
    seed_profile_from_settings(apps)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0025_active_llm_profile'),
        ('decision', '0005_llmproviderprofile'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
