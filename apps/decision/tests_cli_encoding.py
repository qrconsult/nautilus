"""Регрессионные тесты кодировки вывода локальных CLI-агентов."""

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase

from apps.decision.advisor import _call_hermes_cli, _call_opencode_cli


class CliEncodingTests(SimpleTestCase):
    def _fake_cli(self) -> Path:
        """CLI, который пишет в stdout UTF-8-байты с русским текстом."""
        path = Path(tempfile.gettempdir()) / f'nautilus_fake_cli_{uuid4().hex}.cmd'
        code = (
            'import sys; '
            'sys.stdout.buffer.write('
            "'\\u041f\\u0440\\u0438\\u043d\\u044f\\u0442\\u043e'.encode('utf-8'))"
        )
        path.write_text(
            '@echo off\r\n'
            f'"{sys.executable}" -c "{code}"\r\n',
            encoding='ascii',
        )
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_hermes_cli_decodes_utf8_output(self):
        fake = self._fake_cli()
        with patch('apps.decision.advisor.shutil.which', return_value=str(fake)):
            self.assertEqual(_call_hermes_cli('тест'), 'Принято')

    def test_opencode_cli_decodes_utf8_output(self):
        fake = self._fake_cli()
        with patch('apps.decision.advisor.shutil.which', return_value=str(fake)):
            self.assertEqual(_call_opencode_cli('тест'), 'Принято')
