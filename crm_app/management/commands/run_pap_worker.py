"""
Worker dedicado para automações Playwright/PAP (fila PostgreSQL).

Uso: python manage.py run_pap_worker
Railway: serviço site-record-pap com PAP_WORKER_MODE=true
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time
from datetime import timedelta
from typing import Optional

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from crm_app.db_resilience import (
    force_close_db_connections,
    is_db_connection_lost,
    retry_on_db_connection_error,
)
from crm_app.pap_job_fila import PapJobFila, recuperar_jobs_pap_travados, reivindicar_proximo_job
from crm_app.pap_worker_warm_session import (
    PapWarmSessionHolder,
    ativar_holder_thread_atual,
    warm_context_enabled,
)
from crm_app.services.pap_job_processor import (
    _notificar_falha_definitiva,
    processar_job,
)
from crm_app.services.whatsapp.preflight import checar_config_outbound

logger = logging.getLogger(__name__)

# Após N timeouts seguidos, Playwright pode estar zumbi — aí sim reinicia o processo.
_TIMEOUTS_SEGUIDOS_PARA_RESTART = 3
_PREFIXO_ERRO_TIMEOUT = "Job abandonado: timeout de "


def _timeout_job_segundos(tipo: str) -> int:
    # Cobre 1 MFA (~180s) + trabalho do fluxo sem derrubar o worker.
    defaults = {
        "status_online": 420,
        "consulta_pedido": 420,
        "analise_credito": 480,
        "link_pagamento": 420,
    }
    base = int(getattr(settings, "PAP_JOB_TIMEOUT_SECONDS", 0) or 0)
    if base > 0:
        return base
    return defaults.get(tipo, 420)


class Command(BaseCommand):
    help = "Processa fila de jobs PAP (Playwright) em processo dedicado."

    def _forcar_saida_zumbi(self, code: int = 1) -> None:
        """Encerra processo imediatamente quando a main thread fica presa em Chromium zumbi."""
        os._exit(code)

    def _liberar_credencial_orfa_apos_restart(self) -> int:
        """No startup após hard-exit por watchdog, libera apenas lock órfão do timeout anterior."""
        try:
            from usuarios.models import CredencialRoboPAP

            janela = timezone.now() - timedelta(minutes=15)
            ultimo_timeout = (
                PapJobFila.objects.filter(
                    status=PapJobFila.STATUS_ERRO,
                    concluido_em__gte=janela,
                    erro__startswith=_PREFIXO_ERRO_TIMEOUT,
                )
                .order_by("-concluido_em")
                .first()
            )
            if not ultimo_timeout or not ultimo_timeout.concluido_em:
                return 0
            liberados = CredencialRoboPAP.objects.filter(
                funcao="WHATSAPP_BOT",
                em_uso=True,
                ultimo_uso__lte=ultimo_timeout.concluido_em,
            ).update(em_uso=False)
            if liberados:
                logger.info(
                    "[PAP_WORKER] Startup liberou CredencialRoboPAP órfã após timeout do job %s (count=%s).",
                    ultimo_timeout.id,
                    liberados,
                )
            return liberados
        except Exception:
            logger.exception("[PAP_WORKER] Falha ao checar credencial órfã no startup")
            return 0

    def handle(self, *args, **options):
        intervalo = float(getattr(settings, "PAP_WORKER_POLL_SECONDS", 2.0))
        self._running = True
        ciclos_sem_job = 0
        timeouts_seguidos = 0
        warm_ativo = warm_context_enabled()
        warm_holder: Optional[PapWarmSessionHolder] = PapWarmSessionHolder() if warm_ativo else None
        ativar_holder_thread_atual(warm_holder)

        def _shutdown(signum=None, frame=None):
            self.stdout.write(self.style.WARNING(f"[PAP_WORKER] Sinal {signum} — encerrando..."))
            self._running = False

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        stats = retry_on_db_connection_error(
            recuperar_jobs_pap_travados,
            label="recuperar_jobs_pap_travados_startup",
        )
        self._liberar_credencial_orfa_apos_restart()
        self.stdout.write(self.style.SUCCESS(
            f"[PAP_WORKER] Iniciado (poll={intervalo}s, warm_context={warm_ativo}). "
            f"PAP_WORKER_MODE={getattr(settings, 'PAP_WORKER_MODE', False)} "
            f"recuperacao={stats}"
        ))

        faltando = checar_config_outbound("PAP_WORKER")
        if faltando:
            self.stderr.write(self.style.ERROR(
                f"[PAP_WORKER] Sem credenciais de envio: {', '.join(faltando)}"
            ))

        try:
            while self._running:
                try:
                    # Poll longo sem ORM: descarta conexão ociosa antes de tocar no banco.
                    force_close_db_connections()

                    # A cada ~30s sem job (ou sempre antes de reivindicar periodicamente)
                    if ciclos_sem_job == 0 or ciclos_sem_job % 15 == 0:
                        retry_on_db_connection_error(
                            recuperar_jobs_pap_travados,
                            label="recuperar_jobs_pap_travados",
                        )

                    job = retry_on_db_connection_error(
                        reivindicar_proximo_job,
                        label="reivindicar_proximo_job",
                    )
                    if not job:
                        ciclos_sem_job += 1
                        # Idle: renova no máximo 1 BO por intervalo (reaproveita holder quente na mesma thread).
                        try:
                            from crm_app.pap_session_renewal import tentar_renovacao_no_idle_worker

                            if tentar_renovacao_no_idle_worker(warm_holder=warm_holder):
                                force_close_db_connections()
                        except Exception:
                            logger.exception("[PAP_WORKER] Falha na renovação preventiva de sessão")
                            force_close_db_connections()
                        time.sleep(intervalo)
                        continue

                    ciclos_sem_job = 0
                    timeout_seg = _timeout_job_segundos(job.tipo)
                    self.stdout.write(
                        f"[PAP_WORKER] Job {job.id} tipo={job.tipo} timeout={timeout_seg}s"
                    )
                    travou = self._processar_com_timeout(
                        job,
                        timeout_seg,
                        warm_holder=warm_holder,
                    )
                    if travou:
                        timeouts_seguidos += 1
                        self.stdout.write(self.style.ERROR(
                            f"[PAP_WORKER] Job {job.id} excedeu {timeout_seg}s "
                            f"(timeouts seguidos={timeouts_seguidos})."
                        ))
                        force_close_db_connections()
                        if timeouts_seguidos >= _TIMEOUTS_SEGUIDOS_PARA_RESTART:
                            # Playwright provavelmente zumbi — Railway reinicia o serviço.
                            self.stdout.write(self.style.ERROR(
                                f"[PAP_WORKER] {timeouts_seguidos} timeouts seguidos — "
                                "encerrando worker para limpar Playwright."
                            ))
                            raise SystemExit(1)
                        # Segue o loop: um MFA sem aprovação não pode esgotar ON_FAILURE.
                        time.sleep(max(2.0, intervalo))
                        continue

                    timeouts_seguidos = 0
                except SystemExit:
                    raise
                except Exception as exc:
                    # Conexão morta no claim/recuperação não deve derrubar o serviço.
                    if is_db_connection_lost(exc):
                        logger.exception(
                            "[PAP_WORKER] Conexão DB perdida no loop — reconectando e seguindo"
                        )
                        force_close_db_connections()
                        time.sleep(max(2.0, intervalo))
                        continue
                    logger.exception("[PAP_WORKER] Erro inesperado no loop")
                    force_close_db_connections()
                    time.sleep(max(2.0, intervalo))
        finally:
            # Shutdown seguro (tini SIGTERM/SIGINT): flush de storage_state e fechamento limpo.
            if warm_holder is not None:
                try:
                    warm_holder.encerrar()
                except Exception:
                    logger.exception("[PAP_WORKER] Falha ao encerrar holder quente no shutdown")
            ativar_holder_thread_atual(None)

        self.stdout.write(self.style.SUCCESS("[PAP_WORKER] Encerrado."))

    def _liberar_locks_timeout_job(self, job: PapJobFila) -> None:
        """Libera locks (legado + CredencialRoboPAP WHATSAPP_BOT) após encerrar o browser do job."""
        try:
            from crm_app.models import PapBoEmUso
            from crm_app.pool_bo_pap import limpar_sessoes_expiradas
            from usuarios.models import CredencialRoboPAP

            force_close_db_connections()
            telefone = str(
                (job.payload or {}).get("telefone") or job.telefone or ""
            ).strip()
            if telefone:
                deletados, _ = PapBoEmUso.objects.filter(
                    vendedor_telefone=telefone
                ).delete()
                if deletados:
                    logger.info(
                        "[PAP_WORKER] BO legado liberado após timeout do job %s telefone=%s",
                        job.id,
                        telefone,
                    )
            liberados_robo = CredencialRoboPAP.objects.filter(
                funcao="WHATSAPP_BOT",
                em_uso=True,
            ).update(em_uso=False)
            if liberados_robo:
                logger.info(
                    "[PAP_WORKER] CredencialRoboPAP (WHATSAPP_BOT) liberada após timeout do job %s (count=%s)",
                    job.id,
                    liberados_robo,
                )
            limpar_sessoes_expiradas()
        except Exception:
            logger.exception(
                "[PAP_WORKER] Falha ao liberar BO após timeout do job %s",
                job.id,
            )

    def _tratar_timeout_job(
        self,
        job: PapJobFila,
        timeout_seg: int,
        *,
        liberar_credencial: bool = True,
    ) -> None:
        """Marca job como erro, notifica o usuário e (se seguro) libera locks em CredencialRoboPAP."""
        try:
            def _marcar_timeout() -> None:
                force_close_db_connections()
                PapJobFila.objects.filter(
                    pk=job.id,
                    status=PapJobFila.STATUS_PROCESSANDO,
                ).update(
                    status=PapJobFila.STATUS_ERRO,
                    concluido_em=timezone.now(),
                    erro=(
                        f"{_PREFIXO_ERRO_TIMEOUT}{timeout_seg}s no worker PAP "
                        f"(tipo={job.tipo})."
                    )[:4000],
                )

            retry_on_db_connection_error(
                _marcar_timeout,
                label=f"pap_job_{job.id}_timeout",
            )
        except Exception:
            logger.exception("[PAP_WORKER] Falha ao marcar timeout do job %s", job.id)

        # Avisa o usuário imediatamente.
        try:
            _notificar_falha_definitiva(job)
        except Exception:
            logger.exception(
                "[PAP_WORKER] Falha ao notificar timeout do job %s",
                job.id,
            )

        if liberar_credencial:
            self._liberar_locks_timeout_job(job)

    def _processar_com_timeout(
        self,
        job: PapJobFila,
        timeout_seg: int,
        *,
        warm_holder: Optional[PapWarmSessionHolder] = None,
    ) -> bool:
        """
        Executa o job.
        - Com `warm_holder` ativo (PAP_WORKER_WARM_CONTEXT_ENABLED=True): executa na
          mesma OS thread do loop principal (afinidade Playwright Sync API) com
          watchdog `threading.Timer` que NÃO libera `CredencialRoboPAP.em_uso` enquanto
          o job/Chromium antigo ainda estiver vivo; a liberação só ocorre na main thread
          APÓS `warm_holder.reciclar(...)`, ou após hard-exit + restart limpo do container.
        - Sem `warm_holder` (cold-start): executa em thread dedicada com `join(timeout)`.
        Retorna True se o job estourou o timeout.
        """
        if warm_holder is not None and warm_context_enabled():
            estourou = threading.Event()
            main_concluiu = threading.Event()
            hard_exit_lock = threading.Lock()
            hard_exit_ref: list[Optional[threading.Timer]] = [None]
            grace_seg = float(
                getattr(settings, "PAP_WORKER_WATCHDOG_HARD_EXIT_SECONDS", 30.0)
            )
            min_timer = float(
                getattr(settings, "PAP_WORKER_MIN_WATCHDOG_SECONDS", 30.0)
            )

            def _executar_hard_exit() -> None:
                if main_concluiu.is_set():
                    return
                logger.critical(
                    "[PAP_WORKER] Main thread do job %s ainda bloqueada %.1fs após watchdog — "
                    "forçando saída do processo para encerrar Chromium zumbi.",
                    job.id,
                    grace_seg,
                )
                self._forcar_saida_zumbi(1)

            def _watchdog() -> None:
                if main_concluiu.is_set():
                    return
                estourou.set()
                logger.error(
                    "[PAP_WORKER] Watchdog disparado para job %s após %ss (modo warm) — "
                    "aguardando encerramento do Chromium antes de liberar credencial.",
                    job.id,
                    timeout_seg,
                )
                # NÃO libera CredencialRoboPAP.em_uso enquanto o Chromium antigo estiver vivo!
                self._tratar_timeout_job(job, timeout_seg, liberar_credencial=False)
                if grace_seg > 0 and not main_concluiu.is_set():
                    with hard_exit_lock:
                        if not main_concluiu.is_set():
                            t_exit = threading.Timer(grace_seg, _executar_hard_exit)
                            t_exit.daemon = True
                            hard_exit_ref[0] = t_exit
                            t_exit.start()

            timer = threading.Timer(max(min_timer, float(timeout_seg)), _watchdog)
            timer.daemon = True
            timer.start()
            try:
                processar_job(job)
            except Exception as exc:
                logger.exception("[PAP_WORKER] Exceção no job %s (modo warm): %s", job.id, exc)
            finally:
                main_concluiu.set()
                timer.cancel()
                with hard_exit_lock:
                    if hard_exit_ref[0] is not None:
                        hard_exit_ref[0].cancel()

            if estourou.is_set():
                # 1º fecha/recicla o Chromium na main thread; só depois libera em_uso=False.
                try:
                    warm_holder.reciclar(motivo="timeout_watchdog", salvar_antes=False)
                except Exception:
                    logger.exception("[PAP_WORKER] Falha ao reciclar holder após timeout do job %s", job.id)
                self._liberar_locks_timeout_job(job)
                return True
            return False

        # Fallback cold-start (PAP_WORKER_WARM_CONTEXT_ENABLED=False)
        resultado: dict = {"done": False, "exc": None}

        def _runner() -> None:
            try:
                processar_job(job)
            except Exception as exc:
                resultado["exc"] = exc
                logger.exception("[PAP_WORKER] Exceção no job %s: %s", job.id, exc)
            finally:
                resultado["done"] = True

        t = threading.Thread(target=_runner, name=f"pap-job-{job.id}", daemon=True)
        t.start()
        t.join(timeout=max(30, timeout_seg))

        if resultado["done"]:
            return False

        self._tratar_timeout_job(job, timeout_seg, liberar_credencial=True)
        return True
