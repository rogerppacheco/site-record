"""Testes de afinidade deterministica de login unico e protecao contra falso-negativo no PAP."""

from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import Mock

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from crm_app import pap_session_store
from crm_app.pool_bo_pap import liberar_bo, obter_login_bo
from crm_app.services_pap_nio import PAPNioAutomation
from usuarios.models import CredencialRoboPAP


_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "pap-afinidade-tests",
    }
}


def _state_pap(tag: str) -> dict:
    return {
        "cookies": [
            {
                "name": "pap_session",
                "value": f"jwt-{tag}",
                "domain": "pap.niointernet.com.br",
                "path": "/",
            }
        ],
        "origins": [],
    }


@override_settings(CACHES=_CACHE)
class PoolBoAfinidadeDeterministicaTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        agora = timezone.now()
        self.robo_antigo = CredencialRoboPAP.objects.create(
            funcao="WHATSAPP_BOT",
            matricula="TT100001",
            senha="x",
            ativo=True,
            em_uso=False,
            ultimo_uso=agora - timedelta(hours=5),
        )
        self.robo_quente = CredencialRoboPAP.objects.create(
            funcao="WHATSAPP_BOT",
            matricula="TT100002",
            senha="x",
            ativo=True,
            em_uso=False,
            ultimo_uso=agora - timedelta(minutes=10),
        )

    def test_sem_rotacao_aleatoria_prioriza_sessao_saudavel_e_mais_recente(self) -> None:
        # Grava sessão saudável no cache para TT100002 (mais recente)
        ts_recente = time.time()
        cache.set(
            pap_session_store._chave_cache("TT100002"),
            {"updated_at": ts_recente, "has_pap_auth": True, "state": _state_pap("quente")},
            timeout=300,
        )
        cache.set("pap_session_renewed_at:TT100002", ts_recente, timeout=300)

        # Em 5 chamadas seguidas (alocando e liberando), deve SEMPRE escolher TT100002
        for _ in range(5):
            bo, err = obter_login_bo("5531999991111", tipo_automacao="status")
            self.assertIsNone(err)
            self.assertIsNotNone(bo)
            self.assertEqual(bo.matricula, "TT100002")
            liberar_bo(bo.id, "5531999991111")

    def test_desempate_sem_cache_usa_ultimo_uso_mais_recente(self) -> None:
        bo, err = obter_login_bo("5531999992222", tipo_automacao="credito")
        self.assertIsNone(err)
        self.assertEqual(bo.matricula, "TT100002")
        liberar_bo(bo.id, "5531999992222")


class FakePageEstabilizacao:
    def __init__(self, urls: list[str], *, closed: bool = False) -> None:
        self._urls = list(urls)
        self._idx = 0
        self._closed = closed
        self.waits: list[int] = []

    @property
    def url(self) -> str:
        return self._urls[min(self._idx, len(self._urls) - 1)]

    def is_closed(self) -> bool:
        return self._closed

    def query_selector(self, _sel: str):
        return None

    def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(ms)
        if self._idx < len(self._urls) - 1:
            self._idx += 1

    def close(self) -> None:
        self._closed = True


class FakeContextSimples:
    def close(self) -> None:
        pass


class FakeBrowserSimples:
    def close(self) -> None:
        pass


class ProtecaoFalsoNegativoTests(SimpleTestCase):
    def test_fechar_sessao_nao_invalida_storage_em_erro_transitorio(self) -> None:
        for url_transitoria in ("", "about:blank", "chrome-error://chromewebdata/"):
            with self.subTest(url=url_transitoria):
                pap = PAPNioAutomation("TT828421", "senha")
                pap.page = FakePageEstabilizacao([url_transitoria])  # type: ignore[assignment]
                pap.context = FakeContextSimples()  # type: ignore[assignment]
                pap.browser = FakeBrowserSimples()  # type: ignore[assignment]
                pap.sessao_iniciada = True
                pap._pap_slot_held = False
                pap._sessao_pap_autenticada = Mock(return_value=False)  # type: ignore[method-assign]
                pap._invalidar_storage_state = Mock()  # type: ignore[method-assign]

                pap._fechar_sessao()

                pap._invalidar_storage_state.assert_not_called()

    def test_fechar_sessao_invalida_preservando_ms_quando_caiu_no_idp(self) -> None:
        pap = PAPNioAutomation("TT828421", "senha")
        pap.page = FakePageEstabilizacao(["https://login.microsoftonline.com/tenant/oauth2"])  # type: ignore[assignment]
        pap.context = FakeContextSimples()  # type: ignore[assignment]
        pap.browser = FakeBrowserSimples()  # type: ignore[assignment]
        pap.sessao_iniciada = True
        pap._pap_slot_held = False
        pap._sessao_pap_autenticada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._invalidar_storage_state = Mock()  # type: ignore[method-assign]

        pap._fechar_sessao()

        pap._invalidar_storage_state.assert_called_once_with(preservar_microsoft=True)

    def test_estabilizacao_pos_goto_fast_aguarda_redirect_sso_concluir(self) -> None:
        pap = PAPNioAutomation("TT828421", "senha", optimize_for_credit=True)
        pagina = FakePageEstabilizacao(
            [
                "about:blank",
                "https://login.microsoftonline.com/common/oauth2/authorize",
                "https://pap.niointernet.com.br/administrativo/consulta-os",
            ]
        )
        pap.page = pagina  # type: ignore[assignment]

        pap._aguardar_estabilizacao_pos_goto_fast(max_ms=1500, step_ms=250)

        self.assertEqual(pagina.url, "https://pap.niointernet.com.br/administrativo/consulta-os")
        self.assertTrue(pap._sessao_pap_autenticada())
        self.assertLessEqual(sum(pagina.waits), 1500)
