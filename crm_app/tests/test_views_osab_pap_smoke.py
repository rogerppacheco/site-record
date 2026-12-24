"""Smoke tests das rotas de OSAB e PAP/Viabilidade (pré e pós-extração de crm_app/views.py)."""
from django.test import TestCase
from django.urls import resolve, reverse

from crm_app import views as crm_views


OSAB_SYMBOLS = (
    'get_osab_bot_user',
    'ImportacaoOsabView',
    'ImportacaoOsabDetailView',
    'page_validacao_osab',
    'LogsImportacaoOSABView',
    'DownloadRelatorioOSABView',
    'AnaliseComparacaoOSABView',
    'LimparImportacaoOSABView',
    'CancelarImportacaoOSABView',
    'ReverterImportacaoOSABView',
)

PAP_VIABILIDADE_SYMBOLS = (
    'liberar_pap_bo_view',
    'historico_consultas_pap_bo_view',
    'StatusAgendamentoListCreateView',
    'StatusAgendamentoDetailView',
    'ImportarCNPJView',
    'LogsImportacaoCNPJView',
    'ViaCepProxyView',
    'CnpjEstabelecimentosCdoiView',
    'CnpjCnaesCdoiView',
    'CnpjBairrosCdoiView',
    'CnpjMunicipiosCdoiView',
    'CnpjUfsCdoiView',
    'ImportacaoAgendamentoView',
    'page_validacao_agendamento',
    'LimparBaseCNPJView',
    'CancelarImportacaoAgendamentoView',
    'LogsImportacaoAgendamentoView',
    'ExportarAgendamentosDiaView',
    'NioDividasView',
)


class ViewsOsabPapSmokeTests(TestCase):
    def test_fachada_crm_app_views_reexporta_todos_os_simbolos(self):
        for sym in OSAB_SYMBOLS + PAP_VIABILIDADE_SYMBOLS:
            self.assertTrue(
                hasattr(crm_views, sym),
                f"crm_app.views deve continuar exportando {sym}",
            )

    def test_rotas_osab_resolvem_e_respondem_status_esperado_anonimo(self):
        casos = [
            ('importacao-osab', {}, 'get', 401),
            ('importacao-osab-detail', {'pk': 1}, 'get', 401),
            ('page_validacao_osab', {}, 'get', 200),
            ('logs-osab', {}, 'get', 401),
            ('api-bonus-m10-logs-osab', {}, 'get', 401),
            ('logs-osab-relatorio', {'log_id': 1}, 'get', 401),
            ('analise-osab', {}, 'get', 401),
            ('limpar-osab', {}, 'post', 401),
            ('logs-osab-cancelar', {'log_id': 1}, 'post', 401),
            ('logs-osab-reverter', {'log_id': 1}, 'post', 401),
        ]
        for url_name, kwargs, method, expected_status in casos:
            with self.subTest(url_name=url_name):
                url = reverse(url_name, kwargs=kwargs)
                match = resolve(url)
                self.assertIsNotNone(match.func)
                resp = getattr(self.client, method)(url)
                self.assertEqual(resp.status_code, expected_status)

    def test_rotas_pap_viabilidade_resolvem_e_respondem_status_esperado_anonimo(self):
        casos = [
            ('liberar-pap-bo', {}, 'post', 401),
            ('historico-consultas-pap-bo', {}, 'get', 401),
            ('status-agendamento-list', {}, 'get', 401),
            ('status-agendamento-detail', {'pk': 1}, 'get', 401),
            ('logs-importacao-cnpj', {}, 'get', 401),
            ('api-cdoi-viacep', {'cep': '30130000'}, 'get', 401),
            ('api-viacep', {'cep': '30130000'}, 'get', 401),
            ('api-cdoi-cnpj-estabelecimentos', {}, 'get', 401),
            ('api-cdoi-cnpj-cnaes', {}, 'get', 401),
            ('api-cdoi-cnpj-bairros', {}, 'get', 401),
            ('api-cdoi-cnpj-municipios', {}, 'get', 401),
            ('api-cdoi-cnpj-ufs', {}, 'get', 401),
            ('importacao-agendamento', {}, 'post', 401),
            ('page_validacao_agendamento', {}, 'get', 200),
            ('limpar-cnpj', {}, 'post', 401),
            ('logs-agendamento-cancelar', {'log_id': 1}, 'post', 401),
            ('logs-agendamento', {}, 'get', 401),
            ('exportar-agendamentos-dia', {}, 'get', 401),
            ('nio-dividas', {}, 'get', 401),
        ]
        for url_name, kwargs, method, expected_status in casos:
            with self.subTest(url_name=url_name):
                url = reverse(url_name, kwargs=kwargs)
                match = resolve(url)
                self.assertIsNotNone(match.func)
                resp = getattr(self.client, method)(url)
                self.assertEqual(resp.status_code, expected_status)

        # Rota API de ImportarCNPJView (nome 'importar-cnpj' tem homônimo HTML na raiz)
        match_api = resolve('/api/crm/importar-cnpj/')
        self.assertIs(match_api.func.view_class, crm_views.ImportarCNPJView)
        resp_api = self.client.post('/api/crm/importar-cnpj/')
        self.assertEqual(resp_api.status_code, 401)
