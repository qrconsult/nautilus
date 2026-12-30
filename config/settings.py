import os
import sys
from pathlib import Path
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env
load_dotenv(BASE_DIR / '.env')

# ---------------------------------------------------------------------------
# Local/test mode marker (H-05 secret configuration hardening).
#
# LOCAL_DEV_MODE is True only for explicit local development
# (NAUTILUS_LOCAL_DEV=1) or test runs ('test' in sys.argv / pytest imported).
# In this mode the legacy defaults are preserved: DEBUG defaults to True,
# the known development SECRET_KEY fallback is allowed, and apps.core.crypto
# may derive a Fernet key from SECRET_KEY. Outside local/test mode everything
# fails closed (see SECRET_KEY / FIELD_ENCRYPTION_KEY below).
# ---------------------------------------------------------------------------
NAUTILUS_LOCAL_DEV = os.getenv('NAUTILUS_LOCAL_DEV', '').strip().lower() in ('1', 'true', 'yes')
_IS_DJANGO_TEST_CMD = (
    len(sys.argv) >= 2
    and os.path.basename(sys.argv[0]) == 'manage.py'
    and sys.argv[1] == 'test'
)
_IS_TEST_RUN = _IS_DJANGO_TEST_CMD or 'pytest' in sys.modules
LOCAL_DEV_MODE = NAUTILUS_LOCAL_DEV or _IS_TEST_RUN

# Outside local/test mode DEBUG must default to False.
DEBUG = os.getenv('DEBUG', 'True' if LOCAL_DEV_MODE else 'False').lower() == 'true'

# Known development fallback — never accepted outside local/test mode.
DEV_SECRET_KEY_FALLBACK = 'django-insecure-dev-key-crypto-combine-2026'
# Concrete minimum strength check: Django's own startproject generates
# 50-character SECRET_KEY values; shorter keys are rejected outside
# local/test mode.
MIN_SECRET_KEY_LENGTH = 50

SECRET_KEY = os.getenv('SECRET_KEY')
if not SECRET_KEY:
    if LOCAL_DEV_MODE:
        SECRET_KEY = DEV_SECRET_KEY_FALLBACK
    else:
        raise RuntimeError('SECRET_KEY must be configured outside local/test mode.')
elif not LOCAL_DEV_MODE:
    if SECRET_KEY == DEV_SECRET_KEY_FALLBACK:
        raise RuntimeError(
            'SECRET_KEY is the known development fallback; '
            'set a strong secret outside local/test mode.'
        )
    if len(SECRET_KEY) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f'SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters '
            'outside local/test mode.'
        )

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv('CSRF_TRUSTED_ORIGINS', '').split(',')
    if origin.strip()
]

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party
    'rest_framework',
    'django_apscheduler',

    # Local apps
    'apps.core',
    'apps.accounts',
    'apps.exchanges',
    'apps.market_data',
    'apps.risk',
    'apps.execution',
    'apps.strategies',
    'apps.decision',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# Database: SQLite for local development, PostgreSQL for multi-process runtime.
DB_ENGINE = os.getenv('DB_ENGINE', 'sqlite').strip().lower()
if DB_ENGINE in ('postgres', 'postgresql'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('POSTGRES_DB', 'crypto_combine'),
            'USER': os.getenv('POSTGRES_USER', 'crypto_combine'),
            'PASSWORD': os.getenv('POSTGRES_PASSWORD', ''),
            'HOST': os.getenv('POSTGRES_HOST', '127.0.0.1'),
            'PORT': os.getenv('POSTGRES_PORT', '5432'),
            'CONN_MAX_AGE': int(os.getenv('DB_CONN_MAX_AGE', '60')),
            'OPTIONS': {
                'connect_timeout': int(os.getenv('DB_CONNECT_TIMEOUT', '10')),
            },
        }
    }
else:
    # SQLite with WAL mode for local development.
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / os.getenv('DATABASE_PATH', 'db.sqlite3'),
            'OPTIONS': {
                'timeout': 120,  # 120 seconds wait on locks (несколько писателей: воркер, веб, индексация RAG)
            },
        }
    }

# Optional shared cache for multi-process deployments (sessions/messages still
# use the database unless explicitly moved). Redis is not required for SQLite dev.
REDIS_URL = os.getenv('REDIS_URL', '').strip()
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'ru-ru'
TIME_ZONE = os.getenv('NAUTILUS_TIME_ZONE', 'Europe/Moscow')
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage',
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Authentication settings
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'

# Security / field encryption
# FERNET_KEY обязателен в продакшене (ключ шифрования API-секретов вне БД).
# Сгенерировать: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FIELD_ENCRYPTION_KEY = os.getenv('FERNET_KEY', '')
# Fail fast at startup outside local/test mode: stored secrets must not be
# encrypted with a key derived from SECRET_KEY (H-05).
if not LOCAL_DEV_MODE and not FIELD_ENCRYPTION_KEY:
    raise RuntimeError(
        'FERNET_KEY must be configured outside local/test mode '
        '(field encryption key for stored secrets).'
    )

# Logging configuration with live memory buffer for web console
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            'format': '%(message)s'
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
        'live_memory': {
            'class': 'apps.core.logger.LiveMemoryLogHandler',
            'formatter': 'standard',
        },
    },
    'loggers': {
        'apps': {
            'handlers': ['console', 'live_memory'],
            'level': 'INFO',
            'propagate': False,
        },
        'ccxt': {
            'handlers': ['console', 'live_memory'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}
REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        'rest_framework.renderers.BrowsableAPIRenderer',
    ],
}

# Явный opt-in для смены режима единственным администратором.
SINGLE_ADMIN_MODE = os.environ.get('NAUTILUS_SINGLE_ADMIN', '') == 'YES'

# Тесты создают сотни пользователей; production PBKDF2 (1.5M итераций) стоит
# ~1.8 с на каждого и занимает ~13 минут из 16-минутного прогона.
# В тестовом процессе достаточно быстрого hasher'а — стойкость паролей там не проверяется.
if 'test' in sys.argv or 'pytest' in sys.modules:
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
    MDF_CANDLE_WRITER_INTEGRATION_ENABLED = False
    MDF_FUNDING_WRITER_INTEGRATION_ENABLED = False
    MDF_OI_WRITER_INTEGRATION_ENABLED = False
    MDF_DERIV_WRITER_INTEGRATION_ENABLED = False
else:
    def _mdf_flag(name: str) -> bool:
        return os.getenv(name, '0').strip().lower() in ('1', 'true', 'yes', 'on')

    MDF_CANDLE_WRITER_INTEGRATION_ENABLED = _mdf_flag('MDF_CANDLE_WRITER_INTEGRATION_ENABLED')
    MDF_FUNDING_WRITER_INTEGRATION_ENABLED = _mdf_flag('MDF_FUNDING_WRITER_INTEGRATION_ENABLED')
    MDF_OI_WRITER_INTEGRATION_ENABLED = _mdf_flag('MDF_OI_WRITER_INTEGRATION_ENABLED')
    MDF_DERIV_WRITER_INTEGRATION_ENABLED = _mdf_flag('MDF_DERIV_WRITER_INTEGRATION_ENABLED')
