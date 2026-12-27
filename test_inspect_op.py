import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db.migrations.loader import MigrationLoader

loader = MigrationLoader(None)
migration = loader.disk_migrations.get(('strategies', '0021_b2_return_observation'))

if migration:
    for op in migration.operations:
        print(f'Operation: {type(op).__name__}')
        print(f'  dir: {[a for a in dir(op) if not a.startswith("_")]}')
        if hasattr(op, 'name'):
            print(f'  name: {op.name}')
        if hasattr(op, 'model_name'):
            print(f'  model_name: {op.model_name}')
        if hasattr(op, 'fields'):
            print(f'  fields: {len(op.fields)} fields')
            for f in op.fields:
                print(f'   - {f[0]}: {f[1]}')
        if hasattr(op, 'options'):
            print(f'  options: {op.options}')