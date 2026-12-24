"""Testes unitários de crm_app.controle_tts_service (eliminação de N+1)."""
from __future__ import annotations

from datetime import datetime, timedelta

from django.test import TestCase
from django.utils import timezone

from crm_app.controle_tts_service import (
    SITUACOES_VENDA_VALIDA_OSAB,
    controle_tts_listar_ordenado,
)
from crm_app.models import ImportacaoOsab


class ControleTTsListarOrdenadoTests(TestCase):
    def _dt(self, dias_atras: int):
        base = timezone.localdate() - timedelta(days=dias_atras)
        return timezone.make_aware(datetime(base.year, base.month, base.day, 12, 0, 0))

    def test_sem_n_mais_1_e_paridade_com_matricula_sem_venda_valida(self) -> None:
        # Matrícula A: tem duas vendas válidas (mais recente há 2 dias)
        ImportacaoOsab.objects.create(
            documento="OS_A1",
            matricula_vendedor="MAT_A",
            situacao=SITUACOES_VENDA_VALIDA_OSAB[0],
            data_abertura=self._dt(10),
        )
        ImportacaoOsab.objects.create(
            documento="OS_A2",
            matricula_vendedor="MAT_A",
            situacao=SITUACOES_VENDA_VALIDA_OSAB[1],
            data_abertura=self._dt(2),
        )

        # Matrícula B: última venda válida há 15 dias
        ImportacaoOsab.objects.create(
            documento="OS_B1",
            matricula_vendedor="MAT_B",
            situacao=SITUACOES_VENDA_VALIDA_OSAB[0],
            data_abertura=self._dt(15),
        )

        # Matrícula C: aparece nos últimos 60 dias, mas SEM venda em SITUACOES_VENDA_VALIDA_OSAB
        ImportacaoOsab.objects.create(
            documento="OS_C1",
            matricula_vendedor="MAT_C",
            situacao="Em Análise / Inválida",
            data_abertura=self._dt(5),
        )

        # Matrícula D: apenas registro antigo (> 60 dias) — não deve entrar na fila
        ImportacaoOsab.objects.create(
            documento="OS_D1",
            matricula_vendedor="MAT_D",
            situacao=SITUACOES_VENDA_VALIDA_OSAB[0],
            data_abertura=self._dt(90),
        )

        with self.assertNumQueries(2):
            resultado = controle_tts_listar_ordenado()

        por_mat = {item["matricula_vendedor"]: item for item in resultado}
        self.assertEqual(set(por_mat.keys()), {"MAT_A", "MAT_B", "MAT_C"})

        # Paridade de ordenação:
        # dias_sem_vender: MAT_B=14 (key=-14), MAT_A=1 (key=-1), MAT_C=None (key=-1)
        # MAT_B vem obrigatoriamente primeiro (mais dias sem vender).
        self.assertEqual(resultado[0]["matricula_vendedor"], "MAT_B")
        self.assertEqual(por_mat["MAT_B"]["dias_sem_vender"], 14)
        self.assertEqual(por_mat["MAT_A"]["dias_sem_vender"], 1)

        # Matrícula sem venda válida continua aparecendo com None/None
        self.assertIsNone(por_mat["MAT_C"]["ultima_venda"])
        self.assertIsNone(por_mat["MAT_C"]["dias_sem_vender"])

    def test_vazio_executa_apenas_uma_query(self) -> None:
        with self.assertNumQueries(1):
            resultado = controle_tts_listar_ordenado()
        self.assertEqual(resultado, [])
