# -*- coding: utf-8 -*-
"""Golden tests (caracterização) de calcular_folha_mes e utilitários de comissão."""
from datetime import date, datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from crm_app.comissao_folha_service import (
    _norm_os_variantes,
    _quantize_money,
    _to_decimal,
    calcular_folha_mes,
    get_vendas_ids_desconto_churn_mes,
)
from crm_app.models import (
    Cliente,
    ConfigComissaoVendedor,
    ConfigIsencaoBoletoVolume,
    FormaPagamento,
    ImportacaoChurn,
    ImportacaoRecompra,
    LancamentoFinanceiro,
    Operadora,
    Plano,
    RegraComissaoFaixa,
    StatusCRM,
    Venda,
)
from usuarios.models import Perfil, Usuario


class ComissaoFolhaGoldenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.perfil_vendedor = Perfil.objects.create(cod_perfil="VEND_G", nome="Vendedor")
        cls.operadora = Operadora.objects.create(nome="Nio Fibra")
        cls.status_instalada = StatusCRM.objects.create(nome="INSTALADA", tipo="Esteira")
        cls.forma_boleto = FormaPagamento.objects.create(nome="Boleto")
        cls.forma_dacc = FormaPagamento.objects.create(nome="Débito em Conta")

        # Desativa isenção por volume para manter o desconto de boleto previsível
        ConfigIsencaoBoletoVolume.objects.create(ativo=False, min_vendas_instaladas=999)

        cls.plano_500 = Plano.objects.create(
            nome="NIO FIBRA 500MB",
            operadora=cls.operadora,
            valor=Decimal("99.90"),
            comissao_base=Decimal("99.90"),
        )
        cls.plano_700 = Plano.objects.create(
            nome="NIO FIBRA 700MB",
            operadora=cls.operadora,
            valor=Decimal("119.99"),
            comissao_base=Decimal("119.99"),
        )
        cls.plano_1gb = Plano.objects.create(
            nome="NIO FIBRA 1GB",
            operadora=cls.operadora,
            valor=Decimal("149.90"),
            comissao_base=Decimal("149.90"),
        )

        # Faixa de comissão com valores quebrados (99.90, 119.99, 150.10, 180.20)
        cls.faixa_comissao = RegraComissaoFaixa.objects.create(
            perfil="Vendedor",
            finalidade="COMISSAO",
            faixa_nome="Faixa Golden",
            min_vendas=0,
            max_vendas=999,
            valor_500mb_pap=Decimal("99.90"),
            valor_700mb_pap=Decimal("119.99"),
            valor_1gb_pap=Decimal("150.10"),
            valor_500mb_cnpj=Decimal("180.20"),
            valor_700mb_cnpj=Decimal("200.10"),
            valor_1gb_cnpj=Decimal("250.20"),
        )
        cls.faixa_adiantamento = RegraComissaoFaixa.objects.create(
            perfil="Vendedor",
            finalidade="ADIANTAMENTO",
            faixa_nome="Faixa Adiantamento",
            min_vendas=0,
            max_vendas=999,
            valor_500mb_pap=Decimal("80.10"),
            valor_700mb_pap=Decimal("100.20"),
            valor_1gb_pap=Decimal("120.00"),
            valor_500mb_cnpj=Decimal("140.00"),
            valor_700mb_cnpj=Decimal("160.00"),
            valor_1gb_cnpj=Decimal("200.00"),
        )

        cls.vendedor = Usuario.objects.create_user(
            username="vendedor_golden",
            password="Senha#123",
            perfil=cls.perfil_vendedor,
            is_active=True,
            desconto_boleto=Decimal("10.10"),
            desconto_instalacao_antecipada=Decimal("15.20"),
        )

        cls.config = ConfigComissaoVendedor.objects.create(
            usuario=cls.vendedor,
            ano=2026,
            mes=11,
            perfil_comissao="Vendedor",
            usar_valor_manual=False,
            desconta_boleto_pap=True,
            inss_valor=Decimal("45.10"),
            premiação=Decimal("50.10"),
            bonus_cartao_credito=Decimal("20.20"),
        )

        # Clientes (CPF e CNPJ)
        cls.cli_cpf_1 = Cliente.objects.create(nome_razao_social="Cli CPF 1", cpf_cnpj="11122233344")
        cls.cli_cpf_2 = Cliente.objects.create(nome_razao_social="Cli CPF 2", cpf_cnpj="22233344455")
        cls.cli_cpf_3 = Cliente.objects.create(nome_razao_social="Cli CPF 3", cpf_cnpj="33344455566")
        cls.cli_cpf_4 = Cliente.objects.create(nome_razao_social="Cli CPF 4", cpf_cnpj="44455566677")
        cls.cli_cpf_5 = Cliente.objects.create(nome_razao_social="Cli CPF 5", cpf_cnpj="55566677788")
        cls.cli_cnpj_1 = Cliente.objects.create(
            nome_razao_social="Cli CNPJ NMEI",
            cpf_cnpj="11222333000181",
            classificacao_mei="NMEI",
        )

        dt_inst_nov = timezone.make_aware(datetime(2026, 11, 10, 12, 0, 0))

        # 1) Venda normal 500MB PAP (99.90) — DACC (sem desconto boleto)
        cls.v1 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cpf_1,
            plano=cls.plano_500,
            forma_pagamento=cls.forma_dacc,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100001",
            ativo=True,
        )
        # 2) Venda normal 700MB PAP (119.99) — Boleto + antecipou instalação
        cls.v2 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cpf_2,
            plano=cls.plano_700,
            forma_pagamento=cls.forma_boleto,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100002",
            antecipou_instalacao=True,
            ativo=True,
        )
        # 3) Venda normal 1GB PAP (150.10) — será marcada como Churn M0 (OS-100003)
        cls.v3 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cpf_3,
            plano=cls.plano_1gb,
            forma_pagamento=cls.forma_dacc,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100003",
            ativo=True,
        )
        # 4) Venda normal 500MB CNPJ NMEI (180.20) — será marcada como Recompra
        cls.v4 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cnpj_1,
            plano=cls.plano_500,
            forma_pagamento=cls.forma_dacc,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100004",
            ativo=True,
        )
        # 5) Venda Adiantamento Sábado 700MB PAP: pago 100.20, alvo faixa 119.99 -> complemento +19.79
        cls.v5 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cpf_4,
            plano=cls.plano_700,
            forma_pagamento=cls.forma_dacc,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100005",
            adiantamento_sabado_marcado=True,
            adiantamento_sabado_valor_pago=Decimal("100.20"),
            adiantamento_sabado_valor=Decimal("100.20"),
            adiantamento_sabado_quitado_em=dt_inst_nov,
            ativo=True,
        )
        # 6) Segunda venda 500MB PAP (99.90) para somar com v1 e testar centavos (99.90 + 99.90 = 199.80)
        cls.v6 = Venda.objects.create(
            vendedor=cls.vendedor,
            cliente=cls.cli_cpf_5,
            plano=cls.plano_500,
            forma_pagamento=cls.forma_dacc,
            status_esteira=cls.status_instalada,
            data_instalacao=dt_inst_nov,
            ordem_servico="00100006",
            ativo=True,
        )

        # Churn M0 com prefixo OS- e sem zeros à esquerda (testa _norm_os_variantes)
        ImportacaoChurn.objects.create(
            numero_pedido="PED-CHURN-01",
            nr_ordem="OS-100003",
            anomes_gross="202611",
        )
        # Recompra na v4 (estorno 180.20 + multa 100.00)
        ImportacaoRecompra.objects.create(
            nr_ordem="00100004",
            ds_anomes="202611",
        )

        # Lançamentos financeiros no mês: Adiantamento CNPJ + Bônus/Premiação (valores 0.10 / 0.20)
        LancamentoFinanceiro.objects.create(
            usuario=cls.vendedor,
            tipo="ADIANTAMENTO_CNPJ",
            data=date(2026, 11, 15),
            valor=Decimal("30.10"),
            quantidade_vendas=1,
            descricao="Adiantamento CNPJ Golden",
            metadados={"venda_ids": [cls.v4.id]},
        )
        LancamentoFinanceiro.objects.create(
            usuario=cls.vendedor,
            tipo="BONUS_PREMIACAO",
            data=date(2026, 11, 20),
            valor=Decimal("10.10"),
            descricao="Campanha A (0.10)",
        )
        LancamentoFinanceiro.objects.create(
            usuario=cls.vendedor,
            tipo="BONUS_PREMIACAO",
            data=date(2026, 11, 21),
            valor=Decimal("20.20"),
            descricao="Campanha B (0.20)",
        )

    def test_calcular_folha_mes_golden_cenario_completo(self):
        folha = calcular_folha_mes(2026, 11, vendedor_id=self.vendedor.id)

        self.assertEqual(folha["periodo"], "11/2026")
        self.assertEqual(folha["ano_mes"], 202611)
        self.assertEqual(len(folha["vendedores"]), 1)

        resumo = folha["vendedores"][0]["resumo"]
        extrato = folha["vendedores"][0]["extrato"]

        # 5 vendas a pagar (v1, v2, v3, v4, v6) + 1 antecipada sábado (v5) = 6 vendas
        self.assertEqual(resumo["total_qtd_instalada_a_pagar"], 5)
        self.assertEqual(resumo["total_qtd_instalada_antecipada"], 1)
        self.assertEqual(resumo["total_qtd_vendas_folha"], 6)

        # Comissão total geral: 99.90 + 119.99 + 150.10 + 180.20 + 99.90 = 650.09
        self.assertEqual(resumo["comissao_total_geral"], 650.09)
        # Complemento sábado (v5): 119.99 - 100.20 = 19.79
        self.assertEqual(resumo["complemento_sabado_total"], 19.79)
        # Bônus: 50.10 (premiação) + 20.20 (cartão) + 10.10 + 20.20 (lançamentos) = 100.60
        self.assertEqual(resumo["total_bonus"], 100.60)
        # Descontos:
        #   Adiant. CNPJ (30.10) + INSS (45.10) + Churn M0 v3 (150.10)
        #   + Recompra estorno v4 (180.20) + Multa Recompra (500.00)
        #   + Boleto v2 (10.10) + Antecipação v2 (15.20) = 930.80
        self.assertEqual(resumo["total_descontos"], 930.80)
        # Líquido: 650.09 + 19.79 + 100.60 - 930.80 = -160.32
        self.assertEqual(resumo["liquido"], -160.32)

        # Verifica composição detalhada de descontos e bônus
        desc_tipos = {}
        for d in resumo["detalhes_descontos"]:
            chave_desc = d.get("tipo_exibicao") or d.get("motivo")
            desc_tipos[chave_desc] = round(desc_tipos.get(chave_desc, 0.0) + d["valor"], 2)
        self.assertEqual(desc_tipos["adiant_cnpj"], 30.10)
        self.assertEqual(desc_tipos["outros"], 45.10)  # INSS / Encargos
        self.assertEqual(desc_tipos["churn_m0"], 150.10)
        self.assertEqual(desc_tipos["recompra_estorno"], 180.20)
        self.assertEqual(desc_tipos["recompra_multa"], 500.00)
        self.assertEqual(desc_tipos["folha_boleto_vendas"], 10.10)
        self.assertEqual(desc_tipos["folha_antecipacao_instalacao"], 15.20)

        self.assertEqual(resumo["info_comissao_adiantada"]["quantidade_total"], 1)
        self.assertEqual(resumo["info_comissao_adiantada"]["valor_total"], 100.20)
        self.assertEqual(resumo["info_comissao_adiantada"]["complemento_sabado"]["valor_complemento"], 19.79)

        # Verifica linhas por plano (planos novos ativos a partir de out/2026)
        por_plano_map = {item["plano"]: item for item in resumo["por_plano"]}
        self.assertEqual(por_plano_map["500MB PAP"]["qtd_instalada_a_pagar"], 2)
        self.assertEqual(por_plano_map["500MB PAP"]["valor_total_instalados"], 199.80)
        self.assertEqual(por_plano_map["700MB PAP"]["qtd_instalada_a_pagar"], 1)
        self.assertEqual(por_plano_map["700MB PAP"]["qtd_antecipada"], 1)
        self.assertEqual(por_plano_map["700MB PAP"]["valor_total_antecipado"], 100.20)
        self.assertEqual(por_plano_map["700MB PAP"]["valor_total_complemento_sabado"], 19.79)
        self.assertEqual(por_plano_map["700MB PAP"]["valor_total_venda_sabado"], 119.99)
        self.assertEqual(por_plano_map["1GB PAP"]["valor_total_instalados"], 150.10)
        self.assertEqual(por_plano_map["500MB CNPJ"]["valor_total_instalados"], 180.20)

        # Extrato com 6 linhas e churn detectado em v3
        self.assertEqual(len(extrato), 6)
        extrato_por_id = {e["venda_id"]: e for e in extrato}
        self.assertEqual(extrato_por_id[self.v3.id]["churn"], "SIM")
        self.assertEqual(extrato_por_id[self.v5.id]["adiantada"], "SIM")
        self.assertEqual(extrato_por_id[self.v5.id]["valor_comissao"], 119.99)

    def test_get_vendas_ids_desconto_churn_mes_reconhece_prefixo_os(self):
        ids = get_vendas_ids_desconto_churn_mes(2026, 11)
        self.assertEqual(ids, [self.v3.id])

    def test_soma_valores_quebrados_classicos_sem_ruido_float(self):
        """Caso clássico 0.10 + 0.20 em múltiplos planos (evita 0.30000000000000004)."""
        v_quebrado = Usuario.objects.create_user(
            username="vendedor_centavos",
            password="Senha#123",
            perfil=self.perfil_vendedor,
            is_active=True,
        )
        ConfigComissaoVendedor.objects.create(
            usuario=v_quebrado,
            ano=2026,
            mes=12,
            perfil_comissao="Vendedor",
            usar_valor_manual=True,
            valor_500mb_pap_manual=Decimal("0.10"),
            valor_700mb_pap_manual=Decimal("0.20"),
            desconta_boleto_pap=False,
        )
        cli = Cliente.objects.create(nome_razao_social="Cli Centavos", cpf_cnpj="99988877766")
        dt_dez = timezone.make_aware(datetime(2026, 12, 5, 12, 0, 0))
        for i, plano in enumerate((self.plano_500, self.plano_700, self.plano_500, self.plano_700), start=1):
            Venda.objects.create(
                vendedor=v_quebrado,
                cliente=cli,
                plano=plano,
                forma_pagamento=self.forma_dacc,
                status_esteira=self.status_instalada,
                data_instalacao=dt_dez,
                ordem_servico=f"0020000{i}",
                ativo=True,
            )

        folha = calcular_folha_mes(2026, 12, vendedor_id=v_quebrado.id)
        resumo = folha["vendedores"][0]["resumo"]
        # 2 * 0.10 + 2 * 0.20 = 0.60 exato (sem 0.6000000000000001)
        self.assertEqual(resumo["comissao_total_geral"], 0.60)
        self.assertEqual(resumo["liquido"], 0.60)

    def test_norm_os_variantes_implementacao_unica(self):
        self.assertEqual(_norm_os_variantes(None), set())
        self.assertEqual(_norm_os_variantes("   "), set())
        self.assertEqual(_norm_os_variantes("OS-100003"), {"00100003", "100003"})
        self.assertEqual(_norm_os_variantes("os00100003"), {"00100003", "100003"})
        self.assertEqual(_norm_os_variantes("00000000"), {"00000000", "0"})
        self.assertEqual(_norm_os_variantes("123456789"), {"123456789"})

    def test_helpers_decimal_round_half_up_sem_ruido_float(self):
        self.assertEqual(_to_decimal(0.10) + _to_decimal(0.20), Decimal("0.30"))
        self.assertEqual(_quantize_money(Decimal("10.005")), Decimal("10.01"))
        self.assertEqual(_quantize_money("119.994"), Decimal("119.99"))
        self.assertEqual(_quantize_money("119.995"), Decimal("120.00"))
        self.assertEqual(_to_decimal(None), Decimal("0"))
        self.assertEqual(_to_decimal(True), Decimal("0"))
        self.assertEqual(_to_decimal("invalido"), Decimal("0"))
