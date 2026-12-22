"""Testes utilitarios PgBouncer (URLs e deteccao)."""
from __future__ import annotations

import os
from unittest import mock

from gestao_equipes.database import (
    append_query_param,
    build_django_pooled_url,
    build_prisma_pooled_url,
    build_prisma_urls,
    django_database_options,
    is_pgbouncer_enabled,
)


def test_is_pgbouncer_enabled_when_urls_differ() -> None:
    env = {
        "DATABASE_URL": "postgresql://x/pooler:6432/db",
        "DATABASE_UNPOOLED_URL": "postgresql://x/postgres:5432/db",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        assert is_pgbouncer_enabled() is True


def test_is_pgbouncer_disabled_when_urls_equal() -> None:
    url = "postgresql://x/maglev:56422/railway"
    env = {
        "DATABASE_URL": url,
        "DATABASE_UNPOOLED_URL": url,
        "PGBOUNCER_ENABLED": "false",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        assert is_pgbouncer_enabled() is False


def test_is_pgbouncer_disabled_by_explicit_flag() -> None:
    env = {
        "DATABASE_URL": "postgresql://x/pooler/db",
        "DATABASE_UNPOOLED_URL": "postgresql://x/direct/db",
        "PGBOUNCER_ENABLED": "false",
    }
    with mock.patch.dict(os.environ, env, clear=True):
        assert is_pgbouncer_enabled() is False


def test_build_prisma_pooled_url_adds_pgbouncer_param() -> None:
    url = "postgresql://u:p@host:5432/db"
    result = build_prisma_pooled_url(url)
    assert "pgbouncer=true" in result


def test_build_django_pooled_url_no_pgbouncer_param() -> None:
    url = "postgres://u:p@host:5432/db"
    result = build_django_pooled_url(url)
    assert result.startswith("postgresql://")
    assert "pgbouncer" not in result


def test_append_query_param_replaces_existing() -> None:
    base = "postgresql://u:p@host/db?schema=sysr"
    result = append_query_param(base, "pgbouncer", "true")
    assert result.count("schema=sysr") == 1
    assert "pgbouncer=true" in result


def test_build_prisma_urls() -> None:
    urls = build_prisma_urls(
        "postgresql://u:p@pooler/db",
        "postgresql://u:p@postgres/db",
        "sysr",
    )
    assert "schema=sysr" in urls["DATABASE_URL"]
    assert "pgbouncer=true" in urls["DATABASE_URL"]
    assert "schema=sysr" in urls["DATABASE_DIRECT_URL"]
    assert "pgbouncer" not in urls["DATABASE_DIRECT_URL"]


def test_django_database_options_omits_public_search_path() -> None:
    with mock.patch.dict(os.environ, {"POSTGRES_SCHEMA": "public"}, clear=True):
        opts_pooled = django_database_options(pooled=True)
        opts_direct = django_database_options(pooled=False)
    assert "options" not in opts_pooled
    assert "options" not in opts_direct
    assert opts_pooled["connect_timeout"] == 10


def test_django_database_options_keeps_non_public_schema_and_validates() -> None:
    with mock.patch.dict(os.environ, {"POSTGRES_SCHEMA": "sysr_app"}, clear=True):
        opts = django_database_options(pooled=True)
    assert opts["options"] == "-c search_path=sysr_app"

    with mock.patch.dict(os.environ, {"POSTGRES_SCHEMA": "public; DROP TABLE x"}, clear=True):
        try:
            django_database_options(pooled=True)
            raise AssertionError("Esperava ValueError para POSTGRES_SCHEMA invalido")
        except ValueError:
            pass


def test_settings_sets_disable_server_side_cursors_inside_databases_default() -> None:
    import importlib
    import gestao_equipes.settings as settings_mod

    env = {
        "DATABASE_URL": "postgresql://u:p@pgbouncer.railway.internal:6432/railway",
        "DATABASE_UNPOOLED_URL": "postgresql://u:p@postgres.railway.internal:5432/railway",
        "DB_CONN_MAX_AGE": "60",
        "POSTGRES_SCHEMA": "public",
    }
    try:
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("PGBOUNCER_ENABLED", None)
            reloaded = importlib.reload(settings_mod)
            default_db = reloaded.DATABASES["default"]
            assert default_db["DISABLE_SERVER_SIDE_CURSORS"] is True
            assert default_db["CONN_MAX_AGE"] == 0
            assert "options" not in default_db["OPTIONS"]
            assert "unpooled" in reloaded.DATABASES
    finally:
        importlib.reload(settings_mod)
