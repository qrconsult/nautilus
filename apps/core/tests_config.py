from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase


class DatabaseProfileTests(SimpleTestCase):
    def test_sqlite_is_local_default(self):
        with patch.dict('os.environ', {'DB_ENGINE': ''}, clear=False):
            self.assertNotEqual(
                settings.DATABASES['default']['ENGINE'],
                'django.db.backends.postgresql',
            )

    def test_compose_uses_shared_postgres_for_multi_process_services(self):
        compose = (Path(settings.BASE_DIR) / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertIn('x-app-env: &app-env', compose)
        self.assertIn('DB_ENGINE: postgres', compose)
        self.assertIn('<<: *app-env', compose)
