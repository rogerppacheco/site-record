"""Testes de sincronização Redis com freshness e proteção anti-degradação em pap_session_store."""

from __future__ import annotations

import json
import os
import tempfile
import time

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from crm_app import pap_session_store


_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "pap-session-store-freshness-tests",
    }
}


def _state_pap_valido(tag: str = "novo") -> dict:
    return {
        "cookies": [
            {
                "name": "ESTSAUTHPERSISTENT",
                "value": f"ms-{tag}",
                "domain": ".login.microsoftonline.com",
                "path": "/",
            },
            {
                "name": "pap_session",
                "value": f"jwt-{tag}",
                "domain": "pap.niointernet.com.br",
                "path": "/",
            },
        ],
        "origins": [
            {
                "origin": "https://pap.niointernet.com.br",
                "localStorage": [{"name": "token", "value": f"tok-{tag}"}],
            }
        ],
    }


def _state_degradado_so_ms(tag: str = "ms-only") -> dict:
    return {
        "cookies": [
            {
                "name": "ESTSAUTHPERSISTENT",
                "value": f"ms-{tag}",
                "domain": ".login.microsoftonline.com",
                "path": "/",
            },
        ],
        "origins": [],
    }


@override_settings(CACHES=_CACHE)
class PapSessionStoreFreshnessTests(SimpleTestCase):
    def setUp(self) -> None:
        cache.clear()

    def test_storage_tem_auth_pap_detecta_cookies_ou_localstorage(self) -> None:
        self.assertTrue(pap_session_store._storage_tem_auth_pap(_state_pap_valido()))
        self.assertTrue(
            pap_session_store._storage_tem_auth_pap(
                {
                    "cookies": [],
                    "origins": [
                        {
                            "origin": "https://pap.niointernet.com.br",
                            "localStorage": [{"name": "auth", "value": "1"}],
                        }
                    ],
                }
            )
        )
        self.assertFalse(pap_session_store._storage_tem_auth_pap(_state_degradado_so_ms()))
        self.assertFalse(pap_session_store._storage_tem_auth_pap({}))
        self.assertFalse(pap_session_store._storage_tem_auth_pap(None))

    def test_leitura_retrocompativel_formato_legado_dict_puro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(PAP_SESSIONS_DIR=tmp, PAP_SESSIONS_FALLBACK_DIRS=""):
                # Grava diretamente no cache no formato legado (sem chave "state").
                legado = _state_pap_valido("legado")
                cache.set(pap_session_store._chave_cache("TT9001"), legado, timeout=300)

                caminho, origem, updated_at = pap_session_store.preparar_sessao_com_metadados("TT9001")
                self.assertEqual(origem, "cache")
                self.assertIsNotNone(caminho)
                self.assertTrue(os.path.isfile(caminho))
                self.assertGreater(updated_at, 0.0)
                lido = json.loads(open(caminho, encoding="utf-8").read())
                self.assertEqual(lido["cookies"][1]["value"], "jwt-legado")

    def test_redis_mais_novo_vence_arquivo_local_de_16_dias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(PAP_SESSIONS_DIR=tmp, PAP_SESSIONS_FALLBACK_DIRS=""):
                primario = pap_session_store.caminho_sessao("TT833888")
                velho = _state_pap_valido("velho-16d")
                with open(primario, "w", encoding="utf-8") as fh:
                    json.dump(velho, fh)
                mtime_16d = time.time() - (16 * 86400)
                os.utime(primario, (mtime_16d, mtime_16d))

                # Outro serviço gravou sessão mais nova no Redis.
                ts_novo = time.time()
                cache.set(
                    pap_session_store._chave_cache("TT833888"),
                    {
                        "updated_at": ts_novo,
                        "has_pap_auth": True,
                        "state": _state_pap_valido("fresco-redis"),
                    },
                    timeout=300,
                )

                caminho, origem, updated_at = pap_session_store.preparar_sessao_com_metadados("TT833888")
                self.assertEqual(origem, "cache")
                self.assertEqual(caminho, primario)
                self.assertAlmostEqual(updated_at, ts_novo, delta=2.0)
                lido = json.loads(open(primario, encoding="utf-8").read())
                self.assertEqual(lido["cookies"][1]["value"], "jwt-fresco-redis")

    def test_disco_degradado_so_ms_substituido_por_redis_integro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(PAP_SESSIONS_DIR=tmp, PAP_SESSIONS_FALLBACK_DIRS=""):
                primario = pap_session_store.caminho_sessao("TT652271")
                with open(primario, "w", encoding="utf-8") as fh:
                    json.dump(_state_degradado_so_ms("disco-1686b"), fh)
                # Mesmo que o arquivo degradado no disco tenha mtime MAIS NOVO que o Redis,
                # o Redis íntegro (has_pap_auth=True) deve vencer.
                ts_redis = time.time() - 3600
                cache.set(
                    pap_session_store._chave_cache("TT652271"),
                    {
                        "updated_at": ts_redis,
                        "has_pap_auth": True,
                        "state": _state_pap_valido("redis-integro"),
                    },
                    timeout=300,
                )

                caminho, origem, _ts = pap_session_store.preparar_sessao_com_metadados("TT652271")
                self.assertEqual(origem, "cache")
                self.assertEqual(caminho, primario)
                lido = json.loads(open(primario, encoding="utf-8").read())
                self.assertTrue(pap_session_store._storage_tem_auth_pap(lido))
                self.assertEqual(lido["cookies"][1]["value"], "jwt-redis-integro")

    def test_bloqueia_sobrescrita_degradada_sobre_redis_saudavel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(PAP_SESSIONS_DIR=tmp, PAP_SESSIONS_FALLBACK_DIRS=""):
                # 1) Grava sessão PAP saudável no disco e no Redis.
                self.assertTrue(
                    pap_session_store.gravar_sessao_dados("TT828421", _state_pap_valido("saudavel"))
                )
                meta_antes = pap_session_store.obter_metadados_sessao_cache("TT828421")
                self.assertIsNotNone(meta_antes)
                self.assertTrue(meta_antes["has_pap_auth"])

                # 2) Tentativa de gravar estado degradado (só Microsoft) deve ser bloqueada no Redis.
                ok_cache = pap_session_store._gravar_cache("TT828421", _state_degradado_so_ms())
                self.assertFalse(ok_cache)

                # Redis continua íntegro com a sessão saudável original.
                env = pap_session_store._ler_envelope_cache("TT828421")
                self.assertIsNotNone(env)
                self.assertTrue(env["has_pap_auth"])
                self.assertEqual(env["state"]["cookies"][1]["value"], "jwt-saudavel")
