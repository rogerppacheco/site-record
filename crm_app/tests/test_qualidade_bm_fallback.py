"""Fallback de cobrança, janela 24h e histórico obrigatório."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone

from crm_app.services.whatsapp.nio_templates import (
    janela_24h_aberta_para_cliente,
    tentar_enviar_ou_texto,
)


class _Conv:
    def __init__(self, janela) -> None:
        self.janela_aberta_ate = janela


class TestJanela24h(SimpleTestCase):
    def test_null_e_fechada(self) -> None:
        qs = MagicMock()
        qs.exists.return_value = True
        qs.__iter__.return_value = iter([_Conv(None)])
        with patch(
            "crm_app.models.WhatsAppConversation.objects.filter",
            return_value=qs,
        ):
            qs.only.return_value = qs
            self.assertFalse(janela_24h_aberta_para_cliente("11999990000"))

    def test_futuro_abre(self) -> None:
        agora = timezone.now()
        qs = MagicMock()
        qs.exists.return_value = True
        qs.__iter__.return_value = iter([_Conv(agora + timedelta(hours=1))])
        with patch(
            "crm_app.models.WhatsAppConversation.objects.filter",
            return_value=qs,
        ):
            qs.only.return_value = qs
            self.assertTrue(janela_24h_aberta_para_cliente("11999990000", agora=agora))


class TestFallbackJanela(SimpleTestCase):
    def test_janela_fechada_preserva_erro_do_template(self) -> None:
        falha = {"status": "error", "statusCode": 400, "message": "template recusado"}
        with patch(
            "crm_app.services.whatsapp.nio_templates.templates_habilitados",
            return_value=True,
        ), patch(
            "crm_app.services.whatsapp.nio_templates.enviar_template_cliente",
            return_value=(False, falha),
        ), patch(
            "crm_app.services.whatsapp.nio_templates.janela_24h_aberta_para_cliente",
            return_value=False,
        ), patch(
            "crm_app.whatsapp_service.WhatsAppService.para_cliente",
        ) as para_cliente:
            ok, resp, canal = tentar_enviar_ou_texto("11999990000", "tpl", ["a"], "texto")
        self.assertFalse(ok)
        self.assertEqual(canal, "template")
        self.assertEqual(resp, falha)
        para_cliente.assert_not_called()

    def test_janela_aberta_tenta_texto_e_preserva_log(self) -> None:
        falha = {"status": "error", "message": "template recusado"}
        provider = MagicMock()
        provider.enviar_mensagem_texto.return_value = (False, {"status": "error"})
        with patch(
            "crm_app.services.whatsapp.nio_templates.templates_habilitados",
            return_value=True,
        ), patch(
            "crm_app.services.whatsapp.nio_templates.enviar_template_cliente",
            return_value=(False, falha),
        ), patch(
            "crm_app.services.whatsapp.nio_templates.janela_24h_aberta_para_cliente",
            return_value=True,
        ), patch(
            "crm_app.whatsapp_service.WhatsAppService.para_cliente",
            return_value=provider,
        ):
            ok, resp, canal = tentar_enviar_ou_texto("11999990000", "tpl", ["a"], "texto")
        self.assertFalse(ok)
        self.assertEqual(canal, "texto")
        provider.enviar_mensagem_texto.assert_called_once()


class TestHistoricoEOverride(SimpleTestCase):
    def test_falha_de_historico_interrompe(self) -> None:
        from crm_app.services import qualidade_service as qs

        contrato = MagicMock()
        contrato.id = 1
        contrato.cliente_nome = "Cliente"
        fatura = MagicMock()
        fatura.id = 9
        fatura.contrato = contrato
        with patch.object(qs.ContratoM10.objects, "select_related") as sel, patch.object(
            qs.FaturaM10.objects, "get", return_value=fatura
        ), patch.object(qs, "pode_tratar_contrato", return_value=True), patch.object(
            qs, "validar_fatura_para_envio_cobranca", return_value=(True, "")
        ), patch.object(
            qs, "enriquecer_contato_contrato", return_value={"telefone": "11999990000"}
        ), patch.object(
            qs, "montar_mensagem_cobranca_roteiro1", return_value="roteiro"
        ), patch(
            "crm_app.services.whatsapp.nio_templates.templates_habilitados",
            return_value=True,
        ), patch(
            "crm_app.services.whatsapp.nio_templates.escolher_template_fatura_cobranca",
            create=True,
        ), patch.object(
            qs, "escolher_template_fatura_cobranca", return_value=("tpl", False)
        ), patch(
            "crm_app.services.whatsapp.nio_templates.enviar_template_fatura",
            return_value=(False, {"status": "error", "message": "falhou"}, "template"),
        ), patch.object(
            qs, "_registrar_historico_envio", return_value=False
        ), patch.object(qs, "atualizar_contato") as atualizar, patch.object(
            qs, "reservar_envio_fatura_dia", return_value=(True, "")
        ), patch.object(qs, "tentativa_destinatario_template_hoje", return_value=False), patch.object(
            qs, "concluir_trava_envio"
        ):
            sel.return_value.get.return_value = contrato
            result = qs.enviar_cobranca_whatsapp(1, 9, None, telefone_override="11988887777")
        self.assertFalse(result["ok"])
        self.assertFalse(result["historico_gravado"])
        atualizar.assert_not_called()

    def test_override_so_grava_depois_do_aceite(self) -> None:
        from crm_app.services import qualidade_service as qs

        contrato = MagicMock()
        contrato.id = 1
        contrato.cliente_nome = "Cliente"
        fatura = MagicMock()
        fatura.id = 9
        with patch.object(qs.ContratoM10.objects, "select_related") as sel, patch.object(
            qs.FaturaM10.objects, "get", return_value=fatura
        ), patch.object(qs, "pode_tratar_contrato", return_value=True), patch.object(
            qs, "validar_fatura_para_envio_cobranca", return_value=(True, "")
        ), patch.object(
            qs, "enriquecer_contato_contrato", return_value={"telefone": "11999990000"}
        ), patch.object(
            qs, "montar_mensagem_cobranca_roteiro1", return_value="roteiro"
        ), patch(
            "crm_app.services.whatsapp.nio_templates.templates_habilitados",
            return_value=True,
        ), patch.object(
            qs, "escolher_template_fatura_cobranca", return_value=("tpl", False)
        ), patch(
            "crm_app.services.whatsapp.nio_templates.enviar_template_fatura",
            return_value=(False, {"status": "error", "message": "falhou"}, "template"),
        ), patch.object(
            qs, "_registrar_historico_envio", return_value=True
        ), patch.object(qs, "atualizar_contato") as atualizar, patch.object(
            qs, "reservar_envio_fatura_dia", return_value=(True, "")
        ), patch.object(qs, "tentativa_destinatario_template_hoje", return_value=False), patch.object(
            qs, "concluir_trava_envio"
        ):
            sel.return_value.get.return_value = contrato
            result = qs.enviar_cobranca_whatsapp(1, 9, None, telefone_override="11988887777")
        self.assertFalse(result["ok"])
        atualizar.assert_not_called()


class TestComandoCobrancaResumo(SimpleTestCase):
    def test_limite_conta_tentativas_e_loga_bloqueios(self) -> None:
        from pathlib import Path

        fonte = Path("crm_app/management/commands/enviar_templates_cobranca_nio.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("(enviados + erros) >= limite", fonte)
        self.assertIn("sem_evidencia_emissao=", fonte)
        self.assertIn("ja_enviado_hoje=", fonte)
        self.assertIn("historico nao gravado", fonte)
