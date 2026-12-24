"""Testes do lookup de CredencialRoboPAP em VENDER, timeout lock no worker e inicio de sessao em PEDIDO."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase

from crm_app.management.commands.run_pap_worker import Command as PapWorkerCommand
from crm_app.whatsapp_webhook_handler import (
    _executar_consulta_pedido_background,
    _obter_credencial_bo_por_id,
    _primeiro_nome_usuario,
)
from usuarios.models import CredencialRoboPAP, Usuario


class PapCredencialLookupTests(TestCase):
    def test_obter_credencial_bo_resolve_em_credencial_robo_pap(self) -> None:
        robo = CredencialRoboPAP.objects.create(
            funcao="WHATSAPP_BOT",
            matricula="TT991122",
            senha="segredo-teste",
            ativo=True,
            em_uso=False,
        )
        encontrado = _obter_credencial_bo_por_id(robo.id)
        self.assertIsNotNone(encontrado)
        self.assertEqual(encontrado.id, robo.id)
        self.assertEqual(encontrado.matricula_pap, "TT991122")
        self.assertEqual(encontrado.senha_pap, "segredo-teste")
        self.assertEqual(encontrado.matricula, "TT991122")
        # Atributo auxiliar usado em mensagens amigáveis retorna a matrícula do robô
        self.assertEqual(_primeiro_nome_usuario(encontrado), "TT991122")
        self.assertIsNone(_obter_credencial_bo_por_id(999999))
        self.assertIsNone(_obter_credencial_bo_por_id(None))


class PapWorkerTimeoutLockReleaseTests(TestCase):
    def test_timeout_libera_em_uso_em_credencial_robo_pap(self) -> None:
        robo_wpp = CredencialRoboPAP.objects.create(
            funcao="WHATSAPP_BOT",
            matricula="TT991133",
            senha="x",
            ativo=True,
            em_uso=True,
        )
        robo_esteira = CredencialRoboPAP.objects.create(
            funcao="CONSULTA_ESTEIRA",
            matricula="TT833888",
            senha="x",
            ativo=True,
            em_uso=True,
        )
        cmd = PapWorkerCommand()
        job = SimpleNamespace(
            id=777,
            tipo="status_online",
            telefone="5531999990000",
            payload={"telefone": "5531999990000"},
        )

        # Simula thread que não termina dentro do timeout (resultado["done"] == False)
        class FakeThread:
            def __init__(self, target, name, daemon):
                self._target = target

            def start(self):
                pass

            def join(self, timeout=None):
                pass

        with (
            patch("crm_app.management.commands.run_pap_worker.threading.Thread", FakeThread),
            patch("crm_app.management.commands.run_pap_worker.retry_on_db_connection_error"),
            patch("crm_app.management.commands.run_pap_worker._notificar_falha_definitiva"),
        ):
            travou = cmd._processar_com_timeout(job, 60)

        self.assertTrue(travou)
        robo_wpp.refresh_from_db()
        robo_esteira.refresh_from_db()
        self.assertFalse(robo_wpp.em_uso)
        # Não toca em CONSULTA_ESTEIRA
        self.assertTrue(robo_esteira.em_uso)


class ConsultaPedidoIniciarSessaoTests(TestCase):
    def setUp(self) -> None:
        self.usuario = Usuario.objects.create_user(
            username="vendedor_pedido_test",
            password="x",
        )
        self.robo = CredencialRoboPAP.objects.create(
            funcao="WHATSAPP_BOT",
            matricula="TT991144",
            senha="x",
            ativo=True,
            em_uso=False,
        )

    @patch("crm_app.whatsapp_webhook_handler._run_django_sync", side_effect=lambda fn, *a, **k: fn())
    @patch("crm_app.whatsapp_webhook_handler._resetar_sessao_pedido")
    @patch("crm_app.whatsapp_service.WhatsAppService.enviar_mensagem_texto")
    @patch("crm_app.pool_bo_pap.liberar_bo")
    @patch("crm_app.pool_bo_pap.atualizar_historico_consulta_pap_resultado")
    @patch("crm_app.pool_bo_pap.obter_login_bo")
    @patch("crm_app.services_pap_nio.PAPNioAutomation")
    def test_pedido_chama_iniciar_sessao_antes_de_consulta_e_limpa_no_finally(
        self,
        mock_pap_cls,
        mock_obter_bo,
        _mock_hist,
        mock_liberar,
        mock_wpp_send,
        _mock_reset,
        _mock_sync,
    ) -> None:
        mock_obter_bo.return_value = (self.robo, None)
        inst = MagicMock()
        ordem: list[str] = []
        inst.iniciar_sessao.side_effect = lambda: (ordem.append("iniciar_sessao"), (True, "ok"))[1]
        inst.consulta_os_por_cpf_com_resultado.side_effect = lambda *_a, **_k: (
            ordem.append("consulta_os"),
            (True, "no_results", [], None),
        )[1]
        inst._fechar_sessao.side_effect = lambda: ordem.append("fechar_sessao")
        mock_pap_cls.return_value = inst

        _executar_consulta_pedido_background("5531999990001", self.usuario.id, "12345678901")

        self.assertEqual(ordem, ["iniciar_sessao", "consulta_os", "fechar_sessao"])
        mock_liberar.assert_called_once_with(self.robo.id, "5531999990001")
        mock_wpp_send.assert_called_once()

    @patch("crm_app.whatsapp_webhook_handler._run_django_sync", side_effect=lambda fn, *a, **k: fn())
    @patch("crm_app.whatsapp_webhook_handler._resetar_sessao_pedido")
    @patch("crm_app.whatsapp_service.WhatsAppService.enviar_mensagem_texto")
    @patch("crm_app.pool_bo_pap.liberar_bo")
    @patch("crm_app.pool_bo_pap.atualizar_historico_consulta_pap_resultado")
    @patch("crm_app.pool_bo_pap.obter_login_bo")
    @patch("crm_app.services_pap_nio.PAPNioAutomation")
    def test_pedido_falha_login_nao_chama_consulta_e_fecha_sessao_no_finally(
        self,
        mock_pap_cls,
        mock_obter_bo,
        _mock_hist,
        mock_liberar,
        mock_wpp_send,
        _mock_reset,
        _mock_sync,
    ) -> None:
        mock_obter_bo.return_value = (self.robo, None)
        inst = MagicMock()
        inst.iniciar_sessao.return_value = (False, "Falha de login")
        mock_pap_cls.return_value = inst

        _executar_consulta_pedido_background("5531999990002", self.usuario.id, "12345678901")

        inst.iniciar_sessao.assert_called_once()
        inst.consulta_os_por_cpf_com_resultado.assert_not_called()
        inst._fechar_sessao.assert_called_once()
        mock_liberar.assert_called_once_with(self.robo.id, "5531999990002")
        mock_wpp_send.assert_called_once()
