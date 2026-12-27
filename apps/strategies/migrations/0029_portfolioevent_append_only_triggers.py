"""B2-2: append-only гарантия PortfolioEvent на уровне БД.

Триггеры запрещают UPDATE/DELETE записей PortfolioEvent даже при прямом
доступу к таблице в обход Django ORM. INSERT остаётся разрешённым.
Откат миграции снимает триггеры, не удаляя накопленную историю.
ORM-level защита (PortfolioEventQuerySet + save/delete guards) remains
as the first line of defense; these triggers are the database-level gate.
"""

from django.db import migrations


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS b2_portfolio_event_no_update '
        'BEFORE UPDATE ON "strategies_portfolioevent" '
        'BEGIN SELECT RAISE(ABORT, \'PortfolioEvent is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS b2_portfolio_event_no_delete '
        'BEFORE DELETE ON "strategies_portfolioevent" '
        'BEGIN SELECT RAISE(ABORT, \'PortfolioEvent is append-only\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS b2_portfolio_event_no_update;',
    'DROP TRIGGER IF EXISTS b2_portfolio_event_no_delete;',
]

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION b2_portfolio_event_append_only() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    RAISE EXCEPTION \'PortfolioEvent is append-only\';\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE TRIGGER b2_portfolio_event_no_update_delete '
        'BEFORE UPDATE OR DELETE ON strategies_portfolioevent '
        'FOR EACH ROW EXECUTE FUNCTION b2_portfolio_event_append_only();'
    ),
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS b2_portfolio_event_no_update_delete ON strategies_portfolioevent;',
    'DROP FUNCTION IF EXISTS b2_portfolio_event_append_only();',
]


def apply_portfolio_event_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = []
    if vendor == 'sqlite':
        statements = SQLITE_FORWARD
    elif vendor == 'postgresql':
        statements = POSTGRES_FORWARD
    for statement in statements:
        schema_editor.execute(statement)


def drop_portfolio_event_triggers(apps, schema_editor):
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
        ('strategies', '0028_remove_portfoliomembership_membership_weight_positive_and_more'),
    ]

    operations = [
        migrations.RunPython(apply_portfolio_event_triggers, drop_portfolio_event_triggers),
    ]
