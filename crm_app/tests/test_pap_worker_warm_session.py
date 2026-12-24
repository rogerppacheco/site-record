"""Testes unitários do BrowserContext quente no site-record-pap (sem Chromium real)."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from crm_app.pap_session_renewal import (
    _CACHE_RENEWED_PREFIX,
    renovar_sessao_bo,
    tentar_renovacao_no_idle_worker,
)
from crm_app.pap_worker_warm_session import (
    PapWarmSessionHolder,
    adquirir_automacao_pap,
    ativar_holder_thread_atual,
    liberar_automacao_pap,
    obter_holder_thread_atual,
)
from usuarios.models import CredencialRoboPAP


def _criar_automacao_fake(matricula_pap: str = "TT900001", **kwargs):
    """Cria instância fake de PAPNioAutomation com browser/context/pages simulados."""
    inst = MagicMock()
    inst.matricula_pap = matricula_pap
    inst.senha_pap = kwargs.get("senha_pap", "S3nh4#Fake")
    inst.vendedor_nome = kwargs.get("vendedor_nome", "Worker")
    inst.headless = kwargs.get("headless", True)
    inst.capture_screenshots = kwargs.get("capture_screenshots", False)
    inst.optimize_for_credit = kwargs.get("optimize_for_credit", True)
    inst.telefone_aviso_mfa = kwargs.get("telefone_aviso_mfa", "")
    inst.url_pos_login = kwargs.get("url_pos_login")
    inst.sessao_iniciada = True
    inst.logado = True
    inst.erros = []
    inst.captured_global_xhrs = []

    page_principal = MagicMock()
    page_principal.is_closed.return_value = False
    page_principal.url = "https://pap.niointernet.com.br/acompanhamento-de-vendas"

    context = MagicMock()
    context.pages = [page_principal]
    browser = MagicMock()
    browser.is_connected.return_value = True

    inst.page = page_principal
    inst.context = context
    inst.browser = browser
    inst.iniciar_sessao.return_value = (True, "OK")
    inst.garantir_sessao_ativa.return_value = (True, "OK")
    inst._sessao_pap_autenticada.return_value = True
    inst._persistir_storage_state.return_value = None
    inst._fechar_sessao.return_value = None
    return inst


class PapWarmSessionHolderTests(SimpleTestCase):
    def tearDown(self):
        ativar_holder_thread_atual(None)

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_WORKER_MAX_JOBS_PER_BROWSER=100,
        PAP_WORKER_MAX_BROWSER_AGE_MIN=360,
    )
    def test_reusa_mesmo_browser_context_entre_dois_jobs_e_fecha_abas_extras(self):
        criadas = []

        def _factory(**kwargs):
            inst = _criar_automacao_fake(**kwargs)
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT900001.json", "cache", 1000.0),
            ),
        ):
            # Job 1: abre browser quente
            a1, ok1, _msg1 = holder.obter_ou_iniciar(
                matricula_pap="TT900001",
                senha_pap="S3nh4#Fake",
                vendedor_nome="Status-Online",
            )
            self.assertTrue(ok1)
            self.assertEqual(len(criadas), 1)
            self.assertEqual(a1.iniciar_sessao.call_count, 1)

            # Simula popup/aba extra aberta durante o job 1
            aba_extra = MagicMock()
            aba_extra.is_closed.return_value = False
            a1.context.pages = [a1.page, aba_extra]
            holder.finalizar_job(sucesso=True)
            aba_extra.close.assert_called_once()
            a1._persistir_storage_state.assert_called_once()
            a1._fechar_sessao.assert_not_called()

            # Job 2: mesma matrícula e Redis igual -> reusa EXATAMENTE o mesmo BrowserContext
            a2, ok2, _msg2 = holder.obter_ou_iniciar(
                matricula_pap="TT900001",
                senha_pap="S3nh4#Fake",
                vendedor_nome="Credito-vendedor1",
                telefone_aviso_mfa="5521999990000",
            )
            self.assertTrue(ok2)
            self.assertIs(a2, a1)
            self.assertEqual(len(criadas), 1)
            self.assertEqual(a1.iniciar_sessao.call_count, 1)
            self.assertEqual(a1.garantir_sessao_ativa.call_count, 1)
            self.assertEqual(a2.vendedor_nome, "Credito-vendedor1")
            self.assertEqual(a2.telefone_aviso_mfa, "5521999990000")

            holder.finalizar_job(sucesso=True)
            self.assertEqual(holder.jobs_atendidos, 2)

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_WORKER_MAX_JOBS_PER_BROWSER=100,
        PAP_WORKER_MAX_BROWSER_AGE_MIN=360,
    )
    def test_recarrega_contexto_quando_redis_updated_at_avanca(self):
        criadas = []

        def _factory(**kwargs):
            inst = _criar_automacao_fake(**kwargs)
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        meta_redis = {"updated_at": 1000.0, "has_pap_auth": True}

        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                side_effect=lambda _m: dict(meta_redis),
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                side_effect=lambda _m: (
                    "/tmp/pap_session_TT900001.json",
                    "cache",
                    meta_redis["updated_at"],
                ),
            ),
        ):
            a1, ok1, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok1)
            holder.finalizar_job(sucesso=True)
            self.assertEqual(len(criadas), 1)
            self.assertEqual(holder.last_loaded_updated_at, 1000.0)

            # Outro serviço (ex.: VENDER ou sync noturno) gravou sessão mais nova no Redis
            meta_redis["updated_at"] = 2500.0

            a2, ok2, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok2)
            self.assertEqual(len(criadas), 2)
            self.assertIsNot(a2, a1)
            a1._fechar_sessao.assert_called_once()
            self.assertEqual(holder.last_loaded_updated_at, 2500.0)

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_WORKER_MAX_JOBS_PER_BROWSER=2,
        PAP_WORKER_MAX_BROWSER_AGE_MIN=10,
    )
    def test_recicla_por_crash_target_closed_por_limite_de_jobs_e_por_idade(self):
        criadas = []
        agora = [100.0]

        def _factory(**kwargs):
            inst = _criar_automacao_fake(**kwargs)
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory, clock=lambda: agora[0])
        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT900001.json", "cache", 1000.0),
            ),
        ):
            # 1) Crash TargetClosedError força reciclagem imediata no finalizar_job
            a1, ok1, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok1)
            holder.finalizar_job(
                sucesso=False,
                exc=RuntimeError("TargetClosedError: Target page, context or browser has been closed"),
            )
            self.assertIsNone(holder.automacao)
            a1._fechar_sessao.assert_called_once()

            # 2) Novo browser abre e atinge limite max_jobs=2 -> recicla preventivamente
            a2, ok2, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok2)
            self.assertEqual(len(criadas), 2)
            holder.finalizar_job(sucesso=True)
            self.assertIsNotNone(holder.automacao)  # job 1/2 ainda quente

            a3, ok3, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertIs(a3, a2)
            holder.finalizar_job(sucesso=True)
            self.assertIsNone(holder.automacao)  # atingiu limite 2/2 -> reciclou salvando storage_state
            self.assertGreaterEqual(a2._persistir_storage_state.call_count, 2)
            a2._fechar_sessao.assert_called_once()

            # 3) Novo browser abre e excede max_age (10 min = 600s) -> recicla preventivamente
            a4, ok4, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok4)
            self.assertEqual(len(criadas), 3)
            agora[0] += 601.0
            a5, ok5, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok5)
            self.assertIsNot(a5, a4)
            a4._fechar_sessao.assert_called_once()

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_WORKER_MAX_JOBS_PER_BROWSER=100,
        PAP_WORKER_MAX_BROWSER_AGE_MIN=360,
    )
    def test_shutdown_faz_flush_de_storage_state_e_fecha_limpo(self):
        inst = _criar_automacao_fake()
        holder = PapWarmSessionHolder(automation_factory=lambda **kw: inst)
        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT900001.json", "cache", 1000.0),
            ),
        ):
            _, ok, _ = holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            self.assertTrue(ok)
            holder.encerrar()
            inst._persistir_storage_state.assert_called_once()
            inst._fechar_sessao.assert_called_once()
            self.assertIsNone(holder.automacao)

    @override_settings(PAP_WORKER_WARM_CONTEXT_ENABLED=False)
    def test_feature_flag_false_cai_em_cold_start(self):
        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        ativar_holder_thread_atual(holder)
        self.assertIsNone(obter_holder_thread_atual())

        inst_cold = _criar_automacao_fake()
        with patch("crm_app.services_pap_nio.PAPNioAutomation", return_value=inst_cold) as mock_cls:
            aut, gerenciada, ok, _msg = adquirir_automacao_pap(
                matricula_pap="TT900001",
                senha_pap="S3nh4#Fake",
            )
            self.assertTrue(ok)
            self.assertFalse(gerenciada)
            self.assertIs(aut, inst_cold)
            mock_cls.assert_called_once()
            liberar_automacao_pap(aut, gerenciada_pelo_holder=gerenciada, sucesso=True)
            inst_cold._fechar_sessao.assert_called_once()

    @override_settings(PAP_WORKER_WARM_CONTEXT_ENABLED=True)
    def test_afinidade_thread_recusa_uso_de_outra_os_thread(self):
        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        erros = []

        def _outra_thread():
            try:
                holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            except RuntimeError as exc:
                erros.append(str(exc))

        t = threading.Thread(target=_outra_thread)
        t.start()
        t.join(timeout=5)
        self.assertEqual(len(erros), 1)
        self.assertIn("OS thread", erros[0])


class PapWarmRenewalAndWorkerTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.robo = CredencialRoboPAP.objects.create(
            matricula="TT881234",
            senha="S3nh4#Fake",
            funcao="WHATSAPP_BOT",
            ativo=True,
            em_uso=False,
        )

    def tearDown(self):
        ativar_holder_thread_atual(None)

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_SESSION_RENEWAL_ENABLED=True,
        PAP_SESSION_RENEWAL_INTERVAL_MIN=45,
        PAP_HEADLESS=True,
    )
    def test_renovacao_preventiva_reaproveita_holder_quente_sem_abrir_segundo_chromium(self):
        from django.core.cache import cache

        criadas = []

        def _factory(**kwargs):
            inst = _criar_automacao_fake(**kwargs)
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT881234.json", "cache", 1000.0),
            ),
            patch("crm_app.services_pap_nio.PAPNioAutomation") as mock_cold_cls,
        ):
            # 1) Job normal abre o holder quente
            aut1, ok1, _ = holder.obter_ou_iniciar(
                matricula_pap="TT881234",
                senha_pap="S3nh4#Fake",
            )
            self.assertTrue(ok1)
            holder.finalizar_job(sucesso=True)
            self.assertEqual(len(criadas), 1)

            # 2) Renovação preventiva no idle reaproveita o MESMO holder (sem 2º Chromium!)
            ok_ren, msg_ren = renovar_sessao_bo(
                self.robo,
                warm_holder=holder,
            )
            self.assertTrue(ok_ren, msg_ren)
            self.assertEqual(len(criadas), 1)
            mock_cold_cls.assert_not_called()
            aut1.garantir_sessao_ativa.assert_called_once()
            self.assertGreaterEqual(aut1._persistir_storage_state.call_count, 2)
            # Flag de renovação gravada no cache e credencial liberada
            self.assertIsNotNone(cache.get(f"{_CACHE_RENEWED_PREFIX}TT881234"))
            self.robo.refresh_from_db()
            self.assertFalse(self.robo.em_uso)

            # 3) tentar_renovacao_no_idle_worker já respeita intervalo e retorna tentados=0
            stats_idle = tentar_renovacao_no_idle_worker(warm_holder=holder)
            self.assertEqual((stats_idle or {}).get("tentados", 0), 0)

    @override_settings(PAP_WORKER_WARM_CONTEXT_ENABLED=True)
    def test_run_pap_worker_executa_job_na_mesma_os_thread_quando_warm_ativo(self):
        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.pap_job_fila import PapJobFila

        job = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999990001",
            payload={"telefone": "5521999990001"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )
        main_tid = threading.get_ident()
        job_tids = []

        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        cmd = Command()
        with patch(
            "crm_app.management.commands.run_pap_worker.processar_job",
            side_effect=lambda _j: job_tids.append(threading.get_ident()),
        ):
            travou = cmd._processar_com_timeout(job, 30, warm_holder=holder)

        self.assertFalse(travou)
        self.assertEqual(job_tids, [main_tid])

    @override_settings(PAP_WORKER_WARM_CONTEXT_ENABLED=False)
    def test_run_pap_worker_usa_thread_dedicada_quando_flag_false(self):
        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.pap_job_fila import PapJobFila

        job = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999990002",
            payload={"telefone": "5521999990002"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )
        main_tid = threading.get_ident()
        job_tids = []

        cmd = Command()
        with patch(
            "crm_app.management.commands.run_pap_worker.processar_job",
            side_effect=lambda _j: job_tids.append(threading.get_ident()),
        ):
            travou = cmd._processar_com_timeout(job, 30, warm_holder=None)

        self.assertFalse(travou)
        self.assertEqual(len(job_tids), 1)
        self.assertNotEqual(job_tids[0], main_tid)
