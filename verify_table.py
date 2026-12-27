import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import connection

cursor = connection.cursor()
cursor.execute("PRAGMA table_info('strategies_strategyreturnobservation')")
columns = cursor.fetchall()
print('Columns:')
for c in columns:
    print(f'  {c[1]} {c[2]}')

print()
cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='strategies_strategyreturnobservation'")
schema = cursor.fetchone()
print('Schema:')
print(schema[0])

print()
# Check row count
cursor.execute("SELECT COUNT(*) FROM 'strategies_strategyreturnobservation'")
count = cursor.fetchone()
print(f'Row count: {count[0]}')

# Check constraints
cursor.execute("PRAGMA index_list('strategies_strategyreturnobservation')")
indexes = cursor.fetchall()
print(f'Indexes: {indexes}')