"""Hardened DB guards for OOS observations/sealed results (OOS-03/OOS-07/OOS-08).

Adds backend-specific finite/hex/provenance/cross-table validation triggers,
tightens obs-v2 equity/return tolerance to the D1 boundary formula
(1e-8 + |equity_before| * 5e-9), enables PostgreSQL triggers ALWAYS and adds
TRUNCATE/INSERT guards for sealed BacktestResult rows.

Existing legacy observations (schema ''/NULL, nullable provenance) remain
untouched; triggers validate only new INSERTs. No threshold/math changes.
"""
from django.db import migrations


SQLITE_FORWARD = [
    # Replace 0031 row-local validation with hardened validation.
    'DROP TRIGGER IF EXISTS oos_obs_insert_validate;',
    (
        'CREATE TRIGGER oos_obs_insert_validate '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'WHEN NEW.period IS NULL OR NEW.period <> \'1h\' '
        'OR NEW.timestamp IS NULL '
        'OR NEW.net_return IS NULL '
        'OR typeof(NEW.net_return) NOT IN (\'integer\',\'real\') '
        'OR NEW.net_return <= -1 OR NEW.net_return >= 10 '
        'OR NEW.equity_before IS NULL '
        'OR typeof(NEW.equity_before) NOT IN (\'integer\',\'real\') '
        'OR NEW.equity_before <= 0 '
        'OR NEW.equity_after IS NULL '
        'OR typeof(NEW.equity_after) NOT IN (\'integer\',\'real\') '
        'OR NEW.equity_after <= 0 '
        'OR NEW.source_hash IS NULL OR length(NEW.source_hash) <> 64 '
        'OR NEW.source_hash GLOB \'*[^0-9a-f]*\' '
        'OR NOT EXISTS ('
        'SELECT 1 FROM strategies_backtestresult br '
        'WHERE br.id = NEW.backtest_result_id '
        'AND br.version_id = NEW.strategy_version_id '
        'AND br.pair_id = NEW.pair_id '
        'AND br.timeframe = \'1h\') '
        'OR ('
        '(NEW.observation_schema_version IS NULL OR NEW.observation_schema_version = \'\') '
        'AND (coalesce(NEW.canonical_oos_hash, \'\') <> \'\' '
        'OR coalesce(NEW.fold_curve_hash, \'\') <> \'\' '
        'OR coalesce(NEW.source_evidence_hash, \'\') <> \'\')'
        ') '
        'OR (NEW.observation_schema_version IS NOT NULL '
        'AND NEW.observation_schema_version <> \'\' '
        'AND NEW.observation_schema_version <> \'obs-v2\') '
        'BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation invalid row\'); END;'
    ),
    # Replace 0033 obs-v2 validation with hardened provenance/consistency.
    'DROP TRIGGER IF EXISTS oos_obs_v2_insert_validate;',
    (
        'CREATE TRIGGER oos_obs_v2_insert_validate '
        'BEFORE INSERT ON strategies_strategyreturnobservation '
        'WHEN NEW.observation_schema_version = \'obs-v2\' AND ('
        'NEW.canonical_oos_hash IS NULL OR length(NEW.canonical_oos_hash) <> 64 '
        'OR NEW.canonical_oos_hash GLOB \'*[^0-9a-f]*\' '
        'OR NEW.source_evidence_hash IS NULL '
        'OR length(NEW.source_evidence_hash) <> 64 '
        'OR NEW.source_evidence_hash GLOB \'*[^0-9a-f]*\' '
        'OR NEW.fold_curve_hash IS NULL OR length(NEW.fold_curve_hash) <> 64 '
        'OR NEW.fold_curve_hash GLOB \'*[^0-9a-f]*\' '
        'OR NOT EXISTS ('
        'SELECT 1 FROM strategies_backtestresult br '
        'WHERE br.id = NEW.backtest_result_id '
        'AND br.version_id = NEW.strategy_version_id '
        'AND br.pair_id = NEW.pair_id '
        'AND br.timeframe = \'1h\' '
        'AND br.sealed_at IS NOT NULL '
        'AND br.canonical_oos_hash = NEW.canonical_oos_hash '
        'AND br.evidence_hash = NEW.source_evidence_hash'
        ') '
        'OR abs(NEW.equity_after - NEW.equity_before * (1 + NEW.net_return)) '
        '> (0.00000001 + abs(NEW.equity_before) * 0.000000005)'
        ') BEGIN SELECT RAISE(ABORT, \'StrategyReturnObservation obs-v2 invalid provenance/equity\'); END;'
    ),
    # Sealed BacktestResult INSERT must carry complete hash skeleton.
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_insert_guard;',
    (
        'CREATE TRIGGER oos_backtestresult_sealed_insert_guard '
        'BEFORE INSERT ON strategies_backtestresult '
        'WHEN NEW.sealed_at IS NOT NULL AND ('
        'NEW.version_id IS NULL OR NEW.pair_id IS NULL '
        'OR NEW.evidence_schema_version IS NULL '
        'OR NEW.evidence_schema_version <> \'wf-oos-v2-evidence\' '
        'OR NEW.evidence_hash IS NULL OR length(NEW.evidence_hash) <> 64 '
        'OR NEW.evidence_hash GLOB \'*[^0-9a-f]*\' '
        'OR NEW.canonical_oos_hash IS NULL OR length(NEW.canonical_oos_hash) <> 64 '
        'OR NEW.canonical_oos_hash GLOB \'*[^0-9a-f]*\' '
        'OR NEW.manifest_hash IS NULL OR length(NEW.manifest_hash) <> 64 '
        'OR NEW.manifest_hash GLOB \'*[^0-9a-f]*\''
        ') BEGIN SELECT RAISE(ABORT, \'Sealed BacktestResult insert invalid\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_insert_guard;',
    'DROP TRIGGER IF EXISTS oos_obs_v2_insert_validate;',
    'DROP TRIGGER IF EXISTS oos_obs_insert_validate;',
    # Restore 0033/0031 trigger definitions on reverse.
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

POSTGRES_FORWARD = [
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
        '       OR NEW.equity_before IS NULL\n'
        '       OR NEW.equity_before::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '       OR NEW.equity_before <= 0\n'
        '       OR NEW.equity_after IS NULL\n'
        '       OR NEW.equity_after::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '       OR NEW.equity_after <= 0\n'
        '       OR NEW.source_hash IS NULL OR NEW.source_hash !~ \'^[0-9a-f]{64}$\'\n'
        '       OR NOT EXISTS (\n'
        '           SELECT 1 FROM strategies_backtestresult br\n'
        '           WHERE br.id = NEW.backtest_result_id\n'
        '             AND br.version_id = NEW.strategy_version_id\n'
        '             AND br.pair_id = NEW.pair_id\n'
        '             AND br.timeframe = \'1h\')\n'
        '       OR ((NEW.observation_schema_version IS NULL OR NEW.observation_schema_version = \'\')\n'
        '           AND (coalesce(NEW.canonical_oos_hash, \'\') <> \'\'\n'
        '                OR coalesce(NEW.fold_curve_hash, \'\') <> \'\'\n'
        '                OR coalesce(NEW.source_evidence_hash, \'\') <> \'\'))\n'
        '       OR (NEW.observation_schema_version IS NOT NULL\n'
        '           AND NEW.observation_schema_version <> \'\'\n'
        '           AND NEW.observation_schema_version <> \'obs-v2\')\n'
        '    THEN\n'
        '        RAISE EXCEPTION \'StrategyReturnObservation invalid row\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_obs_v2_validate() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF NEW.observation_schema_version = \'obs-v2\' AND (\n'
        '        NEW.canonical_oos_hash IS NULL OR NEW.canonical_oos_hash !~ \'^[0-9a-f]{64}$\'\n'
        '        OR NEW.source_evidence_hash IS NULL OR NEW.source_evidence_hash !~ \'^[0-9a-f]{64}$\'\n'
        '        OR NEW.fold_curve_hash IS NULL OR NEW.fold_curve_hash !~ \'^[0-9a-f]{64}$\'\n'
        '        OR NOT EXISTS (\n'
        '            SELECT 1 FROM strategies_backtestresult br\n'
        '            WHERE br.id = NEW.backtest_result_id\n'
        '              AND br.version_id = NEW.strategy_version_id\n'
        '              AND br.pair_id = NEW.pair_id\n'
        '              AND br.timeframe = \'1h\'\n'
        '              AND br.sealed_at IS NOT NULL\n'
        '              AND br.canonical_oos_hash = NEW.canonical_oos_hash\n'
        '              AND br.evidence_hash = NEW.source_evidence_hash)\n'
        '        OR NEW.equity_before::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '        OR NEW.equity_after::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '        OR NEW.net_return::text IN (\'NaN\', \'Infinity\', \'-Infinity\')\n'
        '        OR abs(NEW.equity_after - NEW.equity_before * (1 + NEW.net_return))\n'
        '           > (0.00000001 + abs(NEW.equity_before) * 0.000000005)\n'
        '    ) THEN\n'
        '        RAISE EXCEPTION \'StrategyReturnObservation obs-v2 invalid provenance/equity\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_backtestresult_sealed_insert_guard() '
        'RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF NEW.sealed_at IS NOT NULL AND (\n'
        '        NEW.version_id IS NULL OR NEW.pair_id IS NULL\n'
        '        OR NEW.evidence_schema_version IS NULL\n'
        '        OR NEW.evidence_schema_version <> \'wf-oos-v2-evidence\'\n'
        '        OR NEW.evidence_hash IS NULL OR NEW.evidence_hash !~ \'^[0-9a-f]{64}$\'\n'
        '        OR NEW.canonical_oos_hash IS NULL OR NEW.canonical_oos_hash !~ \'^[0-9a-f]{64}$\'\n'
        '        OR NEW.manifest_hash IS NULL OR NEW.manifest_hash !~ \'^[0-9a-f]{64}$\'\n'
        '    ) THEN\n'
        '        RAISE EXCEPTION \'Sealed BacktestResult insert invalid\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_backtestresult_sealed_truncate() '
        'RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF EXISTS (SELECT 1 FROM strategies_backtestresult WHERE sealed_at IS NOT NULL) THEN\n'
        '        RAISE EXCEPTION \'Sealed BacktestResult evidence is immutable (TRUNCATE)\';\n'
        '    END IF;\n'
        '    RETURN NULL;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_insert_guard '
        'ON strategies_backtestresult;'
    ),
    (
        'CREATE TRIGGER oos_backtestresult_sealed_insert_guard '
        'BEFORE INSERT ON strategies_backtestresult '
        'FOR EACH ROW EXECUTE FUNCTION oos_backtestresult_sealed_insert_guard();'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_truncate '
        'ON strategies_backtestresult;'
    ),
    (
        'CREATE TRIGGER oos_backtestresult_sealed_no_truncate '
        'BEFORE TRUNCATE ON strategies_backtestresult '
        'FOR EACH STATEMENT EXECUTE FUNCTION oos_backtestresult_sealed_truncate();'
    ),
    'ALTER TABLE strategies_strategyreturnobservation ENABLE ALWAYS TRIGGER oos_obs_no_update_delete;',
    'ALTER TABLE strategies_strategyreturnobservation ENABLE ALWAYS TRIGGER oos_obs_no_truncate;',
    'ALTER TABLE strategies_strategyreturnobservation ENABLE ALWAYS TRIGGER oos_obs_insert_guard;',
    'ALTER TABLE strategies_strategyreturnobservation ENABLE ALWAYS TRIGGER oos_obs_v2_insert_validate;',
    'ALTER TABLE strategies_backtestresult ENABLE ALWAYS TRIGGER oos_backtestresult_sealed_no_update_delete;',
    'ALTER TABLE strategies_backtestresult ENABLE ALWAYS TRIGGER oos_backtestresult_sealed_insert_guard;',
    'ALTER TABLE strategies_backtestresult ENABLE ALWAYS TRIGGER oos_backtestresult_sealed_no_truncate;',
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_no_truncate ON strategies_backtestresult;',
    'DROP TRIGGER IF EXISTS oos_backtestresult_sealed_insert_guard ON strategies_backtestresult;',
    'DROP FUNCTION IF EXISTS oos_backtestresult_sealed_truncate();',
    'DROP FUNCTION IF EXISTS oos_backtestresult_sealed_insert_guard();',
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
]


def apply_hardened_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_FORWARD if vendor == 'sqlite' else (
        POSTGRES_FORWARD if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


def drop_hardened_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_REVERSE if vendor == 'sqlite' else (
        POSTGRES_REVERSE if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0033_obs_v2_consistency_triggers'),
    ]

    operations = [
        migrations.RunPython(apply_hardened_guards, drop_hardened_guards),
    ]
