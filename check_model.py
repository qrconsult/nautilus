import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.core import checks
from apps.strategies import models
issues = checks.run_checks(['models'])
for app_label, app_issues in issues:
    print(f"App: {app_label}")
    for issue in app_issues:
        print(f"  {issue}")