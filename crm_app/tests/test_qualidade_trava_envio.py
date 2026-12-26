"""Trava diária de cobrança, fuso BRT e lote Celery idempotente."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone

from crm_app.models import ContratoM10, FaturaM10, HistoricoEnvioQualidade, QualidadeEnvioTravaDia
from crm_app.services.qualidade_service import (
    concluir_trava_envio,
    intervalo_dia_local,
    ja_enviou_template_cobranca_hoje,
    liberar_travas_reservadas_antigas,
    reservar_envio_fatura_dia,
)
from crm_app.tasks_celery import enviar_atrasados_qualidade_task


def _fatura() -> FaturaM10:
    contrato = ContratoM10.objects.create(
        numero_contrato="TESTE-TRAVA-1",
        ordem_servico="OS-TRAVA-1",
        cliente_nome="Cliente Teste",
        cpf_cliente="000",
        data_instalacao=date(2026, 1, 10),
        plano_original="Fibra",
        plano_atual="Fibra",
    )
    fatura = FaturaM10.objects.get(contrato=contrato, numero_fatura=1)
    fatura.valor = 100
    fatura.data_vencimento = date(2026, 2, 10)
    fatura.status = "NAO_PAGO"
    fatura.save(update_fields=["valor", "data_vencimento", "status"])
    return fatura


class TestTravaEnvioDia(TestCase):
    def test_segunda_reserva_e_bloqueada(self) -> None:
        fatura = _fatura()
        ok1, _ = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO"
        )
        ok2, motivo = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO"
        )
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("andamento", motivo)
        with self.assertRaises(IntegrityError):
            QualidadeEnvioTravaDia.objects.create(
                fatura=fatura,
                dia_local=timezone.localdate(),
                destinatario_norm="11999990000",
                template_nome="tpl",
            )

    def test_forcar_reabre_apos_falha(self) -> None:
        fatura = _fatura()
        reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="MANUAL"
        )
        concluir_trava_envio(fatura, sucesso=False)
        bloqueado, _ = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO", forcar=False
        )
        liberado, _ = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="MANUAL", forcar=True
        )
        self.assertFalse(bloqueado)
        self.assertTrue(liberado)

    def test_reserva_antiga_vira_falha_sem_liberar_reenvio_auto(self) -> None:
        fatura = _fatura()
        reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO"
        )
        QualidadeEnvioTravaDia.objects.filter(fatura=fatura).update(
            atualizado_em=timezone.now() - timedelta(minutes=11)
        )
        self.assertEqual(liberar_travas_reservadas_antigas(), 1)
        trava = QualidadeEnvioTravaDia.objects.get(fatura=fatura)
        self.assertEqual(trava.status, QualidadeEnvioTravaDia.STATUS_FALHOU)
        ok, _ = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO"
        )
        self.assertFalse(ok)

    def test_envio_2230_brt_conta_no_dia_local(self) -> None:
        fatura = _fatura()
        tz = ZoneInfo("America/Sao_Paulo")
        instante = datetime(2026, 12, 10, 22, 30, tzinfo=tz)
        hist = HistoricoEnvioQualidade.objects.create(
            contrato=fatura.contrato,
            fatura=fatura,
            canal="WHATSAPP",
            origem="AUTO",
            template_nome="tpl",
            destinatario="11999990000",
            mensagem="[template] x",
            sucesso=True,
            status_entrega="ACEITO",
        )
        HistoricoEnvioQualidade.objects.filter(pk=hist.pk).update(criado_em=instante)
        inicio, fim = intervalo_dia_local(date(2026, 12, 10))
        self.assertLess(inicio, instante)
        self.assertGreater(fim, instante)
        self.assertNotEqual(instante.astimezone(ZoneInfo("UTC")).date(), date(2026, 12, 10))
        self.assertTrue(ja_enviou_template_cobranca_hoje(fatura, dia=date(2026, 12, 10)))
        self.assertFalse(ja_enviou_template_cobranca_hoje(fatura, dia=date(2026, 12, 11)))

    def test_historico_nao_gravado_impede_reenvio_auto(self) -> None:
        from crm_app.services import qualidade_service as qs

        fatura = _fatura()
        contrato = fatura.contrato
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
            return_value=(True, {"status": "success"}, "template"),
        ), patch.object(qs, "_registrar_historico_envio", return_value=False):
            sel.return_value.get.return_value = contrato
            resultado = qs.enviar_cobranca_whatsapp(contrato.id, fatura.id, None)
        self.assertFalse(resultado["historico_gravado"])
        trava = QualidadeEnvioTravaDia.objects.get(fatura=fatura)
        self.assertEqual(trava.status, QualidadeEnvioTravaDia.STATUS_ENVIADO)
        ok, _ = reservar_envio_fatura_dia(
            fatura, destinatario="11999990000", template_nome="tpl", origem="AUTO"
        )
        self.assertFalse(ok)


class TestLoteCelery(TestCase):
    @override_settings(CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "trava-lote",
        }
    })
    def test_segundo_lote_igual_nao_roda_em_paralelo(self) -> None:
        cache.clear()
        chave = "qualidade-atrasados:2026-12:atrasados:vencimento"
        cache.add(chave, "1", timeout=60)
        resultado = enviar_atrasados_qualidade_task(
            "vencimento", "2026-12", None, "atrasados", False
        )
        self.assertEqual(resultado.get("motivo"), "lote_em_execucao")
