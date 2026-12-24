"""Smoke tests das rotas de FPD / Faturas / M10 / Churn / DFV (pré e pós-extração de crm_app/views.py)."""
from django.test import TestCase
from django.urls import resolve, reverse

from crm_app import views as crm_views


FPD_FATURAS_M10_SYMBOLS = (
    # Constantes e helpers de Churn / M10 / FPD
    '_CHURN_COLUNAS_CHAVE',
    '_CHURN_ALIASES',
    '_CHURN_COLUNA_MAP',
    '_normalizar_anomes_gross',
    '_normalizar_nome_coluna_churn',
    '_aba_planilha_churn',
    '_ler_dataframe_churn',
    '_texto_planilha_churn',
    '_data_planilha_churn',
    '_sanitizar_linha_churn',
    '_map_status_fpd',
    '_safra_to_data_range',
    '_recalcular_totais_safra_m10',
    '_run_buscar_faturas_safra_background',
    # Views e rotas
    'buscar_fatura_nio_bonus_m10',
    'GerarRelatorioPDFView',
    'ImportacaoChurnView',
    'ImportacaoChurnDetailView',
    'ImportarDFVView',
    'page_bonus_m10',
    'page_validacao_fpd',
    'page_validacao_churn',
    'page_validacao_dfv',
    'SafraM10ListView',
    'VendedoresM10View',
    'DashboardM10View',
    'DashboardFPDView',
    'PopularSafraM10View',
    'ContratoM10DetailView',
    'ImportarFPDView',
    'LogsImportacaoFPDView',
    'LimparBaseDFVView',
    'LogsImportacaoDFVView',
    'ImportarChurnView',
    'AtualizarFaturasView',
    'ExportarM10View',
    'DadosFPDView',
    'BuscarOSFPDView',
    'BuscarOSChurnView',
    'ListarImportacoesFPDView',
    'ListarLogsImportacaoFPDView',
    'ListarLogsImportacaoChurnView',
    'FaturaM10ListView',
    'FaturaM10DetailView',
    'BuscarFaturaNioView',
    'BuscarFaturasSafraView',
)


class ViewsFpdFaturasM10SmokeTests(TestCase):
    def test_fachada_crm_app_views_reexporta_todos_os_simbolos(self):
        for sym in FPD_FATURAS_M10_SYMBOLS:
            self.assertTrue(
                hasattr(crm_views, sym),
                f"crm_app.views deve continuar exportando {sym}",
            )

    def test_rotas_fpd_faturas_m10_resolvem_e_respondem_status_esperado_anonimo(self):
        casos = [
            ('buscar-fatura-nio-bonus-m10', {}, 'post', 401),
            ('gerar-relatorio-pdf', {}, 'post', 401),
            ('importacao-churn', {}, 'get', 401),
            ('importacao-churn-detail', {'pk': 1}, 'get', 401),
            ('importar-dfv', {}, 'post', 401),
            ('page_bonus_m10', {}, 'get', 302),
            # Shells HTML SPA puros (sem dados de BD; APIs consumidas exigem JWT -> 401)
            ('page_validacao_fpd', {}, 'get', 200),
            ('page_validacao_churn', {}, 'get', 200),
            ('page_validacao_dfv', {}, 'get', 200),
            ('api-bonus-m10-safras', {}, 'get', 401),
            ('api-bonus-m10-vendedores', {}, 'get', 401),
            ('api-bonus-m10-dashboard', {}, 'get', 401),
            ('api-bonus-m10-dashboard-fpd', {}, 'get', 401),
            ('api-bonus-m10-safras-criar', {}, 'post', 401),
            ('api-bonus-m10-contrato-detail', {'pk': 1}, 'get', 401),
            ('api-bonus-m10-importar-fpd', {}, 'post', 401),
            ('logs-fpd', {}, 'get', 401),
            ('api-bonus-m10-logs-fpd', {}, 'get', 401),
            ('limpar-dfv', {}, 'post', 401),
            ('logs-dfv', {}, 'get', 401),
            ('api-bonus-m10-importar-churn', {}, 'post', 401),
            ('api-bonus-m10-atualizar-faturas', {}, 'post', 401),
            ('api-bonus-m10-exportar', {}, 'get', 401),
            ('api-bonus-m10-dados-fpd', {}, 'get', 401),
            ('api-bonus-m10-buscar-os-fpd', {}, 'get', 401),
            ('api-bonus-m10-buscar-os-churn', {}, 'get', 401),
            ('api-bonus-m10-importacoes-fpd', {}, 'get', 401),
            ('api-bonus-m10-logs-importacao-fpd', {}, 'get', 401),
            ('api-bonus-m10-logs-importacao-churn', {}, 'get', 401),
            ('api-faturas-m10-list', {}, 'get', 401),
            ('api-faturas-m10-detail', {'pk': 1}, 'get', 401),
            ('api-buscar-fatura-nio', {}, 'post', 401),
            ('api-buscar-faturas-safra', {}, 'post', 401),
        ]
        for url_name, kwargs, method, expected_status in casos:
            with self.subTest(url_name=url_name):
                url = reverse(url_name, kwargs=kwargs)
                match = resolve(url)
                self.assertIsNotNone(match.func)
                resp = getattr(self.client, method)(url)
                self.assertEqual(resp.status_code, expected_status)
