import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from apps.strategies.models import StrategyReturnObservation

# Check if fields can be deconstructed
for field in StrategyReturnObservation._meta.fields:
    try:
        name, path, args, kwargs = field.deconstruct()
        print(f'Field {field.name}: deconstruct OK')
    except Exception as e:
        print(f'Field {field.name}: deconstruct FAILED - {e}')

# Check related fields
for field in StrategyReturnObservation._meta.get_fields():
    if field.is_relation:
        try:
            name, path, args, kwargs = field.deconstruct()
            print(f'Related field {field.name}: deconstruct OK')
        except Exception as e:
            print(f'Related field {field.name}: deconstruct FAILED - {e}')