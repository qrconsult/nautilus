import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from apps.strategies.models import StrategyReturnObservation
meta = StrategyReturnObservation._meta
print('Model name:', meta.label)
print('App label:', meta.app_label)
print('Fields:')
for f in meta.fields:
    print(' -', f.name, f.get_internal_type())
print('ForeignKeys:')
for f in meta.get_fields():
    if f.is_relation and hasattr(f, 'related'):
        print(' -', f.name, f.related_model.__name__ if f.related_model else '?', 'related_name:', f.related_name)
print('Constraints:')
for c in meta.constraints:
    print(' -', c.name, c.fields)
print('Ordering:', meta.ordering)