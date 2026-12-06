"""Testes da renovação preventiva de sessão PAP e do espelho de cache."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.exceptions import SynchronousOnlyOperation
from django.test import SimpleTestCase, override_settings

from crm_app import pap_session_renewal as renew
from crm_app import pap_session_store


_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "pap-session-renewal-tests",
    }
}


@override_settings(
    CACHES=_CACHE,
    PAP_SESSION_RENEW_ENABLED=True,
    PAP_SESSION_RENEW_INTERVAL_MINUTES=45,
    PAP_MFA_RENEW_WHATSAPP="5531999887766, 5531888776655",
)
class PapSessionRenewalTests(SimpleTestCase):
    def setUp(self) -> None:
        renew._ultimo_ciclo_renew_monotonic = 0.0
        renew.marcar_ciclo_renew_executado(0.0)
        renew._ultimo_ciclo_renew_monotonic = 0.0

    def test_telefones_aviso_renew_aceita_varios(self) -> None:
        self.assertEqual(
            renew.telefones_aviso_renew(),
            ["5531999887766", "5531888776655"],
        )

    def test_deve_tentar_renovacao_respeita_intervalo(self) -> None:
        self.assertTrue(renew.deve_tentar_renovacao_no_idle(agora=100.0))
        renew.marcar_ciclo_renew_executado(agora=100.0)
        self.assertFalse(renew.deve_tentar_renovacao_no_idle(agora=200.0))
        # 45 min = 2700s
        self.assertTrue(renew.deve_tentar_renovacao_no_idle(agora=100.0 + 2700.0))

    def test_renovacao_recente_marca_e_pula(self) -> None:
        renew.marcar_renovacao_ok("TT652271")
        self.assertTrue(renew.renovacao_recente("TT652271"))
        self.assertFalse(renew.renovacao_recente("TT000000"))

    @patch("crm_app.pap_session_renewal.renovar_sessao_bo")
    @patch("crm_app.pap_session_renewal._liberar_bo")
    @patch("crm_app.pap_session_renewal._alocar_bo", return_value=True)
    @patch("crm_app.pap_session_renewal.escolher_proximo_bo_para_renovar")
    def test_renovar_pendentes_um_bo(
        self,
        mock_escolher,
        _mock_alocar,
        mock_liberar,
        mock_renovar,
    ) -> None:
        bo = SimpleNamespace(id=3, matricula="TT652271", senha="x")
        mock_escolher.side_effect = [bo, None]
        mock_renovar.return_value = (True, "ok")

        resumo = renew.renovar_sessoes_pap_pendentes(max_bos=1)
        self.assertEqual(resumo["tentados"], 1)
        self.assertEqual(resumo["ok"], 1)
        mock_renovar.assert_called_once_with(bo)
        mock_liberar.assert_called_once_with(bo)

    @patch("crm_app.pap_session_renewal.listar_bos_candidatos")
    def test_pula_bo_com_renovacao_recente(self, mock_listar) -> None:
        mock_listar.return_value = [
            SimpleNamespace(id=1, matricula="TT652271", senha="x", em_uso=False),
        ]
        renew.marcar_renovacao_ok("TT652271")
        self.assertIsNone(renew.escolher_proximo_bo_para_renovar())
        self.assertIsNotNone(
            renew.escolher_proximo_bo_para_renovar(ignorar_recente=True)
        )

    @override_settings(PAP_SESSION_RENEW_ENABLED=False)
    @patch("crm_app.pap_session_renewal.listar_bos_candidatos", return_value=[])
    def test_desligado_nao_renova(self, _mock_listar) -> None:
        resumo = renew.renovar_sessoes_pap_pendentes(max_bos=1)
        self.assertEqual(resumo["tentados"], 0)
        resumo_force = renew.renovar_sessoes_pap_pendentes(max_bos=1, force=True)
        self.assertEqual(resumo_force["tentados"], 0)


@override_settings(CACHES=_CACHE)
class PapSessionStoreCacheThreadTests(SimpleTestCase):
    def test_gravar_cache_em_synchronous_only_usa_thread(self) -> None:
        primaria = tempfile.mkdtemp()
        dados = {"cookies": [{"name": "ESTSAUTHPERSISTENT", "value": "1"}], "origins": []}
        calls = {"n": 0}

        real_set = pap_session_store.cache.set

        def set_flaky(chave, valor, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise SynchronousOnlyOperation("async context")
            return real_set(chave, valor, timeout=timeout)

        with override_settings(PAP_SESSIONS_DIR=primaria, PAP_SESSIONS_FALLBACK_DIRS=""):
            with patch.object(pap_session_store.cache, "set", side_effect=set_flaky):
                self.assertTrue(pap_session_store.gravar_sessao_dados("TT111", dados))
            caminho, origem = pap_session_store.preparar_sessao_para_login("TT111")
            self.assertEqual(origem, "local")
            self.assertTrue(caminho and os.path.isfile(caminho))

            os.remove(caminho)
            caminho2, origem2 = pap_session_store.preparar_sessao_para_login("TT111")
            self.assertEqual(origem2, "cache")
            self.assertTrue(caminho2 and os.path.isfile(caminho2))
            with open(caminho2, encoding="utf-8") as arquivo:
                self.assertEqual(json.load(arquivo)["cookies"][0]["name"], "ESTSAUTHPERSISTENT")


if __name__ == "__main__":
    unittest.main()
