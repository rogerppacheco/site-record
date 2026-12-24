"""Testes de segurança da Onda 0 (P0/P1)."""
from __future__ import annotations

import io
import tempfile
from pathlib import Path
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from rest_framework.test import APIClient

from crm_app.auditoria_ligacoes_api import AuditoriaLigacaoWebhookView
from gestao_equipes.middleware import DisableCsrfForJWT
from gestao_equipes.views_health import ManutencaoView, MetricsView, ReadyView

Usuario = get_user_model()


class SegurancaViewsFechadasTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.user_comum = Usuario.objects.create_user(
            username="user_comum_sec",
            password="SenhaSegura!123",
            is_staff=False,
            is_superuser=False,
        )
        self.user_admin = Usuario.objects.create_user(
            username="user_admin_sec",
            password="SenhaSegura!123",
            is_staff=True,
            is_superuser=True,
        )

    def test_listar_screenshots_debug_exige_admin(self) -> None:
        resp_anon = self.client.get("/api/crm/debug/screenshots/")
        self.assertIn(resp_anon.status_code, (401, 403))

        self.client.force_authenticate(user=self.user_comum)
        resp_comum = self.client.get("/api/crm/debug/screenshots/")
        self.assertEqual(resp_comum.status_code, 403)

        self.client.force_authenticate(user=self.user_admin)
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=Path(tmpdir)):
                resp_admin = self.client.get("/api/crm/debug/screenshots/")
        self.assertEqual(resp_admin.status_code, 200)

    def test_baixar_screenshot_debug_exige_admin_e_bloqueia_path_traversal(self) -> None:
        resp_anon = self.client.get("/api/crm/debug/screenshots/pap_venda_teste.png/")
        self.assertIn(resp_anon.status_code, (401, 403))

        self.client.force_authenticate(user=self.user_comum)
        resp_comum = self.client.get("/api/crm/debug/screenshots/pap_venda_teste.png/")
        self.assertEqual(resp_comum.status_code, 403)

        self.client.force_authenticate(user=self.user_admin)
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            downloads = base / "downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            segredo = base / "segredo.txt"
            segredo.write_text("CONFIDENCIAL", encoding="utf-8")
            valido = downloads / "pap_venda_ok.png"
            valido.write_bytes(b"\x89PNG\r\n\x1a\n")
            subdir = downloads / "pap_venda_dir"
            subdir.mkdir()

            with override_settings(BASE_DIR=base):
                # Path traversal explícito com ".."
                r_dotdot = self.client.get("/api/crm/debug/screenshots/pap_venda_.._x.png/")
                self.assertEqual(r_dotdot.status_code, 400)

                # Prefixo não permitido
                r_prefix = self.client.get("/api/crm/debug/screenshots/settings.py/")
                self.assertEqual(r_prefix.status_code, 400)

                # Diretório (não é arquivo regular -> is_file() == False)
                r_dir = self.client.get("/api/crm/debug/screenshots/pap_venda_dir/")
                self.assertEqual(r_dir.status_code, 404)

                # Simula resolve() apontando para fora de downloads_dir (ex.: symlink)
                with patch.object(Path, "resolve", side_effect=[downloads.resolve(), segredo.resolve()]):
                    r_escape = self.client.get("/api/crm/debug/screenshots/pap_venda_link.png/")
                self.assertEqual(r_escape.status_code, 400)

                # Arquivo válido dentro de downloads
                r_ok = self.client.get("/api/crm/debug/screenshots/pap_venda_ok.png/")
                self.assertEqual(r_ok.status_code, 200)
                r_ok.close()

    def test_buscar_fatura_nio_bonus_m10_exige_autenticacao(self) -> None:
        resp_anon = self.client.post("/api/crm/bonus-m10/buscar-fatura-nio/", {}, format="json")
        self.assertIn(resp_anon.status_code, (401, 403))

        self.client.force_authenticate(user=self.user_comum)
        resp_auth = self.client.post("/api/crm/bonus-m10/buscar-fatura-nio/", {}, format="json")
        # Passou da autenticação e validou payload (CPF ausente -> 400)
        self.assertEqual(resp_auth.status_code, 400)


class MetricsReadyManutencaoTests(TestCase):
    def setUp(self) -> None:
        self.rf = RequestFactory()

    @override_settings(METRICS_TOKEN="")
    def test_metrics_sem_token_configurado_retorna_503(self) -> None:
        with patch.dict("os.environ", {"METRICS_TOKEN": ""}, clear=False):
            req = self.rf.get("/metrics/")
            resp = MetricsView.as_view()(req)
        self.assertEqual(resp.status_code, 503)

    @override_settings(METRICS_TOKEN="segredo-metrics-123")
    def test_metrics_token_invalido_retorna_403_e_valido_retorna_200(self) -> None:
        req_sem = self.rf.get("/metrics/")
        self.assertEqual(MetricsView.as_view()(req_sem).status_code, 403)

        req_errado = self.rf.get("/metrics/", HTTP_X_METRICS_TOKEN="errado")
        self.assertEqual(MetricsView.as_view()(req_errado).status_code, 403)

        req_ok = self.rf.get("/metrics/", HTTP_X_METRICS_TOKEN="segredo-metrics-123")
        resp_ok = MetricsView.as_view()(req_ok)
        self.assertEqual(resp_ok.status_code, 200)

    def test_ready_nao_expoe_str_exc(self) -> None:
        req = self.rf.get("/ready/")
        with patch("gestao_equipes.views_health.connection.cursor", side_effect=RuntimeError("senha_do_banco_vazou")):
            resp = ReadyView.as_view()(req)
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn(b"senha_do_banco_vazou", resp.content)

    @override_settings(MANUTENCAO_TOKEN="manut-token-xyz", SECRET_KEY="django-secret-key")
    def test_manutencao_exige_manutencao_token_e_rejeita_secret_key(self) -> None:
        req_secret_key = self.rf.post(
            "/manutencao/",
            {"comando": "corrigir_tipo_venda_pap"},
            HTTP_X_MANUTENCAO_TOKEN="django-secret-key",
        )
        self.assertEqual(ManutencaoView.as_view()(req_secret_key).status_code, 403)

        req_ok = self.rf.post(
            "/manutencao/",
            {"comando": "comando_invalido"},
            HTTP_X_MANUTENCAO_TOKEN="manut-token-xyz",
        )
        # Token aceito, cai na validação de comando permitido -> 400
        self.assertEqual(ManutencaoView.as_view()(req_ok).status_code, 400)


class AuditoriaWebhookEMiddlewareTests(TestCase):
    def setUp(self) -> None:
        self.rf = RequestFactory()

    @override_settings(DEBUG=False, ZENVIA_VOICE_WEBHOOK_SECRET="", SONAX_WEBHOOK_SECRET="")
    def test_webhook_falha_fechado_em_producao_sem_secret(self) -> None:
        req = self.rf.post("/api/crm/auditoria/ligacoes/webhook/", data={}, content_type="application/json")
        resp = AuditoriaLigacaoWebhookView.as_view()(req)
        self.assertEqual(resp.status_code, 503)

    @override_settings(DEBUG=False, ZENVIA_VOICE_WEBHOOK_SECRET="segredo-zenvia", SONAX_WEBHOOK_SECRET="")
    def test_webhook_rejeita_secret_invalido(self) -> None:
        req = self.rf.post(
            "/api/crm/auditoria/ligacoes/webhook/",
            data={},
            content_type="application/json",
            HTTP_X_WEBHOOK_SECRET="errado",
        )
        resp = AuditoriaLigacaoWebhookView.as_view()(req)
        self.assertEqual(resp.status_code, 401)

    def test_middleware_csrf_so_pula_em_rotas_api(self) -> None:
        mw = DisableCsrfForJWT(lambda r: HttpResponse("ok"))

        req_api = self.rf.post("/api/crm/vendas/", HTTP_AUTHORIZATION="Bearer token123")
        res_api = mw.process_view(req_api, lambda r: HttpResponse("ok"), (), {})
        self.assertIsNone(res_api)
        self.assertTrue(getattr(req_api, "csrf_processing_done", False))

        req_web = self.rf.post("/admin/login/", HTTP_AUTHORIZATION="Bearer token123")
        res_web = mw.process_view(req_web, lambda r: HttpResponse("ok"), (), {})
        # Sem cookie/token CSRF em POST fora de /api/, CsrfViewMiddleware rejeita com 403
        self.assertIsNotNone(res_web)
        self.assertEqual(res_web.status_code, 403)


class UsuariosExportarExcelSegurancaTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            username="admin_export_sec",
            password="SenhaSegura!123",
            is_staff=True,
            is_superuser=True,
            senha_pap="SEGREDOPAP999",
            brpronto_senha="SEGREDOBRP888",
        )
        self.sem_senha = Usuario.objects.create_user(
            username="user_sem_cred_sec",
            password="SenhaSegura!123",
            senha_pap="",
            brpronto_senha="",
        )

    def test_exportar_excel_nao_expoe_senhas_em_texto_claro(self) -> None:
        self.client.force_authenticate(user=self.admin)
        resp = self.client.get("/api/usuarios/exportar-excel/")
        self.assertEqual(resp.status_code, 200)

        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        headers = list(rows[0])
        idx_user = headers.index("Username")
        idx_pap = headers.index("Senha PAP")
        idx_brp = headers.index("Br Pronto Senha")

        por_user = {r[idx_user]: r for r in rows[1:]}
        self.assertEqual(por_user["admin_export_sec"][idx_pap], "Sim")
        self.assertEqual(por_user["admin_export_sec"][idx_brp], "Sim")
        self.assertEqual(por_user["user_sem_cred_sec"][idx_pap], "Não")
        self.assertEqual(por_user["user_sem_cred_sec"][idx_brp], "Não")

        # Garante que nenhuma célula contém as senhas reais
        for row in rows:
            for cell in row:
                self.assertNotIn("SEGREDOPAP999", str(cell or ""))
                self.assertNotIn("SEGREDOBRP888", str(cell or ""))
