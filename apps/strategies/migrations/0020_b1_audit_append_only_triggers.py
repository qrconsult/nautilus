"""B1-5: append-only гарантия журнала lifecycle на уровне БД.

Триггеры запрещают UPDATE/DELETE записей StrategyLifecycleEvent даже при
прямом доступе к таблице в обход Django ORM. Откат миграции снимает триггеры,
не удаляя накопленную историю.
"""

from django.db import migrations


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS b1_audit_no_update '
        'BEFORE UPDATE ON "strategies_strategylifecycleevent" '
        'BEGIN SELECT RAISE(ABORT, \'StrategyLifecycleEvent is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS b1_audit_no_delete '
        'BEFORE DELETE ON "strategies_strategylifecycleevent" '
        'BEGIN SELECT RAISE(ABORT, \'StrategyLifecycleEvent is append-only\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS b1_audit_no_update;',
    'DROP TRIGGER IF EXISTS b1_audit_no_delete;',
]

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION b1_audit_append_only() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    RAISE EXCEPTION \'StrategyLifecycleEvent is append-only\';\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE TRIGGER b1_audit_no_update '
        'BEFORE UPDATE OR DELETE ON strategies_strategylifecycleevent '
        'FOR EACH ROW EXECUTE FUNCTION b1_audit_append_only();'
    ),
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS b1_audit_no_update ON strategies_strategylifecycleevent;',
    'DROP FUNCTION IF EXISTS b1_audit_append_only();',
]


def apply_append_only_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = []
    if vendor == 'sqlite':
        statements = SQLITE_FORWARD
    elif vendor == 'postgresql':
        statements = POSTGRES_FORWARD
    for statement in statements:
        schema_editor.execute(statement)


def drop_append_only_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = []
    if vendor == 'sqlite':
        statements = SQLITE_REVERSE
    elif vendor == 'postgresql':
        statements = POSTGRES_REVERSE
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [
        ('strategies', '0019_b1_lifecycle_audit'),
    ]

    operations = [
        migrations.RunPython(apply_append_only_triggers, drop_append_only_triggers),
    ]
