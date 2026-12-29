"""DB-level immutability of sealed BacktestResult evidence rows (OOS-03/OOS-07)."""
from django.db import migrations


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS oos_backtestresult_sealed_no_update '
        'BEFORE UPDATE ON strategies_backtestresult '
        'WHEN OLD.sealed_at IS NOT NULL '
        'BEGIN SELECT RAISE(ABORT, \'Sealed BacktestResult evidence is immutable\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_backtestresult_sealed_no_delete '
        'BEFORE DELETE ON strategies_backtestresult '
        'WHEN OLD.sealed_at IS NOT NULL '
        'BEGIN SELECT RAISE(ABORT, \'Sealed BacktestResult evidence is immutable\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_update;',
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_delete;',
]

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION oos_backtestresult_sealed_immutable() '
        'RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF OLD.sealed_at IS NOT NULL THEN\n'
        '        RAISE EXCEPTION \'Sealed BacktestResult evidence is immutable\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_update_delete '
        'ON strategies_backtestresult;'
    ),
    (
        'CREATE TRIGGER oos_backtestresult_sealed_no_update_delete '
        'BEFORE UPDATE OR DELETE ON strategies_backtestresult '
        'FOR EACH ROW EXECUTE FUNCTION oos_backtestresult_sealed_immutable();'
    ),
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_update_delete '
    'ON strategies_backtestresult;',
    'DROP FUNCTION IF EXISTS oos_backtestresult_sealed_immutable();',
]


def apply_sealed_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == 'sqlite':
        statements = SQLITE_FORWARD
    elif vendor == 'postgresql':
        statements = POSTGRES_FORWARD
    else:
        statements = []
    for statement in statements:
        schema_editor.execute(statement)


def drop_sealed_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == 'sqlite':
        statements = SQLITE_REVERSE
    elif vendor == 'postgresql':
        statements = POSTGRES_REVERSE
    else:
        statements = []
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0031_observation_db_append_only_triggers'),
    ]

    operations = [
        migrations.RunPython(apply_sealed_guards, drop_sealed_guards),
    ]
