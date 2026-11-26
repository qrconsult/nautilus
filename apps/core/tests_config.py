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

    def test_compose_does_not_force_postgres_for_every_service(self):
        compose = (Path(settings.BASE_DIR) / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertNotIn('DB_ENGINE: postgres', compose)
        self.assertIn('DB_ENGINE: ${DB_ENGINE:-sqlite}', compose)
        self.assertIn('profiles: ["production"]', compose)
