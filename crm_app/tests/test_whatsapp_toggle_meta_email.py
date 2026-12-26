"""Toggle de envios, provider meta, cache e escape do e-mail de cobrança."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from crm_app.models import WhatsAppIntegracaoConfig
from crm_app.qualidade_api import QualidadeGestaoEnviosView
from crm_app.services.qualidade_service import montar_mensagem_cobranca_roteiro1
from crm_app.services.whatsapp.meta_cloud_provider import MetaCloudProvider
from crm_app.services.whatsapp_config_service import update_whatsapp_config

User = get_user_model()


class TestToggleEnviosPermissao(TestCase):
    def setUp(self) -> None:
        self.factory = APIRequestFactory()
        self.comum = User.objects.create_user(username="qual_comum", password="x")
        self.admin = User.objects.create_user(username="qual_admin", password="x")
        grupo, _ = Group.objects.get_or_create(name="Admin")
        self.admin.groups.add(grupo)
        WhatsAppIntegracaoConfig.load()

    def _post(self, user):
        request = self.factory.post(
            "/api/qualidade/cobranca/envios/",
            {"acao": "toggle_envios_cliente_ativos"},
            format="json",
        )
        force_authenticate(request, user=user)
        return QualidadeGestaoEnviosView.as_view()(request)

    def test_nao_admin_recebe_403(self) -> None:
        resposta = self._post(self.comum)
        self.assertEqual(resposta.status_code, 403)

    @override_settings(WHATSATENDE_TOKEN_B="tok-b", WHATSATENDE_WHATSAPP_ID_B="194")
    def test_admin_invalida_cache(self) -> None:
        with patch(
            "crm_app.services.whatsapp_config_service.clear_whatsapp_provider_cache"
        ) as limpar:
            resposta = self._post(self.admin)
        self.assertEqual(resposta.status_code, 200)
        limpar.assert_called()


class TestProviderMetaECredencial(TestCase):
    def setUp(self) -> None:
        WhatsAppIntegracaoConfig.load()

    @override_settings(
        META_CLOUD_ACCESS_TOKEN="meta-token",
        META_CLOUD_PHONE_NUMBER_ID="123",
        WHATSATENDE_TOKEN_B="",
        WHATSATENDE_WHATSAPP_ID_B="",
    )
    def test_provider_meta_e_envio_so_com_cloud(self) -> None:
        cfg = update_whatsapp_config(user=None, provider="meta")
        self.assertEqual(cfg.provider, "meta")
        cfg = update_whatsapp_config(user=None, envios_cliente_ativos=True)
        self.assertTrue(cfg.envios_cliente_ativos)


class TestMetaHeaderButton(SimpleTestCase):
    @override_settings(
        META_CLOUD_ACCESS_TOKEN="meta-token",
        META_CLOUD_PHONE_NUMBER_ID="123",
    )
    def test_header_e_button_entram_no_payload(self) -> None:
        provider = MetaCloudProvider()
        capturado = {}

        def _post(payload):
            capturado["payload"] = payload
            return {"messages": [{"id": "wamid"}]}

        with patch.object(provider, "_post_messages", side_effect=_post), patch.object(
            provider, "_ok_resp", return_value=(True, {"ok": True})
        ):
            provider.enviar_template(
                "11999990000",
                "tpl",
                template_params={
                    "body": ["Ana"],
                    "header": "Fatura",
                    "button": [{"sub_type": "url", "text": "abc"}],
                },
            )
        tipos = [c["type"] for c in capturado["payload"]["template"]["components"]]
        self.assertEqual(tipos, ["header", "body", "button"])

    @override_settings(
        META_CLOUD_ACCESS_TOKEN="meta-token",
        META_CLOUD_PHONE_NUMBER_ID="123",
    )
    def test_body_simples_continua_igual(self) -> None:
        provider = MetaCloudProvider()
        capturado = {}

        def _post(payload):
            capturado["payload"] = payload
            return {"messages": [{"id": "wamid"}]}

        with patch.object(provider, "_post_messages", side_effect=_post), patch.object(
            provider, "_ok_resp", return_value=(True, {"ok": True})
        ):
            provider.enviar_template("11999990000", "tpl", body_params=["Ana"])
        componentes = capturado["payload"]["template"]["components"]
        self.assertEqual(len(componentes), 1)
        self.assertEqual(componentes[0]["type"], "body")


class TestEmailEscapeESaudacao(SimpleTestCase):
    def test_html_escapa_conteudo(self) -> None:
        from crm_app.services import qualidade_service as qs

        contrato = MagicMock()
        contrato.id = 1
        contrato.cliente_nome = "<b>Cliente</b>"
        fatura = MagicMock()
        fatura.id = 2
        capturado = {}

        class _Msg:
            def __init__(self, *args, **kwargs):
                pass

            def attach_alternative(self, html_body, _tipo):
                capturado["html"] = html_body

            def send(self, fail_silently=False):
                return 1

        with patch.object(qs.ContratoM10.objects, "select_related") as sel, patch.object(
            qs.FaturaM10.objects, "get", return_value=fatura
        ), patch.object(qs, "pode_tratar_contrato", return_value=True), patch.object(
            qs, "validar_fatura_para_envio_cobranca", return_value=(True, "")
        ), patch.object(
            qs, "enriquecer_contato_contrato", return_value={"email": "a@b.c"}
        ), patch.object(
            qs, "montar_mensagem_cobranca_roteiro1", return_value="<script>x</script>"
        ), patch.object(qs, "EmailMultiAlternatives", _Msg), patch.object(
            qs, "_registrar_historico_envio", return_value=True
        ), override_settings(DEFAULT_FROM_EMAIL="noreply@example.com"):
            sel.return_value.get.return_value = contrato
            resultado = qs.enviar_cobranca_email(1, 2, None)
        self.assertTrue(resultado["ok"])
        self.assertIn("&lt;script&gt;", capturado["html"])
        self.assertNotIn("<script>", capturado["html"])

    def test_fechamento_boa_tarde(self) -> None:
        contrato = MagicMock()
        contrato.cliente_nome = "Cliente"
        fatura = MagicMock()
        fatura.codigo_barras = ""
        fatura.codigo_pix = ""
        tarde = datetime(2026, 12, 25, 15, 0, tzinfo=ZoneInfo("America/Sao_Paulo"))
        with patch(
            "crm_app.services.qualidade_service.timezone.localtime",
            return_value=tarde,
        ):
            texto = montar_mensagem_cobranca_roteiro1(contrato, fatura)
        self.assertIn("Obrigado e tenha uma boa tarde!", texto)
        self.assertNotIn("um boa tarde", texto)
