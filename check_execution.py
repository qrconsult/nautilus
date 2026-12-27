import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

from apps.execution.models import SignalValidation
print('SignalValidation count:', SignalValidation.objects.count())