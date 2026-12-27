import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from apps.strategies.models import StrategyVersion

for f in StrategyVersion._meta.get_fields():
    print(f.name, f.__class__.__name__, getattr(f, 'null', None), getattr(f, 'default', None))