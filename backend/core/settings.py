import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent.parent / '.env')

BASE_DIR = Path(__file__).resolve().parent.parent


def _split_csv_env(name, default=''):
    raw_value = os.getenv(name, default)
    return [item.strip() for item in raw_value.split(',') if item.strip()]


def _normalise_origin(origin: str) -> str:
    """Ensure an origin has a scheme; default to https:// if missing."""
    o = origin.strip()
    if o and '://' not in o:
        o = 'https://' + o
    return o

SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'dev-insecure-key')
DEBUG = os.getenv('DJANGO_DEBUG', 'True').lower() in ('true', '1', 'yes')
ALLOWED_HOSTS = _split_csv_env('DJANGO_ALLOWED_HOSTS', '*')

INSTALLED_APPS = [
    'corsheaders',
    'api',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

ROOT_URLCONF = 'core.urls'
WSGI_APPLICATION = 'core.wsgi.application'

# No database — using Supabase directly
DATABASES = {}

FRONTEND_URL = os.getenv('FRONTEND_URL', '').rstrip('/')
CORS_ALLOW_ALL_ORIGINS = DEBUG
_cors_allowed_origins = [_normalise_origin(o) for o in _split_csv_env('CORS_ALLOWED_ORIGINS')]
if FRONTEND_URL:
    _cors_allowed_origins.append(_normalise_origin(FRONTEND_URL))
CORS_ALLOWED_ORIGINS = [] if DEBUG else list(dict.fromkeys(o for o in _cors_allowed_origins if o))

SUPABASE_URL = os.getenv('SUPABASE_URL', '')
SUPABASE_KEY = os.getenv('SUPABASE_KEY', '')
CANDIDATE_EVALUATOR_URL = os.getenv('CANDIDATE_EVALUATOR_URL', 'http://localhost:8001')
HARD_BOUND_ANALYZER_URL = os.getenv('HARD_BOUND_ANALYZER_URL', 'http://localhost:7860')
