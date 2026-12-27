import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()
from django.db import connection
with connection.cursor() as c:
    c.execute("SELECT * FROM django_migrations WHERE app='strategies' ORDER BY id")
    for r in c.fetchall():
        print(r)