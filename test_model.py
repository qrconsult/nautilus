import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from apps.strategies.models import StrategyReturnObservation
fields = [f.name for f in StrategyReturnObservation._meta.get_fields()]
print('StrategyReturnObservation fields:', fields)