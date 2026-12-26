"""Garante que os comandos de busca Nio voltam a importar a função restaurada."""
from unittest.mock import patch

from django.test import SimpleTestCase

from crm_app.services_nio import buscar_fatura_nio_por_cpf


class BuscarFaturaNioImportTest(SimpleTestCase):
    def test_comandos_importam_funcao_restaurada(self) -> None:
        from crm_app.management.commands import buscar_faturas_nio, buscar_faturas_nio_automatico
        from crm_app.services_busca_faturas import buscar_fatura_nio

        self.assertTrue(callable(buscar_fatura_nio_por_cpf))
        self.assertTrue(callable(buscar_faturas_nio.Command))
        self.assertTrue(callable(buscar_faturas_nio_automatico.Command))
        self.assertTrue(callable(buscar_fatura_nio))

    @patch("crm_app.services_nio.HAS_PLAYWRIGHT", True)
    @patch("crm_app.services_nio._buscar_fatura_playwright")
    def test_plano_a_devolve_dados_sem_chamar_plano_b(self, mock_plano_a) -> None:
        mock_plano_a.return_value = {
            "valor": 10,
            "codigo_pix": "pix",
            "codigo_barras": "barras",
            "data_vencimento": "10/01/2026",
            "pdf_url": "https://example.invalid/fatura.pdf",
        }
        resultado = buscar_fatura_nio_por_cpf(
            "000",
            incluir_pdf=False,
            usar_plano_b=True,
        )
        self.assertIsNotNone(resultado)
        self.assertEqual(resultado["metodo_usado"], "segunda_via")
        mock_plano_a.assert_called_once()
