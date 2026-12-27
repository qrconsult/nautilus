import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

# Import after django.setup
from apps.strategies import models as strategies_models

# Get the model class
mm = strategies_models.StrategyReturnObservation
meta = mm._meta

print('Model:', meta.label)
print('App label:', meta.app_label)
print('Object name:', meta.object_name)
print('Fields:')
for f in meta.fields:
    print(f'  - {f.name} ({f.attname})')
print('Many-to-many:')
for f in meta.many_to_many:
    print(f'  - {f.name}')
print('Private fields:')
for f in meta.private_fields:
    print(f'  - {f.name}')
print('Concrete fields:')
for f in meta.concrete_fields:
    print(f'  - {f.name}')
print('Auto-created fields:')
for f in meta.auto_created:
    print(f'  - {f.name}')
print('Virtual fields:')
for f in meta.virtual_fields:
    print(f'  - {f.name}')
print('Constraints:')
for c in meta.constraints:
    print(f'  - {c.name}: {c.fields}')
print('Ordering:', meta.ordering)
print('Default ordering:', meta.default_ordering_list)