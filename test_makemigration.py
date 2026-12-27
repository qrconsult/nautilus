import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db.migrations.loader import MigrationLoader

loader = MigrationLoader(None)
print('Available strategies migrations:')
strategies_keys = {k: v for k, v in loader.disk_migrations.items() if k[0] == 'strategies'}
for key in sorted(strategies_keys.keys()):
    print(' -', key)

# Check if 0021 already exists
key_0021 = ('strategies', '0021_b2_return_observation')
if key_0021 in loader.disk_migrations:
    print('\nMigration 0021 already exists!')
else:
    print('\nMigration 0021 does not exist yet')
    
# Try sqlmigrate
try:
    from django.db.migrations.executor import Migrator
    connection = django.db.connection
    executor = Migrator(connection)
    plan = executor.migration_plan(('strategies', '0001_initial'), key_0021)
    print('\nMigration plan:', plan)
except Exception as e:
    print(f'\nError: {e}')