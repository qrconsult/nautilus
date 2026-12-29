"""DB-level append-only and row-local guards for StrategyReturnObservation.

SQLite and PostgreSQL triggers block UPDATE/DELETE (and TRUNCATE on PostgreSQL),
replacement/upsert through duplicate-key guard on INSERT, and reject clearly
invalid row-local values (period, non-positive equity, non-finite/out-of-range
return, malformed source_hash). ORM guards remain first line of defense.
"""
from django.db import migrations


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS oos_obs_no_update '
        'BEFORE UPDATE ON strategies_strategyreturnobservation '
        'BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_obs_no_delete '
        'BEFORE DELETE ON strategies_strategyreturnobservation '
        'BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_obs_no_duplicate_insert '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'WHEN EXISTS ('
        'SELECT 1 FROM strategies_strategyreturnobservation '
        'WHERE id = NEW.id '
        'OR (strategy_version_id = NEW.strategy_version_id '
        'AND pair_id = NEW.pair_id '
        'AND timestamp = NEW.timestamp '
        'AND period = NEW.period)'
        ') '
        'BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation duplicate/replace is forbidden\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_obs_insert_validate '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'WHEN NEW.period IS NULL OR NEW.period <> \'1h\' '
        'OR NEW.timestamp IS NULL '
        'OR NEW.net_return IS NULL OR NEW.net_return <= -1 OR NEW.net_return >= 10 '
        'OR NEW.equity_before IS NULL OR NEW.equity_before <= 0 '
        'OR NEW.equity_after IS NULL OR NEW.equity_after <= 0 '
        'OR NEW.source_hash IS NULL OR length(NEW.source_hash) <> 64 '
        'BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation invalid row\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_obs_no_update;',
    'DROP TRIGGER IF EXISTS oos_obs_no_delete;',
    'DROP TRIGGER IF EXISTS oos_obs_no_duplicate_insert;',
    'DROP TRIGGER IF EXISTS oos_obs_insert_validate;',
]

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION oos_obs_append_only() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    RAISE EXCEPTION \'StrategyReturnObservation is append-only\';\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_obs_append_only_truncate() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    RAISE EXCEPTION \'StrategyReturnObservation is append-only (TRUNCATE)\';\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_obs_no_update_delete ON strategies_strategyreturnobservation;'
    ),
    (
        'CREATE TRIGGER oos_obs_no_update_delete '
        'BEFORE UPDATE OR DELETE ON strategies_strategyreturnobservation '
        'FOR EACH ROW EXECUTE FUNCTION oos_obs_append_only();'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_obs_no_truncate ON strategies_strategyreturnobservation;'
    ),
    (
        'CREATE TRIGGER oos_obs_no_truncate '
        'BEFORE TRUNCATE ON strategies_strategyreturnobservation '
        'FOR EACH STATEMENT EXECUTE FUNCTION oos_obs_append_only_truncate();'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_obs_insert_guard() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF EXISTS (\n'
        '        SELECT 1 FROM strategies_strategyreturnobservation\n'
        '        WHERE id = NEW.id OR (\n'
        '            strategy_version_id = NEW.strategy_version_id\n'
        '            AND pair_id = NEW.pair_id\n'
        '            AND timestamp = NEW.timestamp\n'
        '            AND period = NEW.period)\n'
        '    ) THEN\n'
        '        RAISE EXCEPTION \'StrategyReturnObservation duplicate/replace is forbidden\';\n'
        '    END IF;\n'
        '    IF NEW.period IS NULL OR NEW.period <> \'1h\'\n'
        '       OR NEW.timestamp IS NULL\n'
        '       OR NEW.net_return IS NULL\n'
        '       OR NEW.net_return::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '       OR NEW.net_return <= -1 OR NEW.net_return >= 10\n'
        '       OR NEW.equity_before IS NULL OR NEW.equity_before <= 0\n'
        '       OR NEW.equity_after IS NULL OR NEW.equity_after <= 0\n'
        '       OR NEW.source_hash IS NULL OR length(NEW.source_hash) <> 64\n'
        '    THEN\n'
        '        RAISE EXCEPTION \'StrategyReturnObservation invalid row\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_obs_insert_guard ON strategies_strategyreturnobservation;'
    ),
    (
        'CREATE TRIGGER oos_obs_insert_guard '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'FOR EACH ROW EXECUTE FUNCTION oos_obs_insert_guard();'
    ),
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_obs_insert_guard ON strategies_strategyreturnobservation;',
    'DROP TRIGGER IF EXISTS oos_obs_no_update_delete ON strategies_strategyreturnobservation;',
    'DROP TRIGGER IF EXISTS oos_obs_no_truncate ON strategies_strategyreturnobservation;',
    'DROP FUNCTION IF EXISTS oos_obs_insert_guard();',
    'DROP FUNCTION IF EXISTS oos_obs_append_only_truncate();',
    'DROP FUNCTION IF EXISTS oos_obs_append_only();',
]


def apply_observation_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == 'sqlite':
        statements = SQLITE_FORWARD
    elif vendor == 'postgresql':
        statements = POSTGRES_FORWARD
    else:
        statements = []
    for statement in statements:
        schema_editor.execute(statement)


def drop_observation_guards(apps, schema_editor):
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
        ('strategies', '0030_backtestresult_canonical_oos_hash_and_more'),
    ]

    operations = [
        migrations.RunPython(apply_observation_guards, drop_observation_guards),
    ]
