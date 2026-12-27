import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import connection

# Try sqlmigrate
try:
    with connection.schema_editor() as schema_editor:
        sql = schema_editor.sql_create_model(
            django.db.models.Model.from_db(
                None, 
                meta=django.db.models.Options()
            )
        )
    # Actually, let's use the migration loader
    from django.db.migrations.loader import MigrationLoader
    loader = MigrationLoader(None)
    migration = loader.disk_migrations.get(('strategies', '0021_b2_return_observation'))
    if migration:
        print('Migration file:', migration)
        # Get the operations
        for op in migration.operations:
            print('Operation:', type(op).__name__)
            if hasattr(op, 'sql'):
                print('SQL:', op.sql(connection))
except Exception as e:
    print(f'Error: {type(e).__name__}: {e}')
    import traceback
    traceback.print_exc()