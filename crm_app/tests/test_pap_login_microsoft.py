"""Login Microsoft do PAP: uma senha, aviso ao BO, sem nova tentativa."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from crm_app.pap_login_microsoft import (
    classificar_tela_microsoft,
    email_acesso_microsoft,
    extrair_numero_mfa,
    storage_so_dispositivo_microsoft,
)
from crm_app.pap_mfa_aviso import (
    limpar_aviso_mfa,
    limpar_tela_login,
    listar_avisos_mfa,
    mensagem_aviso_mfa,
    mensagem_aviso_mfa_whatsapp,
    obter_tela_login_b64,
    publicar_aviso_mfa,
    publicar_tela_login,
    usuario_ve_aviso_mfa,
)
from crm_app import pap_session_store
from crm_app.pap_mfa_aviso_api import pap_mfa_pendente_view
from crm_app.services_pap_nio import PAPNioAutomation

_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "pap-mfa-testes",
    }
}


class EmailMicrosoftTests(SimpleTestCase):
    def test_coloca_matricula_antes_do_arroba(self) -> None:
        self.assertEqual(
            email_acesso_microsoft("TT123456"),
            "TT123456@vtalcorp.onmicrosoft.com",
        )

    def test_nao_duplica_dominio(self) -> None:
        self.assertEqual(
            email_acesso_microsoft("TT123456@vtalcorp.onmicrosoft.com"),
            "TT123456@vtalcorp.onmicrosoft.com",
        )


class ClassificarTelaTests(SimpleTestCase):
    def test_senha_oculta_na_primeira_tela_nao_conta(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto="Sign in\nEmail, phone, or Skype",
            email_visivel=True,
            senha_visivel=False,
        )
        self.assertEqual(estado, "email")

    def test_campo_de_senha_no_html_nao_pula_o_email(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto=(
                "Entrar\n"
                "Insira um endereço de email, número de telefone ou nome Skype válido.\n"
                "Avançar"
            ),
            email_visivel=True,
            senha_visivel=True,
        )
        self.assertEqual(estado, "email")

    def test_manter_conectado(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto="Permanecer conectado?\nManter conectado",
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "kmsi")

    def test_continuar_conectado_e_a_mesma_pergunta(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto=(
                "Continuar conectado?\n"
                "Faça isso para reduzir o número de vezes que será solicitado a entrar.\n"
                "Não mostrar isso novamente"
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "kmsi")

    def test_lembrar_dispositivo_conta_como_authenticator(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto=(
                "Aprovar solicitação de entrada\n"
                "82\n"
                "Não perguntar novamente por 14 dias"
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "mfa")

    def test_tela_fido_face_pin(self) -> None:
        estado = classificar_tela_microsoft(
            url=(
                "https://login.microsoft.com/tenant/bridge/fido"
                "?cancelUrl=https%3a%2f%2flogin.microsoftonline.com%2ftenant"
            ),
            texto=(
                "Detecção Facial, impressão digital, PIN ou chave de segurança\n"
                "Seu dispositivo abrirá uma janela de segurança."
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "fido")

    def test_cookie_persistente_fica_e_sessao_do_pap_sai(self) -> None:
        filtrado = storage_so_dispositivo_microsoft({
            "cookies": [
                {
                    "name": "ESTSAUTHPERSISTENT",
                    "domain": ".login.microsoftonline.com",
                    "value": "dispositivo",
                },
                {
                    "name": "esctx",
                    "domain": ".login.microsoftonline.com",
                    "value": "tentativa",
                },
                {
                    "name": "sessionid",
                    "domain": "pap.niointernet.com.br",
                    "value": "pap",
                },
            ],
            "origins": [
                {"origin": "https://pap.niointernet.com.br", "localStorage": []},
                {
                    "origin": "https://login.microsoftonline.com",
                    "localStorage": [{"name": "a", "value": "b"}],
                },
            ],
        })
        self.assertIsNotNone(filtrado)
        self.assertEqual(
            [cookie["name"] for cookie in filtrado["cookies"]],
            ["ESTSAUTHPERSISTENT"],
        )
        self.assertEqual(
            filtrado["origins"][0]["origin"],
            "https://login.microsoftonline.com",
        )

    def test_sem_cookie_persistente_nao_guarda_o_resto(self) -> None:
        self.assertIsNone(
            storage_so_dispositivo_microsoft({
                "cookies": [
                    {"name": "esctx", "domain": ".login.microsoftonline.com", "value": "x"},
                ],
                "origins": [],
            })
        )

    def test_numero_do_authenticator(self) -> None:
        texto = "Aprovar uma solicitação\n82"
        self.assertEqual(extrair_numero_mfa(texto), "82")
        self.assertEqual(
            extrair_numero_mfa("Approve a request on Microsoft Authenticator 31"),
            "31",
        )
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto=texto,
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "mfa")

    def test_tela_fido_rosto_ou_impressao(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/common/login",
            texto=(
                "Vamos tentar fazer a verificação de outra maneira\n"
                "Rosto ou impressão digital\n"
                "Seu dispositivo abrirá uma janela de segurança."
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "fido")

    def test_senha_recusada_interrompe(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto="Your account or password is incorrect",
            email_visivel=False,
            senha_visivel=True,
        )
        self.assertEqual(estado, "erro_credencial")

    def test_qr_code_de_cadastro_nao_e_aprovacao(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto="Mantenha sua conta segura\nEscaneie o código QR",
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "cadastro")

    def test_pos_authenticator_vamos_manter_conta_e_cadastro_nao_mfa(self) -> None:
        """Tela real do #1162: após aprovar, Microsoft pede outro método com Agora não."""
        texto = (
            "tt652271@vtalcorp.onmicrosoft.com "
            "Vamos manter sua conta segura "
            "Ajudaremos você a configurar outra forma de verificar sua identidade. "
            "Agora não Termos de uso Privacidade e cookies"
        )
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/common/SAS/ProcessAuth",
            texto=texto,
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "cadastro")
        # Continua MFA puro (Authenticator), sem a tela de segurança opcional.
        estado_mfa = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/login",
            texto=(
                "Aprovar solicitação de entradas "
                "Abra o aplicativo Authenticator e aprove a solicitação. "
                "Insira o número, se solicitado. 93"
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado_mfa, "mfa")

    def test_escolha_forma_de_entrar_nao_e_mfa_ainda(self) -> None:
        """Lista Authenticator/senha — precisa clicar no método antes do número."""
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto=(
                "Escolha uma forma de entrar "
                "Aprovar uma solicitação em meu aplicativo Microsoft Authenticator "
                "Usar minha senha"
            ),
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "escolher_metodo")


class _CaixaNaoMostrar:
    def __init__(self) -> None:
        self.marcado = False
        self.eventos: list[str] = []

    def is_visible(self) -> bool:
        return True

    def is_checked(self) -> bool:
        return self.marcado

    def check(self) -> None:
        self.marcado = True
        self.eventos.append("marcou")


class _Campo:
    def __init__(self, visivel: bool, texto: str = "") -> None:
        self._visivel = visivel
        self._texto = texto

    def is_visible(self) -> bool:
        return self._visivel

    def inner_text(self) -> str:
        return self._texto

    def is_checked(self) -> bool:
        return False

    def check(self) -> None:
        return None


class _LocatorTexto:
    def __init__(self, pagina: "_PaginaMicrosoft", seletor: str) -> None:
        self._pagina = pagina
        self._seletor = seletor
        self.first = self

    def count(self) -> int:
        baixo = (self._seletor or "").lower()
        texto = (self._pagina.texto or "").lower()
        if "agora não" in baixo or "agora nao" in baixo or "not now" in baixo:
            return 1 if ("agora não" in texto or "agora nao" in texto or "not now" in texto) else 0
        return 0

    def is_visible(self, timeout: int = 0) -> bool:
        return self.count() > 0

    def click(self, timeout: int = 0, force: bool = False) -> None:
        self._pagina.clicks.append(self._seletor)
        if self._pagina.fase == "cadastro_pular":
            self._pagina.url = "https://pap.niointernet.com.br/administrativo/consulta-os"
            self._pagina.texto = "Consulta"
            self._pagina.fase = "pap"


class _PaginaMicrosoft:
    def __init__(self) -> None:
        self.url = "https://login.microsoftonline.com/tenant/saml2"
        self.texto = "Sign in"
        self.email_visivel = True
        self.senha_visivel = False
        self.fills: list[tuple[str, str]] = []
        self.valores: dict[str, str] = {}
        self.clicks: list[str] = []
        self.fase = "email"
        self._esperas_mfa = 0
        self.caixa_nao_mostrar = None
        self.avaliou_nao_mostrar = False
        self.mfa_vai_para_cadastro = False

    def inner_text(self, _seletor: str) -> str:
        return self.texto

    def locator(self, seletor: str) -> _LocatorTexto:
        return _LocatorTexto(self, seletor)

    def get_by_text(self, padrao, exact: bool = False) -> _LocatorTexto:
        return _LocatorTexto(self, getattr(padrao, "pattern", str(padrao)))

    def query_selector(self, seletor: str):
        if seletor == 'input[name="loginfmt"]':
            return _Campo(self.email_visivel)
        if seletor == 'input[name="passwd"]':
            return _Campo(self.senha_visivel)
        if seletor == "#idRichContext_DisplaySign":
            return None
        if seletor == "#KmsiCheckboxField":
            return self.caixa_nao_mostrar
        if seletor == "input[name='DontShowAgain']":
            return None
        return None

    def evaluate(self, script: str):
        baixo = (script or "").lower()
        if any(
            trecho in baixo
            for trecho in (
                "não perguntar",
                "nao perguntar",
                "dont ask",
                "don't ask",
                "não mostrar",
                "nao mostrar",
                "dont show",
                "don't show",
            )
        ):
            self.avaliou_nao_mostrar = True
            return True
        if "displaysign" in baixo or "fontSize" in script:
            return ""
        return True

    def fill(self, seletor: str, valor: str, timeout: int = 0) -> None:
        self.fills.append((seletor, valor))
        self.valores[seletor] = valor
        if "passwd" in seletor and self.fase == "erro":
            return None

    def input_value(self, seletor: str) -> str:
        return self.valores.get(seletor, "")

    def click(self, seletor: str, timeout: int = 0) -> None:
        self.clicks.append(seletor)
        if self.fase == "email" and seletor == "#idSIButton9":
            self.fase = "senha"
            self.texto = "Enter password"
            self.email_visivel = False
            self.senha_visivel = True
            return None
        if self.fase == "senha" and seletor == "#idSIButton9":
            self.fase = "mfa"
            self.texto = "Approve a request on Microsoft Authenticator\n82"
            self.senha_visivel = False
            return None
        if self.fase == "erro" and seletor == "#idSIButton9":
            self.texto = "Your account or password is incorrect"
            self.senha_visivel = True
            return None
        if self.fase == "kmsi" and seletor == "#idSIButton9":
            self.url = "https://pap.niointernet.com.br/administrativo/novo-pedido"
            self.texto = "Novo pedido"
            return None

    def wait_for_timeout(self, _timeout: int) -> None:
        if self.fase != "mfa":
            return None
        self._esperas_mfa += 1
        if self._esperas_mfa >= 2:
            if self.mfa_vai_para_cadastro:
                self.url = "https://login.microsoftonline.com/common/SAS/ProcessAuth"
                self.texto = (
                    "Vamos manter sua conta segura "
                    "Ajudaremos você a configurar outra forma de verificar sua identidade. "
                    "Agora não"
                )
                self.fase = "cadastro_pular"
                return None
            self.url = "https://pap.niointernet.com.br/administrativo/consulta-os"
            self.texto = "Consulta"
            self.fase = "pap"


@override_settings(CACHES=_CACHE)
class LoginMicrosoftSemRepetirSenhaTests(SimpleTestCase):
    def tearDown(self) -> None:
        limpar_aviso_mfa()

    def test_mfa_marca_nao_perguntar_de_novo(self) -> None:
        pagina = _PaginaMicrosoft()
        caixa = _CaixaNaoMostrar()
        consulta_original = pagina.query_selector

        def query(seletor: str):
            if seletor == "#idChkBx_SAOTCAS_TD":
                return caixa
            return consulta_original(seletor)

        pagina.query_selector = query  # type: ignore[method-assign]
        pap = PAPNioAutomation("TT833888", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5

        ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertTrue(caixa.marcado)
        self.assertFalse(pagina.avaliou_nao_mostrar)

    def test_falha_de_sessao_preserva_o_dispositivo(self) -> None:
        import json
        import os
        import tempfile

        pap = PAPNioAutomation("TT833888", "senha-teste")
        pasta = tempfile.mkdtemp()
        caminho = os.path.join(pasta, "pap_session_TT833888.json")
        pap.storage_state_path = caminho
        with open(caminho, "w", encoding="utf-8") as arquivo:
            json.dump(
                {
                    "cookies": [
                        {
                            "name": "ESTSAUTHPERSISTENT",
                            "domain": ".login.microsoftonline.com",
                            "value": "dispositivo",
                        },
                        {
                            "name": "sessionid",
                            "domain": "pap.niointernet.com.br",
                            "value": "pap",
                        },
                    ],
                    "origins": [],
                },
                arquivo,
            )

        pap._invalidar_storage_state(preservar_microsoft=True)

        with open(caminho, encoding="utf-8") as arquivo:
            dados = json.load(arquivo)
        self.assertEqual(
            [cookie["name"] for cookie in dados["cookies"]],
            ["ESTSAUTHPERSISTENT"],
        )
        pap._invalidar_storage_state()
        self.assertFalse(os.path.exists(caminho))

    def test_uma_senha_aviso_e_reconhece_aprovacao(self) -> None:
        pap = PAPNioAutomation("TT123456", "senha-teste")
        pap.page = _PaginaMicrosoft()  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5

        ok, msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertIn("sucesso", msg.lower())
        senhas = [valor for seletor, valor in pap.page.fills if "passwd" in seletor]
        self.assertEqual(senhas, ["senha-teste"])
        self.assertEqual(
            [valor for seletor, valor in pap.page.fills if "loginfmt" in seletor],
            ["TT123456@vtalcorp.onmicrosoft.com"],
        )
        self.assertNotIn("#idBtn_Back", pap.page.clicks)
        self.assertEqual(listar_avisos_mfa(), [])
        pap._capture_screenshot.assert_called()

    def test_pos_mfa_clica_agora_nao_e_segue(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.mfa_vai_para_cadastro = True
        pap = PAPNioAutomation("TT652271", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5

        with self.assertLogs("crm_app.services_pap_nio", level="INFO") as logs:
            ok, msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertIn("sucesso", msg.lower())
        self.assertTrue(
            any("Agora não" in clique or "agora não" in clique.lower() for clique in pagina.clicks)
        )
        self.assertTrue(any("Agora não" in linha for linha in logs.output))
        self.assertEqual(listar_avisos_mfa(), [])

    def test_campo_senha_visivel_no_email_nao_aperta_avancar_vazio(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.senha_visivel = True
        pagina.texto = "Entrar\nEmail, telefone ou Skype"
        pap = PAPNioAutomation("TT398861", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5

        ok, msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertIn("sucesso", msg.lower())
        self.assertEqual(
            [valor for seletor, valor in pagina.fills if "loginfmt" in seletor],
            ["TT398861@vtalcorp.onmicrosoft.com"],
        )
        self.assertEqual(
            [valor for seletor, valor in pagina.fills if "passwd" in seletor],
            ["senha-teste"],
        )
        self.assertLess(
            pagina.fills.index(("input[name=\"loginfmt\"]", "TT398861@vtalcorp.onmicrosoft.com")),
            pagina.fills.index(("input[name=\"passwd\"]", "senha-teste")),
        )

    def test_senha_recusada_nao_reenvia(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.fase = "senha"
        pagina.texto = "Enter password"
        pagina.email_visivel = False
        pagina.senha_visivel = True

        original_click = pagina.click

        def click(seletor: str, timeout: int = 0) -> None:
            if seletor == "#idSIButton9":
                pagina.clicks.append(seletor)
                pagina.fase = "erro"
                pagina.texto = "Your account or password is incorrect"
                return None
            original_click(seletor, timeout)

        pagina.click = click  # type: ignore[method-assign]
        pap = PAPNioAutomation("TT9", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._mfa_espera_segundos = 2

        ok, msg = pap._fazer_login_microsoft()

        self.assertFalse(ok)
        self.assertIn("não bloquear", msg)
        self.assertEqual(
            [valor for seletor, valor in pagina.fills if "passwd" in seletor],
            ["senha-teste"],
        )

    def test_manter_conectado_clica_sim(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.fase = "kmsi"
        pagina.texto = "Stay signed in"
        pagina.email_visivel = False
        pagina.senha_visivel = False
        pap = PAPNioAutomation("TT9", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._mfa_espera_segundos = 3

        ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertIn("#idSIButton9", pagina.clicks)
        self.assertNotIn("#idBtn_Back", pagina.clicks)
        self.assertEqual(pagina.fills, [])

    def test_continuar_conectado_marca_caixa_e_clica_sim(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.fase = "kmsi"
        pagina.texto = "Continuar conectado?\nNão mostrar isso novamente"
        pagina.email_visivel = False
        pagina.senha_visivel = False
        caixa = _CaixaNaoMostrar()
        pagina.caixa_nao_mostrar = caixa
        pap = PAPNioAutomation("TT398861", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._mfa_espera_segundos = 3

        ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertTrue(caixa.marcado)
        self.assertEqual(caixa.eventos, ["marcou"])
        self.assertEqual(pagina.clicks, ["#idSIButton9"])
        self.assertNotIn("#idBtn_Back", pagina.clicks)
        self.assertFalse(pagina.avaliou_nao_mostrar)

    def test_continuar_conectado_acha_caixa_pelo_texto(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.fase = "kmsi"
        pagina.texto = "Continuar conectado?\nNão mostrar isso novamente"
        pagina.email_visivel = False
        pagina.senha_visivel = False
        pap = PAPNioAutomation("TT398861", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._mfa_espera_segundos = 3

        ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertTrue(pagina.avaliou_nao_mostrar)
        self.assertEqual(pagina.clicks, ["#idSIButton9"])
        self.assertNotIn("#idBtn_Back", pagina.clicks)

    def test_redirect_durante_formulario_antigo_segue_na_microsoft(self) -> None:
        pap = PAPNioAutomation("TT713110", "senha-teste")
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
        pap._esperar_tipo_login = Mock(return_value="vtal")  # type: ignore[method-assign]
        pap._deve_login_microsoft = Mock(return_value=False)  # type: ignore[method-assign]
        pap._pagina_senha_expirada = Mock(return_value=False)  # type: ignore[method-assign]
        pap._fazer_login_microsoft = Mock(  # type: ignore[method-assign]
            return_value=(True, "Login realizado com sucesso!")
        )

        class Pagina:
            url = "https://pap.niointernet.com.br/"

            def content(self) -> str:
                return ""

            def wait_for_selector(self, *_args, **_kwargs) -> None:
                raise Exception(
                    'Timeout 10000ms exceeded. navigated to '
                    '"https://login.microsoftonline.com/tenant/saml2"'
                )

            def wait_for_timeout(self, _timeout: int) -> None:
                return None

        pap.page = Pagina()  # type: ignore[assignment]
        ok, msg = pap._fazer_login()

        self.assertTrue(ok)
        self.assertIn("sucesso", msg.lower())
        pap._fazer_login_microsoft.assert_called_once()

    def test_tela_parada_registra_e_recarrega_uma_vez(self) -> None:
        pagina = _PaginaMicrosoft()
        pagina.texto = ""
        pagina.email_visivel = False
        pagina.url = "https://login.microsoftonline.com/tenant/saml2?sso_reload=true"
        gotos: list[str] = []

        def goto(url: str, **_kwargs) -> None:
            gotos.append(url)
            pagina.url = "https://login.microsoftonline.com/tenant/saml2"
            pagina.texto = "Sign in"
            pagina.email_visivel = True

        pagina.goto = goto  # type: ignore[attr-defined]
        pap = PAPNioAutomation("TT713110", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._publicar_tela_login = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5
        pap._login_parado_diag_s = 0.05
        pap._login_parado_reload_s = 0.1

        with self.assertLogs("crm_app.services_pap_nio", level="WARNING") as logs:
            ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertEqual(len(gotos), 1)
        pap._publicar_tela_login.assert_called()
        self.assertTrue(
            any("nao_reconhecida" in linha or "não reconhecida" in linha for linha in logs.output)
        )

    def test_tipo_de_conta_escolhe_corporativa(self) -> None:
        texto = (
            "Estamos com problemas para localizar sua conta. Que tipo de conta deseja usar?\n"
            "Conta corporativa ou de estudante\nCriado por seu departamento de TI\n"
            "tt713110@vtalcorp.onmicrosoft.com\nConta pessoal\nCriado por você"
        )
        self.assertEqual(
            classificar_tela_microsoft(
                url="https://login.microsoftonline.com/tenant/saml2?sso_reload=true",
                texto=texto,
                email_visivel=False,
                senha_visivel=False,
            ),
            "tipo_conta",
        )
        pagina = _PaginaMicrosoft()
        pagina.texto = texto
        pagina.email_visivel = False
        consulta_original = pagina.query_selector
        pagina.query_selector = (  # type: ignore[method-assign]
            lambda s: _Campo(True) if s == "#aadTile" and pagina.texto == texto else consulta_original(s)
        )
        clique_original = pagina.click

        def click(seletor: str, timeout: int = 0) -> None:
            if seletor == "#aadTile":
                pagina.clicks.append(seletor)
                pagina.url = "https://pap.niointernet.com.br/administrativo/historico"
                pagina.texto = "Histórico"
                return None
            clique_original(seletor, timeout)

        pagina.click = click  # type: ignore[method-assign]
        pap = PAPNioAutomation("TT713110", "senha-teste")
        pap.page = pagina  # type: ignore[assignment]
        pap._mfa_espera_segundos = 3

        ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        self.assertEqual(pagina.clicks, ["#aadTile"])
        self.assertEqual(pagina.fills, [])

    def test_escolha_uma_conta(self) -> None:
        estado = classificar_tela_microsoft(
            url="https://login.microsoftonline.com/tenant/saml2",
            texto="Escolha uma conta\nUsar outra conta",
            email_visivel=False,
            senha_visivel=False,
        )
        self.assertEqual(estado, "escolher_conta")

    def test_fazer_login_desvia_para_microsoft_sem_repetir(self) -> None:
        pap = PAPNioAutomation("TT9", "senha-teste")
        pap._aguardar_pagina_estavel = Mock()  # type: ignore[method-assign]
        pap._deve_login_microsoft = Mock(return_value=True)  # type: ignore[method-assign]
        pap._fazer_login_microsoft = Mock(return_value=(False, "aguarde o celular"))  # type: ignore[method-assign]

        ok, msg = pap._fazer_login()

        self.assertFalse(ok)
        self.assertEqual(msg, "aguarde o celular")
        pap._fazer_login_microsoft.assert_called_once()


@override_settings(CACHES=_CACHE)
class AvisoBoConectadoTests(SimpleTestCase):
    def tearDown(self) -> None:
        limpar_aviso_mfa()

    def test_mensagem_nao_pede_confirmacao_no_crm(self) -> None:
        texto = mensagem_aviso_mfa("TT123456", "82")
        self.assertIn("TT123456", texto)
        self.assertIn("82", texto)
        self.assertIn("segue sozinho", texto)

    def test_mensagem_whatsapp_destaca_numero(self) -> None:
        texto = mensagem_aviso_mfa_whatsapp("TT652271", "18")
        self.assertIn("TT652271", texto)
        self.assertIn("*18*", texto)
        self.assertIn("Authenticator", texto)

    def test_foto_da_tela_fica_disponivel_para_o_modal(self) -> None:
        publicar_tela_login("historico-73", b"foto-jpeg")
        self.assertEqual(
            obter_tela_login_b64("historico-73"),
            "Zm90by1qcGVn",
        )
        limpar_tela_login("historico-73")
        self.assertEqual(obter_tela_login_b64("historico-73"), "")

    def test_so_bo_conectado_ve_o_aviso(self) -> None:
        bo = SimpleNamespace(is_authenticated=True, is_staff=False, is_superuser=False, senha_pap="x")
        vendedor = SimpleNamespace(is_authenticated=True, is_staff=False, is_superuser=False, senha_pap="")
        self.assertTrue(usuario_ve_aviso_mfa(bo))
        self.assertFalse(usuario_ve_aviso_mfa(vendedor))
        self.assertFalse(usuario_ve_aviso_mfa(AnonymousUser()))

        publicar_aviso_mfa("TT123456", "82")
        fabrica = APIRequestFactory()
        pedido_bo = fabrica.get("/api/crm/pap/mfa-pendente/")
        force_authenticate(pedido_bo, user=bo)
        corpo = pap_mfa_pendente_view(pedido_bo)
        self.assertEqual(corpo.status_code, 200)
        self.assertEqual(corpo.data["pendentes"][0]["matricula"], "TT123456")

        pedido_vendedor = fabrica.get("/api/crm/pap/mfa-pendente/")
        force_authenticate(pedido_vendedor, user=vendedor)
        corpo_vendedor = pap_mfa_pendente_view(pedido_vendedor)
        self.assertEqual(corpo_vendedor.data["pendentes"], [])

    def test_bot_envia_numero_mfa_no_whatsapp(self) -> None:
        from unittest.mock import patch

        pap = PAPNioAutomation(
            "TT652271",
            "senha-teste",
            telefone_aviso_mfa="5511999998888",
        )
        pap.page = _PaginaMicrosoft()  # type: ignore[assignment]
        pap._capture_screenshot = Mock()  # type: ignore[method-assign]
        pap._mfa_espera_segundos = 5

        with patch(
            "crm_app.pap_mfa_aviso.enviar_aviso_mfa_whatsapp",
            return_value=True,
        ) as aviso_wa:
            ok, _msg = pap._fazer_login_microsoft()

        self.assertTrue(ok)
        aviso_wa.assert_called()
        args = aviso_wa.call_args[0]
        self.assertEqual(args[0], "5511999998888")
        self.assertEqual(args[1], "TT652271")
        self.assertEqual(args[2], "82")


@override_settings(CACHES=_CACHE)
class SessaoCompartilhadaEntreAutomacoesTests(SimpleTestCase):
    def test_cache_permite_reuso_entre_dirs(self) -> None:
        import json
        import os
        import tempfile

        from django.test import override_settings

        primaria = tempfile.mkdtemp()
        secundaria = tempfile.mkdtemp()
        dados = {
            "cookies": [
                {
                    "name": "ESTSAUTHPERSISTENT",
                    "domain": ".login.microsoftonline.com",
                    "value": "ok",
                }
            ],
            "origins": [],
        }

        with override_settings(
            PAP_SESSIONS_DIR=primaria,
            PAP_SESSIONS_FALLBACK_DIRS=secundaria,
            CACHES=_CACHE,
        ):
            self.assertTrue(pap_session_store.gravar_sessao_dados("TT652271", dados))
            caminho_sec = pap_session_store.caminho_sessao("TT652271", secundaria)
            self.assertTrue(os.path.isfile(caminho_sec))

            # Simula outro serviço: só tem o cache, sem arquivo local.
            os.remove(pap_session_store.caminho_sessao("TT652271", primaria))
            os.remove(caminho_sec)
            caminho, origem = pap_session_store.preparar_sessao_para_login("TT652271")
            self.assertEqual(origem, "cache")
            self.assertTrue(caminho and os.path.isfile(caminho))
            with open(caminho, encoding="utf-8") as arquivo:
                restaurado = json.load(arquivo)
            self.assertEqual(
                restaurado["cookies"][0]["name"],
                "ESTSAUTHPERSISTENT",
            )

            caminho_vazio, origem_vazia = pap_session_store.preparar_sessao_para_login(
                "TT000000"
            )
            self.assertIsNone(caminho_vazio)
            self.assertEqual(origem_vazia, "nenhuma")
