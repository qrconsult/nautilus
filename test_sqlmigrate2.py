import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import connection

# Use sqlmigrate to get the SQL
with connection.schema_editor() as schema_editor:
    # Try to get the migration SQL
    from django.db.migrations.loader import MigrationLoader
    loader = MigrationLoader(None)
    migration = loader.disk_migrations.get(('strategies', '0021_b2_return_observation'))
    
    if migration:
        # Try using the migration executor
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        # Get the plan from current to this migration
        plan = executor.migration_plan([('strategies', '0020_b1_audit_append_only_triggers')], [('strategies', '0021_b2_return_observation')])
        for state, migration_obj in plan:
            print(f'Migration: {migration_obj.name}')
            for operation in migration_obj.operations:
                if hasattr(operation, 'sql'):
                    sql = operation.sql(connection)
                    if sql:
                        print(f'SQL for {type(operation).__name__}:')
                        print(sql[:500])
                        print('---')