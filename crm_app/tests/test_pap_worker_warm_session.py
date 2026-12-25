"""Testes unitários do BrowserContext quente em thread dedicada (sem Chromium real)."""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

from django.core.exceptions import SynchronousOnlyOperation
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from crm_app.pap_session_renewal import (
    _CACHE_RENEWED_PREFIX,
    renovar_sessao_bo,
    tentar_renovacao_no_idle_worker,
)
from crm_app.pap_worker_warm_session import (
    PapWarmSessionHolder,
    adquirir_automacao_pap,
    ativar_holder_thread_atual,
    executar_orm_em_thread_limpa,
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
        tids_playwright = set()

        def _factory(**kwargs):
            tids_playwright.add(threading.get_ident())
            inst = _criar_automacao_fake(**kwargs)
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        self.addCleanup(holder.encerrar)
        main_tid = threading.get_ident()
        self.assertNotEqual(holder.worker_thread_id, main_tid)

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
            # Job 1: abre browser quente na thread dedicada
            a1, ok1, _msg1 = holder.obter_ou_iniciar(
                matricula_pap="TT900001",
                senha_pap="S3nh4#Fake",
                vendedor_nome="Status-Online",
            )
            self.assertTrue(ok1)
            self.assertEqual(len(criadas), 1)
            self.assertEqual(a1.iniciar_sessao.call_count, 1)
            self.assertEqual(tids_playwright, {holder.worker_thread_id})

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
        self.addCleanup(holder.encerrar)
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
        self.addCleanup(holder.encerrar)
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
        tids_fechamento = []
        inst = _criar_automacao_fake()
        inst._fechar_sessao.side_effect = lambda **_kw: tids_fechamento.append(
            threading.get_ident()
        )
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
            self.assertEqual(tids_fechamento, [holder.worker_thread_id])
            self.assertIsNone(holder.automacao)

    @override_settings(PAP_WORKER_WARM_CONTEXT_ENABLED=False)
    def test_feature_flag_false_cai_em_cold_start(self):
        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        self.addCleanup(holder.encerrar)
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
    def test_afinidade_thread_dedicada_serializa_playwright_e_bloqueia_acesso_interno_cross_thread(self):
        tids_observados = []

        def _factory(**kwargs):
            tids_observados.append(threading.get_ident())
            return _criar_automacao_fake(**kwargs)

        holder = PapWarmSessionHolder(automation_factory=_factory)
        self.addCleanup(holder.encerrar)
        main_tid = threading.get_ident()

        # 1) Acesso interno direto fora da thread dedicada continua recusado
        with self.assertRaises(RuntimeError) as ctx:
            holder._garantir_mesma_thread()
        self.assertIn("OS thread", str(ctx.exception))

        # 2) Main thread não vê holder no thread_local (apenas a thread dedicada)
        self.assertIsNone(obter_holder_thread_atual())
        holder_na_dedicada = holder.executar_na_thread(obter_holder_thread_atual)
        self.assertIs(holder_na_dedicada, holder)

        # 3) Chamadas públicas vindas da main ou outra thread executam TODAS na mesma thread dedicada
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
            holder.obter_ou_iniciar(matricula_pap="TT900001", senha_pap="S3nh4#Fake")
            tid_check = holder.executar_na_thread(threading.get_ident)

        self.assertEqual(tids_observados, [holder.worker_thread_id])
        self.assertEqual(tid_check, holder.worker_thread_id)
        self.assertNotEqual(holder.worker_thread_id, main_tid)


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
        tids_playwright = set()

        def _factory(**kwargs):
            tids_playwright.add(threading.get_ident())
            inst = _criar_automacao_fake(**kwargs)
            inst.garantir_sessao_ativa.side_effect = lambda *_a, **_k: (
                tids_playwright.add(threading.get_ident()) or True,
                "OK",
            )
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        self.addCleanup(holder.encerrar)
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
            # 1) Job normal abre o holder quente na thread dedicada
            aut1, ok1, _ = holder.obter_ou_iniciar(
                matricula_pap="TT881234",
                senha_pap="S3nh4#Fake",
            )
            self.assertTrue(ok1)
            holder.finalizar_job(sucesso=True)
            self.assertEqual(len(criadas), 1)

            # 2) Renovação preventiva no idle reaproveita o MESMO holder na thread dedicada
            #    enquanto _alocar_bo/_liberar_bo rodam na main thread!
            ok_ren, msg_ren = renovar_sessao_bo(
                self.robo,
                warm_holder=holder,
            )
            self.assertTrue(ok_ren, msg_ren)
            self.assertEqual(len(criadas), 1)
            self.assertEqual(tids_playwright, {holder.worker_thread_id})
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
    def test_run_pap_worker_isola_handler_na_thread_dedicada_e_persiste_orm_na_main_thread(self):
        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.pap_job_fila import PapJobFila

        job = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999990001",
            payload={"telefone": "5521999990001", "cpf": "12345678901"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )
        main_tid = threading.get_ident()
        handler_tids = []
        persist_tids = []

        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        self.addCleanup(holder.encerrar)
        cmd = Command()

        from crm_app.services import pap_job_processor as proc_mod

        persist_orig = proc_mod._persistir_status_job

        def _persist_espiao(*args, **kwargs):
            persist_tids.append(threading.get_ident())
            return persist_orig(*args, **kwargs)

        with (
            patch("crm_app.services.pap_job_processor._bloqueio_operadora", return_value=""),
            patch.object(proc_mod, "_persistir_status_job", side_effect=_persist_espiao),
            patch(
                "crm_app.whatsapp_webhook_handler._executar_consulta_status_online_background",
                side_effect=lambda *_a, **_k: handler_tids.append(threading.get_ident()),
            ),
        ):
            travou = cmd._processar_com_timeout(job, 30, warm_holder=holder)

        self.assertFalse(travou)
        # Handler Playwright rodou exclusivamente na thread dedicada do holder
        self.assertEqual(handler_tids, [holder.worker_thread_id])
        self.assertNotEqual(holder.worker_thread_id, main_tid)
        # Persistência ORM do PapJobFila rodou exclusivamente na main thread limpa
        self.assertEqual(persist_tids, [main_tid])
        job.refresh_from_db()
        self.assertEqual(job.status, PapJobFila.STATUS_CONCLUIDO)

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


class PapWarmAsyncioLoopIsolationTests(TransactionTestCase):
    """Prova real com event loop asyncio ativo na thread Playwright (0 SynchronousOnlyOperation)."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.robo = CredencialRoboPAP.objects.create(
            matricula="TT652271",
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
    def test_ciclo_completo_com_event_loop_asyncio_real_na_thread_playwright_zero_synchronous_only_operation(self):
        """Simula o efeito exato de sync_playwright().start(): event loop asyncio REAL
        ativo na thread dedicada do Playwright durante todo o ciclo de vida:
        obter_ou_iniciar -> job 1 (ORM/liberar_bo/histórico) -> finalizar_job ->
        recuperar_jobs_pap_travados (main) -> job 2 quente (callback erro_contato) ->
        renovar_sessao -> encerrar(), comprovando ZERO SynchronousOnlyOperation.
        """
        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.models import HistoricoConsultaAutomacaoPAP
        from crm_app.pap_job_fila import PapJobFila, recuperar_jobs_pap_travados
        from crm_app.pool_bo_pap import (
            atualizar_historico_consulta_pap_resultado,
            liberar_bo,
            obter_login_bo,
        )

        criadas = []
        tids_playwright = set()
        prova_negativa_ok = []

        def _factory(**kwargs):
            tids_playwright.add(threading.get_ident())
            inst = _criar_automacao_fake(**kwargs)
            inst.garantir_sessao_ativa.side_effect = lambda *_a, **_k: (
                tids_playwright.add(threading.get_ident()) or True,
                "OK",
            )
            criadas.append(inst)
            return inst

        holder = PapWarmSessionHolder(automation_factory=_factory)
        self.addCleanup(holder.encerrar)
        main_tid = threading.get_ident()
        cmd = Command()

        def _rodar_sob_event_loop_real(fn):
            """Executa `fn` dentro de um event loop asyncio REAL ativo na thread dedicada,
            exatamente como o greenlet do Playwright Sync deixa `asyncio.get_running_loop()`."""
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _coro():
                    return fn()

                return loop.run_until_complete(_coro())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

        # Envelopa o handler para manter um event loop asyncio REAL em execução
        # dentro da thread dedicada do Playwright (igual ao sync_playwright().start()).
        def _handler_job1(telefone: str, *_args):
            def _dentro_do_loop():
                # Prova negativa: ORM direto na thread com event loop REAL dispara SynchronousOnlyOperation!
                try:
                    CredencialRoboPAP.objects.count()
                except SynchronousOnlyOperation:
                    prova_negativa_ok.append(True)
                else:
                    raise AssertionError("Esperava SynchronousOnlyOperation em chamada ORM direta sob loop asyncio")

                bo, err = obter_login_bo(telefone, None, tipo_automacao="credito")
                self.assertIsNone(err)
                self.assertIsNotNone(bo)

                aut, gerenciada, ok, _msg = adquirir_automacao_pap(
                    matricula_pap=bo.matricula,
                    senha_pap=bo.senha,
                    vendedor_nome="Credito-Job1",
                )
                self.assertTrue(gerenciada)
                self.assertTrue(ok)
                self.assertIsNotNone(aut)

                # Simula callbacks ORM no meio/fim do job (liberar_bo + histórico + helper explícito)
                liberar_automacao_pap(aut, gerenciada_pelo_holder=gerenciada, sucesso=True)
                liberar_bo(bo.id, telefone)
                atualizar_historico_consulta_pap_resultado(
                    vendedor_telefone=telefone,
                    bo_usuario=bo,
                    tipo_automacao="credito",
                    sucesso=True,
                    mensagem_resultado="APROVADO",
                )
                total_hist = executar_orm_em_thread_limpa(
                    lambda: HistoricoConsultaAutomacaoPAP.objects.filter(
                        telefone_solicitante=telefone
                    ).count()
                )
                self.assertEqual(total_hist, 1)

            _rodar_sob_event_loop_real(_dentro_do_loop)

        def _handler_job2_erro_contato(telefone: str, *_args):
            """Reproduz exatamente o cenário das 21:58:38 (erro_contato no 2º job quente)."""
            def _dentro_do_loop():
                bo, err = obter_login_bo(telefone, None, tipo_automacao="status")
                self.assertIsNone(err)
                self.assertIsNotNone(bo)

                aut, gerenciada, ok, _msg = adquirir_automacao_pap(
                    matricula_pap=bo.matricula,
                    senha_pap=bo.senha,
                    vendedor_nome="Status-Job2",
                )
                self.assertTrue(gerenciada)
                self.assertTrue(ok)
                # Simula falha de negócio (erro_contato) encerrando automação + liberando BO + histórico
                liberar_automacao_pap(aut, gerenciada_pelo_holder=gerenciada, sucesso=False)
                liberar_bo(bo.id, telefone)
                atualizar_historico_consulta_pap_resultado(
                    vendedor_telefone=telefone,
                    bo_usuario=bo,
                    tipo_automacao="status",
                    sucesso=False,
                    mensagem_resultado="erro_contato simulado",
                )

            _rodar_sob_event_loop_real(_dentro_do_loop)

        job1 = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999991111",
            payload={"telefone": "5521999991111", "cpf": "12345678901"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )
        job2 = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999992222",
            payload={"telefone": "5521999992222", "cpf": "12345678902"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )

        handlers_seq = iter([_handler_job1, _handler_job2_erro_contato])

        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT652271.json", "cache", 1000.0),
            ),
            patch("crm_app.services.pap_job_processor._bloqueio_operadora", return_value=""),
            patch(
                "crm_app.whatsapp_webhook_handler._executar_consulta_status_online_background",
                side_effect=lambda *a, **k: next(handlers_seq)(*a, **k),
            ),
        ):
            # 1) Job 1 sob event loop asyncio real na thread dedicada
            travou1 = cmd._processar_com_timeout(job1, 30, warm_holder=holder)
            self.assertFalse(travou1)
            self.assertEqual(prova_negativa_ok, [True])

            # Main thread livre de asyncio: recuperar_jobs_pap_travados() roda com 0 SynchronousOnlyOperation!
            stats1 = recuperar_jobs_pap_travados()
            self.assertIsInstance(stats1, dict)

            # 2) Job 2 quente (reaproveita mesmo BrowserContext, simula erro_contato)
            travou2 = cmd._processar_com_timeout(job2, 30, warm_holder=holder)
            self.assertFalse(travou2)
            stats2 = recuperar_jobs_pap_travados()
            self.assertIsInstance(stats2, dict)

            # 3) Renovação preventiva de 45 min no mesmo holder quente
            ok_ren, msg_ren = renovar_sessao_bo(self.robo, warm_holder=holder)
            self.assertTrue(ok_ren, msg_ren)

            # 4) Shutdown limpo
            holder.encerrar()

        # Verificações finais: 0 SynchronousOnlyOperation, 1 único BrowserContext, 1 única OS thread dedicada
        job1.refresh_from_db()
        job2.refresh_from_db()
        self.robo.refresh_from_db()
        self.assertEqual(job1.status, PapJobFila.STATUS_CONCLUIDO)
        self.assertEqual(job2.status, PapJobFila.STATUS_CONCLUIDO)
        self.assertFalse(self.robo.em_uso)
        self.assertEqual(len(criadas), 1)
        self.assertEqual(tids_playwright, {holder.worker_thread_id})
        self.assertNotIn(main_tid, tids_playwright)

        historicos = list(
            HistoricoConsultaAutomacaoPAP.objects.order_by("id").values_list(
                "status_execucao", "mensagem_resultado"
            )
        )
        self.assertEqual(
            historicos,
            [
                (HistoricoConsultaAutomacaoPAP.STATUS_SUCESSO, "APROVADO"),
                (HistoricoConsultaAutomacaoPAP.STATUS_ERRO, "erro_contato simulado"),
            ],
        )

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        ASSERTIVA_CREDITO_ENABLED=False,
        PAP_HEADLESS=True,
    )
    def test_handler_real_credito_erro_contato_sob_event_loop_asyncio_zero_synchronous_only_operation(self):
        """Reproduz o caminho exato das 21:58:38 (if erro_contato: em _executar_analise_credito_background_impl)
        rodando na thread dedicada sob event loop asyncio REAL — garante 0 SynchronousOnlyOperation."""
        from crm_app.models import (
            AnaliseCreditoHistorico,
            HistoricoConsultaAutomacaoPAP,
            SessaoWhatsapp,
        )
        from crm_app.whatsapp_webhook_handler import _executar_analise_credito_background_impl
        from usuarios.models import Usuario

        usuario = Usuario.objects.create_user(
            username="vendedor_credito_warm_test",
            password="x",
            matricula_pap="TT652271",
        )
        telefone = "5521999997777"
        SessaoWhatsapp.objects.create(telefone=telefone, etapa="credito_cpf", dados_temp={"x": 1})

        inst_fake = _criar_automacao_fake(matricula_pap="TT652271")
        inst_fake._preparar_novo_pedido_etapa1.return_value = (True, "OK")
        inst_fake.listar_matriculas_vendedor_no_pap.return_value = ["TT652271"]
        inst_fake.obter_cache_matriculas_pap_dropdown.return_value = ["TT652271"]
        inst_fake._concluir_novo_pedido_etapa1.return_value = (True, "OK")
        inst_fake.validar_tela_pronta_para_cep.return_value = (True, "OK")
        inst_fake.etapa3_cadastro_cliente.return_value = (True, "OK", None)
        inst_fake.etapa4_contato.return_value = (
            False,
            "Erro de contato simulado (21:58:38)",
            None,
            None,
        )

        holder = PapWarmSessionHolder(automation_factory=lambda **_kw: inst_fake)
        self.addCleanup(holder.encerrar)

        class _ResultadoEnderecoFake:
            sucesso = True
            mensagem = "OK"
            endereco = None
            bloqueios: list[str] = []
            usou_fallback = False

        mensagens_enviadas: list[str] = []

        def _rodar_em_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def _coro():
                    _executar_analise_credito_background_impl(
                        telefone, usuario.id, "52998224725"
                    )

                loop.run_until_complete(_coro())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

        with (
            patch(
                "crm_app.pap_session_store.obter_metadados_sessao_cache",
                return_value={"updated_at": 1000.0, "has_pap_auth": True},
            ),
            patch(
                "crm_app.pap_session_store.preparar_sessao_com_metadados",
                return_value=("/tmp/pap_session_TT652271.json", "cache", 1000.0),
            ),
            patch(
                "crm_app.services.credito_pap_service.consultar_viabilidade_com_fallback",
                return_value=_ResultadoEnderecoFake(),
            ),
            patch(
                "crm_app.controle_tts_service.obter_matricula_tt_para_credito_pap",
                return_value="TT652271",
            ),
            patch("crm_app.controle_tts_service.registrar_uso_tt_credito"),
            patch(
                "crm_app.whatsapp_service.WhatsAppService.enviar_mensagem_texto",
                side_effect=lambda _tel, txt, **_k: (mensagens_enviadas.append(txt) or True, "ok"),
            ),
        ):
            holder.executar_na_thread(_rodar_em_loop)

        self.robo.refresh_from_db()
        self.assertFalse(self.robo.em_uso)
        analise = AnaliseCreditoHistorico.objects.get(telefone_solicitante=telefone)
        self.assertEqual(analise.status_execucao, AnaliseCreditoHistorico.STATUS_ERRO)
        self.assertIn("Erro de contato simulado", analise.resultado_detalhe or "")
        hist = HistoricoConsultaAutomacaoPAP.objects.get(telefone_solicitante=telefone)
        self.assertEqual(hist.status_execucao, HistoricoConsultaAutomacaoPAP.STATUS_ERRO)
        sessao = SessaoWhatsapp.objects.get(telefone=telefone)
        self.assertEqual(sessao.etapa, "inicial")
        self.assertTrue(any("Erro de contato simulado" in m for m in mensagens_enviadas))


class PapWarmWatchdogTests(TransactionTestCase):
    """Testes multi-thread do timeout/reciclagem na thread dedicada (TransactionTestCase)."""

    def setUp(self):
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
        PAP_WORKER_MIN_WATCHDOG_SECONDS=0.05,
        PAP_WORKER_WATCHDOG_HARD_EXIT_SECONDS=5.0,
    )
    def test_watchdog_warm_nao_libera_credencial_enquanto_job_ativo_e_so_libera_apos_reciclar(self):
        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.pap_job_fila import PapJobFila

        self.robo.em_uso = True
        self.robo.save(update_fields=["em_uso"])

        job = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999990003",
            payload={"telefone": "5521999990003", "cpf": "12345678901"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )

        watchdog_disparou = threading.Event()
        eventos: list[str] = []
        em_uso_durante_job: list[bool] = []
        reciclar_tids: list[int] = []
        handler_tids: list[int] = []

        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)
        self.addCleanup(holder.encerrar)
        reciclar_orig = holder._reciclar_interno

        def _reciclar_espiao(**kwargs):
            reciclar_tids.append(threading.get_ident())
            eventos.append("holder_reciclou")
            return reciclar_orig(**kwargs)

        holder._reciclar_interno = _reciclar_espiao  # type: ignore[method-assign]

        cmd = Command()
        tratar_orig = cmd._tratar_timeout_job
        liberar_orig = cmd._liberar_locks_timeout_job

        def _tratar_espiao(j, t_seg, *, liberar_credencial=True):
            tratar_orig(j, t_seg, liberar_credencial=liberar_credencial)
            eventos.append(f"watchdog_tratou(liberar={liberar_credencial})")
            watchdog_disparou.set()

        def _liberar_espiao(j):
            eventos.append("credencial_liberada")
            liberar_orig(j)

        def _job_lento(*_args, **_kwargs):
            handler_tids.append(threading.get_ident())
            self.assertTrue(
                watchdog_disparou.wait(timeout=3.0),
                "timeout deveria ter disparado",
            )
            # Enquanto o job/Chromium ainda está ativo na thread dedicada, em_uso DEVE permanecer True!
            self.robo.refresh_from_db()
            em_uso_durante_job.append(self.robo.em_uso)

        with (
            patch("crm_app.services.pap_job_processor._bloqueio_operadora", return_value=""),
            patch.object(cmd, "_tratar_timeout_job", side_effect=_tratar_espiao),
            patch.object(cmd, "_liberar_locks_timeout_job", side_effect=_liberar_espiao),
            patch("crm_app.management.commands.run_pap_worker._notificar_falha_definitiva"),
            patch(
                "crm_app.whatsapp_webhook_handler._executar_consulta_status_online_background",
                side_effect=_job_lento,
            ),
        ):
            travou = cmd._processar_com_timeout(job, 0.05, warm_holder=holder)

        self.assertTrue(travou)
        # 1) Job e reciclagem rodaram na MESMA OS thread dedicada do holder (nunca na main thread)
        self.assertEqual(handler_tids, [holder.worker_thread_id])
        self.assertEqual(reciclar_tids, [holder.worker_thread_id])
        self.assertNotEqual(holder.worker_thread_id, threading.get_ident())
        # 2) Durante o job vivo, a credencial NÃO foi liberada (zero corrida com VENDER)
        self.assertEqual(em_uso_durante_job, [True])
        # 3) Ordem estrita: timeout (liberar=False) -> holder.reciclar() na thread dedicada -> liberar locks
        self.assertEqual(
            eventos,
            ["watchdog_tratou(liberar=False)", "holder_reciclou", "credencial_liberada"],
        )
        # 4) Após reciclagem na thread dedicada, credencial foi liberada e job marcado como erro
        self.robo.refresh_from_db()
        self.assertFalse(self.robo.em_uso)
        job.refresh_from_db()
        self.assertEqual(job.status, PapJobFila.STATUS_ERRO)

    @override_settings(
        PAP_WORKER_WARM_CONTEXT_ENABLED=True,
        PAP_WORKER_MIN_WATCHDOG_SECONDS=0.05,
        PAP_WORKER_WATCHDOG_HARD_EXIT_SECONDS=0.05,
    )
    def test_watchdog_warm_hard_exit_em_zumbi_e_startup_libera_apenas_lock_orfao(self):
        from datetime import timedelta

        from django.utils import timezone

        from crm_app.management.commands.run_pap_worker import Command
        from crm_app.pap_job_fila import PapJobFila

        agora = timezone.now()
        self.robo.em_uso = True
        self.robo.ultimo_uso = agora - timedelta(seconds=10)
        self.robo.save(update_fields=["em_uso", "ultimo_uso"])

        esteira = CredencialRoboPAP.objects.create(
            matricula="TT833888",
            senha="S3nh4#Fake",
            funcao="CONSULTA_ESTEIRA",
            ativo=True,
            em_uso=True,
            ultimo_uso=agora - timedelta(seconds=10),
        )
        outro_bot_recente = CredencialRoboPAP.objects.create(
            matricula="TT889999",
            senha="S3nh4#Fake",
            funcao="WHATSAPP_BOT",
            ativo=True,
            em_uso=True,
            ultimo_uso=agora + timedelta(minutes=5),
        )

        job = PapJobFila.objects.create(
            tipo="status_online",
            telefone="5521999990004",
            payload={"telefone": "5521999990004", "cpf": "12345678901"},
            status=PapJobFila.STATUS_PROCESSANDO,
        )

        liberar_zumbi = threading.Event()
        em_uso_no_hard_exit: list[bool] = []
        cmd = Command()
        holder = PapWarmSessionHolder(automation_factory=_criar_automacao_fake)

        def _fake_exit(code: int = 1):
            self.robo.refresh_from_db()
            em_uso_no_hard_exit.append(self.robo.em_uso)
            liberar_zumbi.set()

        def _job_zumbi(*_args, **_kwargs):
            liberar_zumbi.wait(timeout=3.0)

        with (
            patch("crm_app.services.pap_job_processor._bloqueio_operadora", return_value=""),
            patch.object(cmd, "_forcar_saida_zumbi", side_effect=_fake_exit),
            patch("crm_app.management.commands.run_pap_worker._notificar_falha_definitiva"),
            patch(
                "crm_app.whatsapp_webhook_handler._executar_consulta_status_online_background",
                side_effect=_job_zumbi,
            ),
        ):
            cmd._processar_com_timeout(job, 0.05, warm_holder=holder)

        # Libera e encerra a thread dedicada após o teste
        liberar_zumbi.set()
        holder.encerrar(timeout=3.0)

        # No momento do hard-exit (processo ainda vivo), em_uso permanecia True
        self.assertEqual(em_uso_no_hard_exit, [True])

        # Simula startup do novo container após os._exit(1) ter matado o processo anterior:
        # self.robo ficou órfão (ultimo_uso <= job.concluido_em) e outro_bot_recente iniciou depois
        self.robo.em_uso = True
        self.robo.ultimo_uso = agora - timedelta(seconds=10)
        self.robo.save(update_fields=["em_uso", "ultimo_uso"])
        outro_bot_recente.em_uso = True
        outro_bot_recente.ultimo_uso = timezone.now() + timedelta(minutes=5)
        outro_bot_recente.save(update_fields=["em_uso", "ultimo_uso"])

        liberados = cmd._liberar_credencial_orfa_apos_restart()
        self.assertEqual(liberados, 1)
        self.robo.refresh_from_db()
        esteira.refresh_from_db()
        outro_bot_recente.refresh_from_db()
        self.assertFalse(self.robo.em_uso)
        self.assertTrue(esteira.em_uso)
        self.assertTrue(outro_bot_recente.em_uso)
