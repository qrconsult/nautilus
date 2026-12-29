"""Append-only operator/math approval registry for sealed OOS evidence."""
from django.db import migrations, models


SQLITE_FORWARD = [
    (
        'CREATE TRIGGER IF NOT EXISTS oos_approval_no_update '
        'BEFORE UPDATE ON strategies_researchapprovalrecord '
        'BEGIN SELECT RAISE(ABORT, \'ResearchApprovalRecord is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_approval_no_delete '
        'BEFORE DELETE ON strategies_researchapprovalrecord '
        'BEGIN SELECT RAISE(ABORT, \'ResearchApprovalRecord is append-only\'); END;'
    ),
    (
        'CREATE TRIGGER IF NOT EXISTS oos_approval_insert_validate '
        'BEFORE INSERT ON strategies_researchapprovalrecord '
        'WHEN NEW.approval_type IS NULL OR NEW.approval_type NOT IN '
        '(\'PROTOCOL\',\'MULTIPLICITY\',\'NUMERIC\') '
        'OR NEW.approval_ref IS NULL OR length(NEW.approval_ref) = 0 '
        'OR NEW.status IS NULL OR NEW.status <> \'ACTIVE\' '
        'OR NEW.payload_hash IS NULL OR length(NEW.payload_hash) <> 64 '
        'OR NEW.payload_hash GLOB \'*[^0-9a-f]*\' '
        'BEGIN SELECT RAISE(ABORT, \'ResearchApprovalRecord invalid row\'); END;'
    ),
]
SQLITE_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_approval_insert_validate;',
    'DROP TRIGGER IF EXISTS oos_approval_no_update;',
    'DROP TRIGGER IF EXISTS oos_approval_no_delete;',
]

POSTGRES_FORWARD = [
    (
        'CREATE OR REPLACE FUNCTION oos_approval_append_only() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    RAISE EXCEPTION \'ResearchApprovalRecord is append-only\';\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'CREATE OR REPLACE FUNCTION oos_approval_insert_validate() RETURNS trigger AS $$\n'
        'BEGIN\n'
        '    IF NEW.approval_type IS NULL\n'
        '       OR NEW.approval_type NOT IN (\'PROTOCOL\',\'MULTIPLICITY\',\'NUMERIC\')\n'
        '       OR NEW.approval_ref IS NULL OR length(NEW.approval_ref) = 0\n'
        '       OR NEW.status IS NULL OR NEW.status <> \'ACTIVE\'\n'
        '       OR NEW.payload_hash IS NULL OR NEW.payload_hash !~ \'^[0-9a-f]{64}$\'\n'
        '    THEN\n'
        '        RAISE EXCEPTION \'ResearchApprovalRecord invalid row\';\n'
        '    END IF;\n'
        '    RETURN NEW;\n'
        'END;\n'
        '$$ LANGUAGE plpgsql;'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_approval_no_update_delete '
        'ON strategies_researchapprovalrecord;'
    ),
    (
        'CREATE TRIGGER oos_approval_no_update_delete '
        'BEFORE UPDATE OR DELETE ON strategies_researchapprovalrecord '
        'FOR EACH ROW EXECUTE FUNCTION oos_approval_append_only();'
    ),
    (
        'DROP TRIGGER IF EXISTS oos_approval_insert_validate '
        'ON strategies_researchapprovalrecord;'
    ),
    (
        'CREATE TRIGGER oos_approval_insert_validate '
        'BEFORE INSERT ON strategies_researchapprovalrecord '
        'FOR EACH ROW EXECUTE FUNCTION oos_approval_insert_validate();'
    ),
    'ALTER TABLE strategies_researchapprovalrecord ENABLE ALWAYS TRIGGER '
    'oos_approval_no_update_delete;',
    'ALTER TABLE strategies_researchapprovalrecord ENABLE ALWAYS TRIGGER '
    'oos_approval_insert_validate;',
]
POSTGRES_REVERSE = [
    'DROP TRIGGER IF EXISTS oos_approval_insert_validate '
    'ON strategies_researchapprovalrecord;',
    'DROP TRIGGER IF EXISTS oos_approval_no_update_delete '
    'ON strategies_researchapprovalrecord;',
    'DROP FUNCTION IF EXISTS oos_approval_insert_validate();',
    'DROP FUNCTION IF EXISTS oos_approval_append_only();',
]


def apply_approval_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_FORWARD if vendor == 'sqlite' else (
        POSTGRES_FORWARD if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


def drop_approval_guards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = SQLITE_REVERSE if vendor == 'sqlite' else (
        POSTGRES_REVERSE if vendor == 'postgresql' else [])
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0034_oos_db_guards_hardening'),
    ]

    operations = [
        migrations.CreateModel(
            name='ResearchApprovalRecord',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name='ID')),
                ('approval_type', models.CharField(
                    choices=[('PROTOCOL', 'PROTOCOL'),
                             ('MULTIPLICITY', 'MULTIPLICITY'),
                             ('NUMERIC', 'NUMERIC')],
                    max_length=16)),
                ('approval_ref', models.CharField(max_length=128, unique=True)),
                ('status', models.CharField(
                    choices=[('ACTIVE', 'ACTIVE'), ('REVOKED', 'REVOKED')],
                    default='ACTIVE', max_length=16)),
                ('payload', models.JSONField(blank=True, default=dict)),
                ('payload_hash', models.CharField(blank=True, default='',
                                                  max_length=64)),
                ('approved_by', models.CharField(blank=True, default='',
                                                 max_length=128)),
                ('approved_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'ordering': ('-approved_at',),
            },
        ),
        migrations.RunPython(apply_approval_guards, drop_approval_guards),
    ]
