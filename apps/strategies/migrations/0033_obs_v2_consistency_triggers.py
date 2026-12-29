"""DB-level row consistency checks for obs-v2 canonical observations (OOS-03/OOS-07/OOS-08)."""
from django.db import migrations


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS oos_obs_v2_insert_validate '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'WHEN NEW.observation_schema_version = \'obs-v2\' AND ('
        'NEW.canonical_oos_hash IS NULL OR length(NEW.canonical_oos_hash) <> 64 '
        'OR NEW.source_evidence_hash IS NULL OR length(NEW.source_evidence_hash) <> 64 '
        'OR NEW.fold_curve_hash IS NULL OR length(NEW.fold_curve_hash) <> 64 '
        'OR abs(NEW.equity_after - NEW.equity_before * (1 + NEW.net_return)) '
        '> (0.000002 + abs(NEW.equity_before) * 0.00000001)'
        ') BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation obs-v2 invalid provenance/equity\'); END;'
    ),
]
SQLITE_REVERSE = ['DROP TRIGGER IF EXISTS oos_obs_v2_insert_validate;']

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION oos_obs_v2_validate() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF NEW.observation_schema_version = \'obs-v2\' AND (\n'
        '        NEW.canonical_oos_hash IS NULL OR length(NEW.canonical_oos_hash) <> 64\n'
        '        OR NEW.source_evidence_hash IS NULL OR length(NEW.source_evidence_hash) <> 64\n'
        '        OR NEW.fold_curve_hash IS NULL OR length(NEW.fold_curve_hash) <> 64\n'
        '        OR abs(NEW.equity_after - NEW.equity_before * (1 + NEW.net_return))\n'
        '           > (0.000002 + abs(NEW.equity_before) * 0.00000001)\n'
        '    ) THEN\n'
        '        RAISE EXCEPTION \'StrategyReturnObservation obs-v2 invalid provenance/equity\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_obs_v2_insert_validate ON strategies_strategyreturnobservation;'
    ),
    (
        'CREATE TRIGGER oos_obs_v2_insert_validate '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'FOR EACH ROW EXECUTE FUNCTION oos_obs_v2_validate();'
    ),
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_obs_v2_insert_validate ON strategies_strategyreturnobservation;',
    'DROP FUNCTION IF EXISTS oos_obs_v2_validate();',
]


def apply_v2_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_FORWARD if vendor == 'sqlite' else (
        POSTGRES_FORWARD if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


def drop_v2_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_REVERSE if vendor == 'sqlite' else (
        POSTGRES_REVERSE if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0032_backtestresult_sealed_immutability'),
    ]

    operations = [
        migrations.RunPython(apply_v2_guards, drop_v2_guards),
    ]
