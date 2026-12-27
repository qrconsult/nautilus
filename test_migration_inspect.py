import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db.migrations.loader import MigrationLoader

loader = MigrationLoader(None)
migration = loader.disk_migrations.get(('strategies', '0021_b2_return_observation'))
if migration:
    print('Migration name:', migration.name)
    print('Migration app_label:', migration.app_label)
    print('Migration dependencies:', migration.dependencies)
    print('Operations count:', len(migration.operations))
    for i, op in enumerate(migration.operations):
        print(f'\nOperation {i+1}: {type(op).__name__}')
        if hasattr(op, 'forward_sql'):
            print(f'  forward_sql: {op.forward_sql[:200]}...')
        if hasattr(op, 'reverse_sql'):
            print(f'  reverse_sql: {op.reverse_sql[:200]}...')
        # Print key attributes based on operation type
        if hasattr(op, 'name'):
            print(f'  name: {op.name}')
        if hasattr(op, 'model_name'):
            print(f'  model_name: {op.model_name}')
        if hasattr(op, 'fields'):
            print(f'  fields count: {len(op.fields)}')
            for f in op.fields[:3]:
                print(f'   field: {f[1]}')
        if hasattr(op, 'fields_options'):
            print(f'  fields_options: {op.fields_options}')