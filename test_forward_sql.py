import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import connection

# Get the migration and generate forward SQL
from django.db.migrations.loader import MigrationLoader
loader = MigrationLoader(None)
migration = loader.disk_migrations.get(('strategies', '0021_b2_return_observation'))

if migration:
    with connection.schema_editor() as schema_editor:
        for op in migration.operations:
            if hasattr(op, 'forward_sql'):
                sql = schema_editor.sql_create_model(op) if 'CreateModel' in type(op).__name__ else ''
                if sql:
                    print('CreateModel SQL:')
                    print(sql)
                else:
                    print(f'Operation type: {type(op).__name__}')
                    # Try to get the SQL another way
                    print(f'  Looking at op attributes: {[a for a in dir(op) if not a.startswith("_")]}')