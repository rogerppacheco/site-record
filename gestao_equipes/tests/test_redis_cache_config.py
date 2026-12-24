"""Testes da configuração de cache RedisCache (DB /1) e fallback DatabaseCache."""
from django.conf import settings
from django.test import SimpleTestCase

from gestao_equipes.settings import _build_redis_cache_url, _resolve_cache_config


class RedisCacheConfigTest(SimpleTestCase):
    def test_build_redis_cache_url_sem_path_define_db_1(self):
        url = _build_redis_cache_url("redis://default:senha123@redis.railway.internal:6379")
        self.assertEqual(url, "redis://default:senha123@redis.railway.internal:6379/1")

    def test_build_redis_cache_url_substitui_db_0_por_1_preservando_query_e_credenciais(self):
        url = _build_redis_cache_url(
            "rediss://user:p%40ss@host.example.com:6380/0?ssl_cert_reqs=none&health_check_interval=30"
        )
        self.assertEqual(
            url,
            "rediss://user:p%40ss@host.example.com:6380/1?ssl_cert_reqs=none&health_check_interval=30",
        )

    def test_build_redis_cache_url_vazia_retorna_vazio(self):
        self.assertEqual(_build_redis_cache_url(""), "")
        self.assertEqual(_build_redis_cache_url("   "), "")

    def test_resolve_cache_config_com_redis_url_usa_redis_cache_db_1(self):
        cfg = _resolve_cache_config(
            redis_url="redis://default:secret@redis.internal:6379/0",
            timeout=1800,
        )
        self.assertEqual(cfg["BACKEND"], "django.core.cache.backends.redis.RedisCache")
        self.assertEqual(cfg["LOCATION"], "redis://default:secret@redis.internal:6379/1")
        self.assertEqual(cfg["KEY_PREFIX"], "site-record-cache")
        self.assertEqual(cfg["TIMEOUT"], 1800)
        self.assertEqual(
            cfg["OPTIONS"],
            {"socket_connect_timeout": 5, "socket_timeout": 5},
        )

    def test_resolve_cache_config_com_cache_url_explicita_preserva_url(self):
        cfg = _resolve_cache_config(
            redis_url="redis://default:secret@redis.internal:6379/0",
            cache_url="redis://default:secret@cache.internal:6379/3",
            timeout=900,
        )
        self.assertEqual(cfg["BACKEND"], "django.core.cache.backends.redis.RedisCache")
        self.assertEqual(cfg["LOCATION"], "redis://default:secret@cache.internal:6379/3")

    def test_resolve_cache_config_sem_redis_faz_fallback_para_database_cache(self):
        cfg = _resolve_cache_config(redis_url="", cache_url="", timeout=1200)
        self.assertEqual(cfg["BACKEND"], "django.core.cache.backends.db.DatabaseCache")
        self.assertEqual(cfg["LOCATION"], "django_cache_table")
        self.assertEqual(cfg["TIMEOUT"], 1200)

    def test_settings_test_usa_locmem_cache(self):
        self.assertEqual(
            settings.CACHES["default"]["BACKEND"],
            "django.core.cache.backends.locmem.LocMemCache",
        )
