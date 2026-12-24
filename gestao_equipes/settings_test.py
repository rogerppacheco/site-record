"""Settings para testes locais em SQLite (ignora DATABASE_URL do .env)."""

from gestao_equipes.settings import *  # noqa: F403

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'test_db.sqlite3',  # noqa: F405
    }
}
DATABASES.pop('unpooled', None)

# Em testes locais (APIClient/TestCase usa HTTP), evita redirecionamento 301 de HTTPS
SECURE_SSL_REDIRECT = False

# Em testes isolados, evita depender de Redis ou executar FLUSHDB em ambiente real
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'site-record-test-cache',
    }
}
