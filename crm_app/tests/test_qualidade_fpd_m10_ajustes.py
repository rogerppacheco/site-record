"""Ajustes FPD, telefone, custo mailing, safra dry-run e signals M-10."""
from __future__ import annotations

from datetime import date, timedelta
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from crm_app.models import ContratoM10, FaturaM10, HistoricoEnvioQualidade, SafraM10, Venda
from crm_app.services.qualidade_service import (
    _classificar_pago_aberto_fpd,
    _q_fatura1_em_aberto,
    _queryset_universo_tratamento,
    dashboard_qualidade,
    resolver_contexto_cobranca_por_telefone,
)
from crm_app.services.whatsapp.custo_oficial import CATEGORIA_MARKETING, classificar_envio
from crm_app.signals_m10_automacao import validar_venda_antes_de_salvar


def _contrato(sufixo: str) -> ContratoM10:
    return ContratoM10.objects.create(
        numero_contrato=f"AJ-{sufixo}",
        ordem_servico=f"OS-AJ-{sufixo}",
        cliente_nome="Cliente Teste",
        cpf_cliente="000",
        data_instalacao=date(2026, 11, 10),
        plano_original="Fibra",
        plano_atual="Fibra",
    )


class TestRegrasFpd(SimpleTestCase):
    def test_outros_fora_da_fila_aberta(self) -> None:
        consulta = str(_q_fatura1_em_aberto(date(2026, 12, 25)))
        self.assertNotIn("OUTROS", consulta)
        self.assertIn("NAO_PAGO", consulta)

    def test_situacao_vazia_nao_e_paga(self) -> None:
        aberta, paga = _classificar_pago_aberto_fpd(
            crm=None,
            sit_planilha="",
            nr_dias_atraso=0,
            faixa_planilha="",
        )
        self.assertTrue(aberta)
        self.assertFalse(paga)

    def test_universo_respeita_spd(self) -> None:
        fonte = Path("crm_app/services/qualidade_service.py").read_text(encoding="utf-8")
        self.assertIn("indicador=ind", fonte)
        self.assertNotIn("indicador='FPD'", fonte.split("def _queryset_universo_tratamento", 1)[1][:800])

    def test_importacao_normaliza_status(self) -> None:
        fonte = Path("crm_app/services/fpd_import_service.py").read_text(encoding="utf-8")
        self.assertIn("status_str.strip().upper()", fonte)

    def test_mailing_e_marketing(self) -> None:
        self.assertEqual(
            classificar_envio(tipo_envio="TEMPLATE", template_name="mailing_boas_vindas"),
            CATEGORIA_MARKETING,
        )

    def test_crons_restantes_tem_timezone(self) -> None:
        fonte = Path("crm_app/scheduler.py").read_text(encoding="utf-8")
        self.assertIn("from_crontab('0 22 * * *', timezone=tz_match)", fonte)
        self.assertIn("from_crontab('0 6 * * *', timezone=tz_match)", fonte)
        self.assertIn("from_crontab('0 12 * * *', timezone=tz_match)", fonte)

    def test_dashboard_nao_materializa_queryset_inteiro(self) -> None:
        fonte = Path("crm_app/services/qualidade_service.py").read_text(encoding="utf-8")
        bloco = fonte.split("def dashboard_qualidade", 1)[1].split("def dashboard_fpd", 1)[0]
        self.assertNotIn("contratos_list = list(queryset)", bloco)
        self.assertIn("queryset.count()", bloco)


class TestTelefoneEDashboard(TestCase):
    def test_busca_telefone_nao_corta_nos_60_mais_recentes(self) -> None:
        alvo = _contrato("TEL")
        fatura = FaturaM10.objects.get(contrato=alvo, numero_fatura=1)
        HistoricoEnvioQualidade.objects.create(
            contrato=alvo,
            fatura=fatura,
            canal="WHATSAPP",
            destinatario="11911112222",
            mensagem="cobranca",
            sucesso=True,
        )
        outro = _contrato("OUT")
        fatura_outro = FaturaM10.objects.get(contrato=outro, numero_fatura=1)
        for i in range(61):
            HistoricoEnvioQualidade.objects.create(
                contrato=outro,
                fatura=fatura_outro,
                canal="WHATSAPP",
                destinatario=f"2190000{i:04d}",
                mensagem="outro",
                sucesso=True,
            )
        achado = resolver_contexto_cobranca_por_telefone("11911112222")
        self.assertIsNotNone(achado)
        self.assertEqual(achado["contrato"].id, alvo.id)

    def test_dashboard_pagina_no_sql(self) -> None:
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_superuser("dash", "d@e.f", "x")
        for i in range(3):
            _contrato(f"PG{i}")
        dados = dashboard_qualidade(
            "instalacao",
            "2026-11",
            user,
            {"page": 1, "page_size": 2},
        )
        self.assertEqual(dados["kpis"]["total"], 3)
        self.assertEqual(len(dados["contratos"]), 2)


class TestSafraESignal(TestCase):
    def test_recalcular_dry_run_nao_grava(self) -> None:
        SafraM10.objects.create(
            mes_referencia=date(2026, 12, 1),
            total_instalados=0,
            total_ativos=0,
            total_elegivel_bonus=0,
            valor_bonus_total=0,
        )
        _contrato("SAF")
        ContratoM10.objects.filter(numero_contrato="AJ-SAF").update(
            data_instalacao=date(2026, 12, 5),
            safra="2026-12",
        )
        saida = StringIO()
        call_command("recalcular_safras_m10", mes="2026-12", stdout=saida)
        safra = SafraM10.objects.get(mes_referencia=date(2026, 12, 1))
        self.assertEqual(safra.total_instalados, 0)
        self.assertIn("DRY-RUN", saida.getvalue())

    def test_pre_save_venda_inexistente_nao_quebra(self) -> None:
        venda = Venda(pk=999999, ativo=False)
        validar_venda_antes_de_salvar(Venda, venda)
        self.assertEqual(timezone.now().year, date.today().year)
        self.assertEqual(timedelta(days=1).days, 1)
