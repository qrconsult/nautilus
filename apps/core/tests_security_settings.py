"""H-05 secret configuration hardening tests.

Hermetic by construction:
- subprocess cases scrub secret-related env vars and patch
  dotenv.load_dotenv to a no-op, so the real .env is never loaded;
- in-process crypto cases use override_settings + patch.dict(os.environ).

No real SECRET_KEY/FERNET_KEY values are read or disclosed; all secrets
used here are dummy values generated inside the test.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.test import SimpleTestCase, override_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

DEV_FALLBACK_SECRET_KEY = 'django-insecure-dev-key-crypto-combine-2026'
# Dummy (never real) strong SECRET_KEY, comfortably above the 50-char minimum.
DUMMY_SECRET_KEY = 'dummy-secret-key-for-tests-' + '0123456789abcdef' * 4
SECRET_ENV_VARS = (
    'SECRET_KEY',
    'FERNET_KEY',
    'FIELD_ENCRYPTION_KEY',
    'DEBUG',
    'NAUTILUS_LOCAL_DEV',
)

# Bootstrap for "import config.settings" probes. Runs in a clean subprocess
# (no pytest in sys.modules) with load_dotenv patched to a no-op.
_SETTINGS_BOOTSTRAP = """
import json
import os
import sys

PROJECT_ROOT = __PROJECT_ROOT__
sys.path.insert(0, PROJECT_ROOT)

for var in __SECRET_VARS__:
    os.environ.pop(var, None)
os.environ.update(__OVERRIDES__)

import dotenv
dotenv.load_dotenv = lambda *a, **k: False

result = {}
try:
    import config.settings as s
    result['startup'] = 'ok'
    result['DEBUG'] = s.DEBUG
    result['LOCAL_DEV_MODE'] = s.LOCAL_DEV_MODE
    result['secret_key_len'] = len(s.SECRET_KEY or '')
    result['secret_key_is_dev_fallback'] = s.SECRET_KEY == __DEV_FALLBACK__
    result['field_encryption_key_set'] = bool(s.FIELD_ENCRYPTION_KEY)
except RuntimeError as e:
    result['startup'] = 'runtime_error'
    result['error'] = str(e)
except Exception as e:
    result['startup'] = 'error'
    result['error'] = type(e).__name__ + ': ' + str(e)
print('RESULT:' + json.dumps(result))
"""

# Bootstrap for a crypto roundtrip probe. Loads apps/core/crypto.py by file
# path (no app-registry side effects) with Django settings pointed at
# config.settings.
_CRYPTO_BOOTSTRAP = """
import importlib.util
import json
import os
import sys

PROJECT_ROOT = __PROJECT_ROOT__
sys.path.insert(0, PROJECT_ROOT)

for var in __SECRET_VARS__:
    os.environ.pop(var, None)
os.environ.update(__OVERRIDES__)

import dotenv
dotenv.load_dotenv = lambda *a, **k: False

os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'

result = {}
try:
    import config.settings  # noqa: F401 - fail fast on settings errors
    spec = importlib.util.spec_from_file_location(
        'crypto_under_test', os.path.join(PROJECT_ROOT, 'apps', 'core', 'crypto.py')
    )
    crypto = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(crypto)
    token = crypto.encrypt_value('roundtrip')
    result['startup'] = 'ok'
    result['token_prefix_ok'] = token.startswith('enc:v1:')
    result['crypto_roundtrip'] = crypto.decrypt_value(token) == 'roundtrip'
except RuntimeError as e:
    result['startup'] = 'runtime_error'
    result['error'] = str(e)
except Exception as e:
    result['startup'] = 'error'
    result['error'] = type(e).__name__ + ': ' + str(e)
print('RESULT:' + json.dumps(result))
"""


def _run_bootstrap(template, overrides, extra_argv=()):
    """Run a bootstrap in a clean subprocess and return its result dict."""
    script = (
        template
        .replace('__PROJECT_ROOT__', repr(str(PROJECT_ROOT)))
        .replace('__SECRET_VARS__', repr(SECRET_ENV_VARS))
        .replace('__OVERRIDES__', repr(overrides))
        .replace('__DEV_FALLBACK__', repr(DEV_FALLBACK_SECRET_KEY))
    )
    proc = subprocess.run(
        [sys.executable, '-c', script, *extra_argv],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(PROJECT_ROOT),
    )
    result_line = next(
        (line for line in proc.stdout.splitlines() if line.startswith('RESULT:')),
        None,
    )
    if result_line is None:
        raise AssertionError(
            f'bootstrap produced no RESULT line (rc={proc.returncode})\n'
            f'stdout: {proc.stdout}\nstderr: {proc.stderr}'
        )
    return json.loads(result_line[len('RESULT:'):])


def _valid_fernet_key():
    """Generate a fresh dummy Fernet key (test-only value)."""
    return Fernet.generate_key().decode()


class SettingsHardeningSubprocessTests(SimpleTestCase):
    """Production/local mode semantics of config/settings.py, in clean
    subprocesses without pytest in sys.modules and without the real .env."""

    def test_production_missing_secret_key_raises(self):
        result = _run_bootstrap(_SETTINGS_BOOTSTRAP, overrides={})
        self.assertEqual(result['startup'], 'runtime_error')
        self.assertIn('SECRET_KEY', result['error'])

    def test_production_dev_fallback_secret_key_rejected(self):
        result = _run_bootstrap(
            _SETTINGS_BOOTSTRAP,
            overrides={
                'SECRET_KEY': DEV_FALLBACK_SECRET_KEY,
                'FERNET_KEY': _valid_fernet_key(),
            },
        )
        self.assertEqual(result['startup'], 'runtime_error')
        self.assertIn('development fallback', result['error'])

    def test_production_weak_secret_key_rejected(self):
        result = _run_bootstrap(
            _SETTINGS_BOOTSTRAP,
            overrides={'SECRET_KEY': 'too-short', 'FERNET_KEY': _valid_fernet_key()},
        )
        self.assertEqual(result['startup'], 'runtime_error')
        self.assertIn('at least 50', result['error'])

    def test_production_missing_fernet_key_raises(self):
        result = _run_bootstrap(
            _SETTINGS_BOOTSTRAP,
            overrides={'SECRET_KEY': DUMMY_SECRET_KEY},
        )
        self.assertEqual(result['startup'], 'runtime_error')
        self.assertIn('FERNET_KEY', result['error'])

    def test_production_valid_secrets_startup_ok_debug_defaults_false(self):
        result = _run_bootstrap(
            _SETTINGS_BOOTSTRAP,
            overrides={
                'SECRET_KEY': DUMMY_SECRET_KEY,
                'FERNET_KEY': _valid_fernet_key(),
            },
        )
        self.assertEqual(result['startup'], 'ok', result)
        self.assertFalse(result['DEBUG'])
        self.assertFalse(result['LOCAL_DEV_MODE'])
        self.assertFalse(result['secret_key_is_dev_fallback'])
        self.assertGreaterEqual(result['secret_key_len'], 50)
        self.assertTrue(result['field_encryption_key_set'])

    def test_local_dev_marker_legacy_fallback_still_works(self):
        result = _run_bootstrap(
            _SETTINGS_BOOTSTRAP,
            overrides={'NAUTILUS_LOCAL_DEV': '1'},
        )
        self.assertEqual(result['startup'], 'ok', result)
        self.assertTrue(result['LOCAL_DEV_MODE'])
        self.assertTrue(result['secret_key_is_dev_fallback'])
        self.assertTrue(result['DEBUG'])  # local mode keeps the legacy default
        self.assertFalse(result['field_encryption_key_set'])

    def test_local_dev_marker_crypto_fallback_roundtrip(self):
        result = _run_bootstrap(
            _CRYPTO_BOOTSTRAP,
            overrides={'NAUTILUS_LOCAL_DEV': '1'},
        )
        self.assertEqual(result['startup'], 'ok', result)
        self.assertTrue(result['token_prefix_ok'])
        self.assertTrue(result['crypto_roundtrip'])

    def test_arbitrary_test_argv_rejected_in_production(self):
        # Arbitrary `python -c <script> test` must NOT bypass production secret checks.
        result = _run_bootstrap(_SETTINGS_BOOTSTRAP, overrides={}, extra_argv=('test',))
        self.assertEqual(result['startup'], 'runtime_error', result)
        self.assertIn('SECRET_KEY', result['error'])

    def test_manage_py_test_argv_enables_local_mode(self):
        # Only `manage.py test` enables test-run fallback defaults without pytest.
        template = _SETTINGS_BOOTSTRAP.replace(
            'import config.settings as s',
            "sys.argv = ['manage.py', 'test']\n    import config.settings as s",
        )
        result = _run_bootstrap(template, overrides={})
        self.assertEqual(result['startup'], 'ok', result)
        self.assertTrue(result['LOCAL_DEV_MODE'])
        self.assertTrue(result['secret_key_is_dev_fallback'])


class CryptoModeTests(SimpleTestCase):
    """apps/core/crypto.py behavior under production-like vs local/test
    settings (override_settings + patched environment)."""

    def test_production_mode_encryption_without_fernet_key_raises(self):
        from apps.core.crypto import encrypt_value

        with override_settings(LOCAL_DEV_MODE=False, FIELD_ENCRYPTION_KEY=''):
            with patch.dict(os.environ, {'FERNET_KEY': ''}):
                with self.assertRaises(RuntimeError):
                    encrypt_value('secret')

    def test_production_mode_decryption_without_fernet_key_raises(self):
        from apps.core.crypto import decrypt_value

        with override_settings(LOCAL_DEV_MODE=False, FIELD_ENCRYPTION_KEY=''):
            with patch.dict(os.environ, {'FERNET_KEY': ''}):
                with self.assertRaises(RuntimeError):
                    decrypt_value('enc:v1:dGhpcyBpcyBub3QgYSByZWFsIHRva2Vu')

    def test_production_mode_valid_fernet_key_roundtrip(self):
        from apps.core.crypto import decrypt_value, encrypt_value

        key = _valid_fernet_key()
        with override_settings(LOCAL_DEV_MODE=False, FIELD_ENCRYPTION_KEY=key):
            with patch.dict(os.environ, {'FERNET_KEY': key}):
                token = encrypt_value('roundtrip')
                self.assertTrue(token.startswith('enc:v1:'))
                self.assertEqual(decrypt_value(token), 'roundtrip')

    def test_local_mode_fallback_roundtrip_still_works(self):
        from apps.core.crypto import decrypt_value, encrypt_value

        with override_settings(LOCAL_DEV_MODE=True, FIELD_ENCRYPTION_KEY=''):
            with patch.dict(os.environ, {'FERNET_KEY': ''}):
                token = encrypt_value('roundtrip')
                self.assertTrue(token.startswith('enc:v1:'))
                self.assertEqual(decrypt_value(token), 'roundtrip')
