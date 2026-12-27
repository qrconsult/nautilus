import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from apps.strategies.models import StrategyReturnObservation

fields = StrategyReturnObservation._meta.get_fields()
print(f'Total get_fields: {len(fields)}')
for i, f in enumerate(fields):
    relation = 'YES' if getattr(f, 'is_relation', False) else 'NO'
    print(f'[{i}] {f.name}: {f.get_internal_type()}(is_relation={relation})')