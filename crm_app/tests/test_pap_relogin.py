from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from django.test import SimpleTestCase

from crm_app.services_pap_nio import PAP_NOVO_PEDIDO_URL, PAPNioAutomation


class FakePage:
    def __init__(self) -> None:
        self.url = "https://pap.niointernet.com.br/"
        self.goto_calls: list[str] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def set_default_timeout(self, timeout: int) -> None:
        self.default_timeout = timeout

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url

    def wait_for_timeout(self, timeout: int) -> None:
        self.last_wait = timeout


class FakeContext:
    def __init__(self) -> None:
        self.page = FakePage()
        self.closed = False
        self.storage_paths: list[str] = []

    def close(self) -> None:
        self.closed = True

    def new_page(self) -> FakePage:
        return self.page

    def storage_state(self, *, path: str) -> None:
        self.storage_paths.append(path)


class FakeBrowser:
    def __init__(self) -> None:
        self.new_context_calls: list[dict[str, Any]] = []
        self.new_context_result = FakeContext()
        self.closed = False

    def new_context(self, **kwargs: Any) -> FakeContext:
        self.new_context_calls.append(kwargs)
        return self.new_context_result

    def close(self) -> None:
        self.closed = True


class PAPReloginTests(SimpleTestCase):
    def test_relogin_descarta_contexto_com_cookies_expirados(self) -> None:
        pap = PAPNioAutomation("matricula", "senha")
        contexto_antigo = FakeContext()
        pagina_antiga = contexto_antigo.page
        browser = FakeBrowser()
        pap.browser = browser  # type: ignore[assignment]
        pap.context = contexto_antigo  # type: ignore[assignment]
        pap.page = pagina_antiga  # type: ignore[assignment]
        pap._fechar_modal_sessao_expirada = Mock()  # type: ignore[method-assign]
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
        pap._fazer_login = Mock(  # type: ignore[method-assign]
            return_value=(True, "Login realizado")
        )
        pap._sessao_pap_autenticada = Mock(  # type: ignore[method-assign]
            return_value=True
        )
        pap._esta_no_idp_vtal = Mock(return_value=False)  # type: ignore[method-assign]

        sucesso, mensagem = pap._relogin_pap(
            "https://pap.niointernet.com.br/administrativo/consulta-os"
        )

        self.assertTrue(sucesso)
        self.assertEqual(mensagem, "Sessão restaurada com sucesso.")
        self.assertTrue(pagina_antiga.closed)
        self.assertTrue(contexto_antigo.closed)
        self.assertEqual(len(browser.new_context_calls), 1)
        self.assertNotIn("storage_state", browser.new_context_calls[0])
        self.assertIs(pap.page, browser.new_context_result.page)
        self.assertEqual(
            browser.new_context_result.page.goto_calls,
            [
                "https://pap.niointernet.com.br/",
                "https://pap.niointernet.com.br/administrativo/consulta-os",
            ],
        )

    def test_relogin_suave_no_idp_nao_recria_contexto(self) -> None:
        """STATUS/crédito: 2ª queda no Microsoft reusa o browser (sem novo MFA por wipe)."""
        pap = PAPNioAutomation("TT828421", "senha")
        contexto = FakeContext()
        browser = FakeBrowser()
        pap.browser = browser  # type: ignore[assignment]
        pap.context = contexto  # type: ignore[assignment]
        pap.page = contexto.page  # type: ignore[assignment]
        pap._fechar_modal_sessao_expirada = Mock()  # type: ignore[method-assign]
        pap._esta_no_idp_vtal = Mock(side_effect=[True, False, False])  # type: ignore[method-assign]
        pap._sessao_expirada_detectada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._formulario_login_visivel = Mock(return_value=False)  # type: ignore[method-assign]
        pap._fazer_login = Mock(return_value=(True, "ok"))  # type: ignore[method-assign]
        pap._sessao_pap_autenticada = Mock(return_value=True)  # type: ignore[method-assign]
        pap._persistir_storage_state = Mock()  # type: ignore[method-assign]
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]

        ok, msg = pap._relogin_pap(PAP_NOVO_PEDIDO_URL)

        self.assertTrue(ok)
        self.assertEqual(msg, "Sessão restaurada com sucesso.")
        pap._fazer_login.assert_called_once()
        self.assertEqual(len(browser.new_context_calls), 0)
        self.assertIs(pap.context, contexto)

    def test_relogin_suave_mfa_timeout_nao_dispara_segundo_mfa(self) -> None:
        """Timeout do Authenticator no suave não abre contexto limpo com outro MFA."""
        pap = PAPNioAutomation("TT828421", "senha")
        contexto = FakeContext()
        browser = FakeBrowser()
        pap.browser = browser  # type: ignore[assignment]
        pap.context = contexto  # type: ignore[assignment]
        pap.page = contexto.page  # type: ignore[assignment]
        pap._fechar_modal_sessao_expirada = Mock()  # type: ignore[method-assign]
        pap._esta_no_idp_vtal = Mock(return_value=True)  # type: ignore[method-assign]
        pap._sessao_expirada_detectada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._formulario_login_visivel = Mock(return_value=False)  # type: ignore[method-assign]
        pap._fazer_login = Mock(  # type: ignore[method-assign]
            return_value=(
                False,
                "O Microsoft Authenticator pediu aprovação e ela não chegou a tempo. "
                "O número do Authenticator foi enviado neste WhatsApp.",
            )
        )
        pap._sessao_pap_autenticada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._recriar_contexto_sem_storage = Mock()  # type: ignore[method-assign]

        ok, msg = pap._relogin_pap(PAP_NOVO_PEDIDO_URL)

        self.assertFalse(ok)
        self.assertIn("Authenticator", msg)
        pap._fazer_login.assert_called_once()
        pap._recriar_contexto_sem_storage.assert_not_called()
        self.assertEqual(len(browser.new_context_calls), 0)

    def test_relogin_recarrega_cookies_microsoft_preservados(self) -> None:
        """Evita 2º Authenticator no mesmo fluxo: novo contexto traz o dispositivo MS."""
        with tempfile.TemporaryDirectory() as tmp:
            caminho = Path(tmp) / "pap_session_TT828421.json"
            caminho.write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "name": "ESTSAUTHPERSISTENT",
                                "value": "ms-device",
                                "domain": ".login.microsoftonline.com",
                                "path": "/",
                            },
                            {
                                "name": "pap_jwt",
                                "value": "expirado",
                                "domain": "pap.niointernet.com.br",
                                "path": "/",
                            },
                        ],
                        "origins": [],
                    }
                ),
                encoding="utf-8",
            )
            pap = PAPNioAutomation("TT828421", "senha")
            pap.storage_state_path = str(caminho)
            contexto_antigo = FakeContext()
            browser = FakeBrowser()
            pap.browser = browser  # type: ignore[assignment]
            pap.context = contexto_antigo  # type: ignore[assignment]
            pap.page = contexto_antigo.page  # type: ignore[assignment]
            pap._fechar_modal_sessao_expirada = Mock()  # type: ignore[method-assign]
            pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
            pap._fazer_login = Mock(return_value=(True, "ok"))  # type: ignore[method-assign]
            pap._sessao_pap_autenticada = Mock(return_value=True)  # type: ignore[method-assign]
            pap._esta_no_idp_vtal = Mock(return_value=False)  # type: ignore[method-assign]
            pap._persistir_storage_state = Mock()  # type: ignore[method-assign]

            ok, _ = pap._relogin_pap(PAP_NOVO_PEDIDO_URL)

            self.assertTrue(ok)
            self.assertEqual(len(browser.new_context_calls), 1)
            self.assertEqual(
                browser.new_context_calls[0].get("storage_state"),
                str(caminho),
            )
            salvos = json.loads(caminho.read_text(encoding="utf-8"))
            nomes = {c["name"].lower() for c in salvos.get("cookies") or []}
            self.assertIn("estsauthpersistent", nomes)
            self.assertNotIn("pap_jwt", nomes)

    def test_fechar_sessao_preserva_storage_sem_logout(self) -> None:
        pap = PAPNioAutomation("matricula", "senha")
        contexto = FakeContext()
        pap.browser = FakeBrowser()  # type: ignore[assignment]
        pap.context = contexto  # type: ignore[assignment]
        pap.page = contexto.page  # type: ignore[assignment]
        pap.sessao_iniciada = True
        pap._pap_slot_held = False
        pap._clicar_sair = Mock(return_value=True)  # type: ignore[method-assign]
        pap._invalidar_storage_state = Mock()  # type: ignore[method-assign]
        pap._sessao_pap_autenticada = Mock(return_value=True)  # type: ignore[method-assign]

        pap._fechar_sessao()

        pap._clicar_sair.assert_not_called()
        pap._invalidar_storage_state.assert_not_called()
        self.assertEqual(contexto.storage_paths, [pap.storage_state_path])

    def test_fechar_sessao_nao_persiste_storage_apos_logout(self) -> None:
        pap = PAPNioAutomation("matricula", "senha")
        contexto = FakeContext()
        pap.browser = FakeBrowser()  # type: ignore[assignment]
        pap.context = contexto  # type: ignore[assignment]
        pap.page = contexto.page  # type: ignore[assignment]
        pap.sessao_iniciada = True
        pap._pap_slot_held = False
        pap._clicar_sair = Mock(return_value=True)  # type: ignore[method-assign]
        pap._invalidar_storage_state = Mock()  # type: ignore[method-assign]
        pap._sessao_pap_autenticada = Mock(return_value=False)  # type: ignore[method-assign]

        pap._fechar_sessao(fazer_logout=True)

        pap._clicar_sair.assert_called_once()
        pap._invalidar_storage_state.assert_called_once()
        self.assertEqual(contexto.storage_paths, [])


class PrepararNovoPedidoMfaTests(SimpleTestCase):
    """Recuperação MFA no Novo Pedido (bot) alinhada à Esteira."""

    def _automacao_base(self) -> PAPNioAutomation:
        pap = PAPNioAutomation("TT828421", "senha")
        pap.page = FakePage()  # type: ignore[assignment]
        pap.optimize_for_credit = True
        pap.capture_screenshots = False
        pap._capture_screenshot_falha_etapa1 = Mock()  # type: ignore[method-assign]
        pap._dispensar_modais_novo_pedido = Mock()  # type: ignore[method-assign]
        pap._pagina_senha_expirada = Mock(return_value=False)  # type: ignore[method-assign]
        return pap

    def test_recuperar_idp_chama_relogin_e_reespera_matricula(self) -> None:
        pap = self._automacao_base()
        pap._esta_no_idp_vtal = Mock(return_value=True)  # type: ignore[method-assign]
        pap._sessao_expirada_detectada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._relogin_pap = Mock(return_value=(True, "ok"))  # type: ignore[method-assign]
        pap._esperar_campo_matricula_vendedor = Mock(return_value=True)  # type: ignore[method-assign]

        visivel, erro, restantes = pap._recuperar_se_idp_em_novo_pedido(
            relogins_restantes=2,
            timeout_ms=9000,
            modo_rapido=True,
        )

        self.assertTrue(visivel)
        self.assertIsNone(erro)
        self.assertEqual(restantes, 1)
        pap._relogin_pap.assert_called_once_with(PAP_NOVO_PEDIDO_URL)
        pap._esperar_campo_matricula_vendedor.assert_called_once_with(9000, True)
        pap._dispensar_modais_novo_pedido.assert_called_once()

    def test_preparar_reentra_relogin_apos_menu_ainda_no_microsoft(self) -> None:
        pap = self._automacao_base()
        pap._ja_na_tela_novo_pedido_etapa1 = Mock(return_value=False)  # type: ignore[method-assign]
        pap.garantir_sessao_ativa = Mock(return_value=(True, "ok"))  # type: ignore[method-assign]
        pap._ler_url_atual = Mock(  # type: ignore[method-assign]
            return_value="https://pap.niointernet.com.br/administrativo/novo-pedido"
        )
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
        pap._formulario_login_visivel = Mock(return_value=False)  # type: ignore[method-assign]
        pap._esta_no_idp_vtal = Mock(return_value=False)  # type: ignore[method-assign]
        pap._pagina_parece_auditoria_pedidos = Mock(return_value=False)  # type: ignore[method-assign]
        pap._redirecionar_se_rota_bloqueia_novo_pedido = Mock()  # type: ignore[method-assign]
        pap._clicar_menu_novo_pedido = Mock(return_value=True)  # type: ignore[method-assign]
        pap._query_matricula_vendedor_input = Mock(return_value=object())  # type: ignore[method-assign]
        pap._instalar_listener_vendedores_api = Mock()  # type: ignore[method-assign]
        pap.page.content = Mock(return_value="")  # type: ignore[method-assign]
        pap.page.wait_for_load_state = Mock()  # type: ignore[method-assign]

        # 1ª espera falha sem IdP; após menu ainda no Microsoft → 2º caminho usa helper.
        pap._esperar_campo_matricula_vendedor = Mock(  # type: ignore[method-assign]
            side_effect=[False, False, True]
        )
        pap._sessao_expirada_detectada = Mock(  # type: ignore[method-assign]
            side_effect=[False, True]
        )
        pap._recuperar_se_idp_em_novo_pedido = Mock(  # type: ignore[method-assign]
            side_effect=[
                (False, None, 2),  # após 1ª espera: ainda não no IdP
                (True, None, 1),  # após menu: IdP → relogin + matrícula ok
            ]
        )

        ok, msg = pap._preparar_novo_pedido_etapa1()

        self.assertTrue(ok)
        self.assertEqual(msg, "")
        self.assertEqual(pap._recuperar_se_idp_em_novo_pedido.call_count, 2)
        pap._clicar_menu_novo_pedido.assert_called()
        pap._instalar_listener_vendedores_api.assert_called_once()

    def test_preparar_esgota_relogins_e_mantem_mensagem_microsoft(self) -> None:
        pap = self._automacao_base()
        pap.page.url = "https://login.microsoftonline.com/tenant/saml2"
        pap._ja_na_tela_novo_pedido_etapa1 = Mock(return_value=False)  # type: ignore[method-assign]
        pap.garantir_sessao_ativa = Mock(return_value=(True, "ok"))  # type: ignore[method-assign]
        pap._ler_url_atual = Mock(  # type: ignore[method-assign]
            return_value="https://pap.niointernet.com.br/administrativo/novo-pedido"
        )
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
        pap._formulario_login_visivel = Mock(return_value=False)  # type: ignore[method-assign]
        pap._esta_no_idp_vtal = Mock(return_value=False)  # type: ignore[method-assign]
        pap._pagina_parece_auditoria_pedidos = Mock(return_value=False)  # type: ignore[method-assign]
        pap._redirecionar_se_rota_bloqueia_novo_pedido = Mock()  # type: ignore[method-assign]
        pap._clicar_menu_novo_pedido = Mock(return_value=False)  # type: ignore[method-assign]
        pap._esperar_campo_matricula_vendedor = Mock(return_value=False)  # type: ignore[method-assign]
        pap.page.content = Mock(return_value="")  # type: ignore[method-assign]
        pap.page.wait_for_load_state = Mock()  # type: ignore[method-assign]
        pap._mensagem_falha_etapa1_sem_matricula = Mock(  # type: ignore[method-assign]
            return_value=(
                "Sessão do PAP caiu no login Microsoft ao abrir Novo Pedido "
                "(login=TT828421). Se o celular pediu aprovação, aprove no Authenticator. "
                "A senha não é reenviada."
            )
        )
        # Orçamento esgotado: helper não consegue mais recuperar.
        pap._recuperar_se_idp_em_novo_pedido = Mock(  # type: ignore[method-assign]
            side_effect=[
                (False, None, 1),
                (False, None, 0),
                (False, None, 0),
                (False, None, 0),
                (False, None, 0),
            ]
        )

        ok, msg = pap._preparar_novo_pedido_etapa1()

        self.assertFalse(ok)
        self.assertIn("login Microsoft ao abrir Novo Pedido", msg)
        self.assertGreaterEqual(pap._recuperar_se_idp_em_novo_pedido.call_count, 2)
        pap._mensagem_falha_etapa1_sem_matricula.assert_called_once()
