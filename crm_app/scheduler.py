# crm_app/scheduler.py
"""
Agendador de tarefas automáticas (faturas Nio, performance, boas-vindas, Sonax).

Produção: processo dedicado — python manage.py run_scheduler
Não iniciar junto com Gunicorn (evita competir com HTTP/webhooks).
"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from django.conf import settings
from django.core.management import call_command
import logging
import os
import signal
import time
from collections.abc import Callable
from contextlib import contextmanager
from functools import wraps
from typing import TypeVar

logger = logging.getLogger(__name__)

_scheduler_instance = None
_scheduler_lock_conn = None
SCHEDULER_ADVISORY_LOCK_ID = 73910422  # Lock exclusivo de sessão Postgres (distinto de migrations 73910421)
SCHEDULER_LOCK_TIMEOUT_SECONDS = 90
SCHEDULER_LOCK_RETRY_INTERVAL_SECONDS = 5


_F = TypeVar("_F", bound=Callable[..., None])


def _wrap_scheduler_job(func: _F) -> _F:
    """
    Garante conexão PostgreSQL válida antes/depois de cada job.

    Processos longos (APScheduler) reutilizam conexões stale após timeout do proxy.
    Também aborta a execução se a conexão dedicada do pg_advisory_lock cair.
    """
    @wraps(func)
    def wrapper(*args, **kwargs) -> None:
        import django.db

        if _scheduler_lock_conn is not None and getattr(_scheduler_lock_conn, "closed", 0) != 0:
            logger.error(
                "[SCHEDULER] Conexão dedicada do pg_advisory_lock(%s) foi fechada — "
                "abortando job %s e solicitando restart limpo.",
                SCHEDULER_ADVISORY_LOCK_ID,
                getattr(func, "__name__", str(func)),
            )
            os.kill(os.getpid(), signal.SIGTERM)
            return

        django.db.close_old_connections()
        try:
            func(*args, **kwargs)
        finally:
            django.db.close_old_connections()

    return wrapper  # type: ignore[return-value]


def buscar_repescagem_bio_ged_automatico():
    """Todo dia às 07:00: baixa ~6 meses de biometrias do GED360 (Br Pronto)."""
    try:
        logger.info("Iniciando busca automática Repescagem Bio (GED360)…")
        call_command('buscar_repescagem_bio_ged')
        logger.info("Busca automática Repescagem Bio enfileirada.")
    except Exception as e:
        logger.error("Erro na busca automática Repescagem Bio: %s", e)


def buscar_historico_pap_funil_automatico():
    """Todo dia às 06:00: busca Histórico PAP (Interesse + Venda) na janela máxima.

    O PAP Nio permite (fim-início).days <= 15 → 16 dias inclusivos
    (ex.: 11/11→26/11). Sobreposição diária evita buraco se um ciclo falhar.
    """
    try:
        logger.info("Iniciando busca automática Histórico PAP (Funil: Interesse/Venda, 16 dias)…")
        call_command('buscar_historico_pap_funil', dias=16)
        logger.info("Busca automática Histórico PAP enfileirada.")
    except Exception as e:
        logger.error("Erro na busca automática Histórico PAP: %s", e)


def enviar_relatorio_historico_pap_automatico():
    """Todo dia às 07:15: e-mail Diretoria/Admin com resultado das buscas PAP do dia."""
    try:
        logger.info("Enviando relatório matinal Histórico PAP…")
        from crm_app.services.relatorio_historico_pap_service import (
            processar_envio_relatorio_historico_pap,
        )

        result = processar_envio_relatorio_historico_pap()
        logger.info("Relatório Histórico PAP: %s", result)
    except Exception as e:
        logger.error("Erro no relatório Histórico PAP: %s", e)


def enviar_relatorio_envios_whatsapp_automatico():
    """Todo dia às 07:20: e-mail Diretoria/Admin com envios #194/#247 do dia anterior."""
    try:
        logger.info("Enviando relatório matinal envios WhatsApp #194/#247…")
        from crm_app.services.relatorio_envios_whatsapp_service import (
            processar_envio_relatorio_envios_whatsapp,
        )

        result = processar_envio_relatorio_envios_whatsapp()
        logger.info("Relatório envios WA: %s", result)
    except Exception as e:
        logger.error("Erro no relatório envios WhatsApp: %s", e)


def importar_osab_bi_pap_automatico():
    """
    07:30 / 13:00 / 19:00: exporta OSAB do BI (PAP Dinâmica) e importa no CRM.
    Conta: Contas de Serviço PAP → função Importação OSAB (BI Dinâmica).
    """
    try:
        logger.info("Iniciando importação automática OSAB via BI PAP…")
        call_command("importar_osab_bi_pap")
        logger.info("Importação automática OSAB via BI PAP concluída.")
    except Exception as e:
        logger.error("Erro na importação automática OSAB via BI PAP: %s", e)


def processar_disparo_mailing():
    """Continua o envio de lotes de mailing em DISPARANDO (~25/min por ciclo)."""
    try:
        from crm_app.services.mailing_dispatch_service import processar_lotes_em_disparo
        n = processar_lotes_em_disparo()
        if n:
            logger.info("Mailing: %s lote(s) processado(s) neste ciclo.", n)
    except Exception as e:
        logger.error("Erro no disparo de mailing: %s", e)


def processar_disparo_funil():
    """Continua lotes de template do Funil e autoenvio por janela/cota."""
    try:
        from crm_app.services.funil_dispatch_service import processar_lotes_em_disparo
        n = processar_lotes_em_disparo()
        if n:
            logger.info("Funil disparo: %s lote(s) processado(s) neste ciclo.", n)
    except Exception as e:
        logger.error("Erro no disparo do Funil: %s", e)


def buscar_faturas_automatico():
    try:
        logger.info("🤖 Iniciando busca automática de faturas no Nio...")
        call_command('buscar_faturas_nio_automatico')
        logger.info("✅ Busca automática concluída com sucesso!")
    except Exception as e:
        logger.error(f"❌ Erro na busca automática: {str(e)}")


def finalizar_match_nio_noturno():
    try:
        from crm_app.services.nio_match_service import finalizar_janela_noturna

        logger.info("🌅 Encerrando janela de match Nio noturno")
        finalizar_janela_noturna()
    except Exception as e:
        logger.error("❌ Erro ao finalizar match Nio noturno: %s", e)


def processar_envio_performance_agendado():
    try:
        logger.info("📊 Verificando envios programados de Performance...")
        from crm_app.tasks import processar_envio_performance
        processar_envio_performance()
        logger.info("✅ Verificação de envios de Performance concluída!")
    except Exception as e:
        logger.error(f"❌ Erro ao processar envios de Performance: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")


def processar_fila_boas_vindas():
    try:
        call_command('processar_fila_boas_vindas', '--limite', '5')
    except Exception as e:
        logger.error(f"❌ Erro ao processar fila boas-vindas: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")


def enviar_templates_cobranca_nio():
    """Templates Meta cobrança: D−5, D+5 e recorrente (Número B)."""
    try:
        if not getattr(settings, "WHATSAPP_USE_NIO_TEMPLATES", False):
            logger.info("[SCHEDULER] Templates Nio desabilitados — pulando cobrança")
            return
        logger.info("📬 Enviando templates Meta de cobrança Nio...")
        limite = int(getattr(settings, "COBRANCA_NIO_LIMITE_JOB", 0) or 0)
        if limite > 0:
            call_command("enviar_templates_cobranca_nio", "--limite", str(limite))
        else:
            call_command("enviar_templates_cobranca_nio")
    except Exception as e:
        logger.error("❌ Erro templates cobrança Nio: %s", e)
        import traceback
        logger.error(traceback.format_exc())


def _processar_fallback_sonax_auditoria():
    try:
        from crm_app.tasks import processar_fallback_auditoria_ligacoes_sonax
        processar_fallback_auditoria_ligacoes_sonax(
            limite=int(getattr(settings, "SONAX_AUDITORIA_FALLBACK_LIMIT", 15)),
            grace_seconds=int(getattr(settings, "SONAX_AUDITORIA_FALLBACK_GRACE_SECONDS", 90)),
        )
    except Exception as e:
        logger.error(f"❌ Erro no fallback Sonax auditoria: {str(e)}")


def sync_status_esteira_pap_automatico():
    try:
        logger.info("🌙 Verificando sync automático da esteira (PAP)...")
        call_command('sync_status_esteira_pap', '--modo', 'automatico')
    except Exception as e:
        logger.error(f"❌ Erro no sync automático da esteira: {str(e)}")


def preaquecer_cache_folha_comissionamento():
    """Pré-calcula folha do mês corrente para popular cache antes do horário comercial."""
    try:
        from django.utils import timezone
        from crm_app.services.folha_comissionamento_cache import calcular_folha_mes_com_cache

        hoje = timezone.now()
        logger.info("📋 Pré-aquecendo cache da folha %02d/%d...", hoje.month, hoje.year)
        calcular_folha_mes_com_cache(hoje.year, hoje.month)
        logger.info("✅ Cache da folha pré-aquecido.")
    except Exception as e:
        logger.error(f"❌ Erro ao pré-aquecer cache da folha: {e}")


def lembrete_presenca_supervisor_10h():
    try:
        from presenca.services.lembrete_presenca_service import enviar_lembrete_supervisores, SLOT_10H
        enviar_lembrete_supervisores(SLOT_10H)
    except Exception as e:
        logger.error("❌ Erro no lembrete presença 10h: %s", e)


def lembrete_presenca_supervisor_11h():
    try:
        from presenca.services.lembrete_presenca_service import enviar_lembrete_supervisores, SLOT_11H
        enviar_lembrete_supervisores(SLOT_11H)
    except Exception as e:
        logger.error("❌ Erro no lembrete presença 11h: %s", e)


def aplicar_faltas_presenca_12h():
    try:
        from presenca.services.lembrete_presenca_service import aplicar_faltas_automaticas_12h
        aplicar_faltas_automaticas_12h()
    except Exception as e:
        logger.error("❌ Erro na falta automática presença 12h: %s", e)


def lista_agendamento_vendedor_diario():
    try:
        from crm_app.esteira_lista_agendamento_vendedor_service import (
            processar_disparo_lista_agendamento,
        )
        resultado = processar_disparo_lista_agendamento('DIARIO')
        logger.info("[ListaAgendamento] Manhã: %s", resultado)
    except Exception as e:
        logger.error("❌ Erro lista agendamento vendedor (manhã): %s", e)
        import traceback
        logger.error(traceback.format_exc())




def processar_relatorio_esteira_gc_agendado():
    try:
        from crm_app.services.relatorio_esteira_gc_service import processar_envio_relatorio_esteira_gc
        processar_envio_relatorio_esteira_gc()
    except Exception as e:
        logger.error("❌ Erro no relatório esteira GC: %s", e)
        import traceback
        logger.error("Traceback: %s", traceback.format_exc())


def processar_relatorio_pendencia_cliente_agendado():
    try:
        from crm_app.services.relatorio_pendencia_cliente_service import (
            processar_envio_relatorio_pendencia_cliente,
        )
        processar_envio_relatorio_pendencia_cliente()
    except Exception as e:
        logger.error("❌ Erro no relatório pendência CLIENTE: %s", e)
        import traceback
        logger.error("Traceback: %s", traceback.format_exc())


def processar_relatorio_tratamento_agendado():
    try:
        from crm_app.services.relatorio_tratamento_service import processar_envio_relatorio
        processar_envio_relatorio()
    except Exception as e:
        logger.error("❌ Erro no relatório de tempo de tratamento: %s", e)
        import traceback
        logger.error("Traceback: %s", traceback.format_exc())


def encerrar_sessoes_tratamento_ociosas():
    """Fecha sessões de tratamento sem heartbeat (abandono/queda de conexão)."""
    try:
        from crm_app.services.relatorio_tratamento_service import get_config
        from crm_app.services.tempo_tratamento_service import encerrar_sessoes_ociosas
        timeout = int(getattr(get_config(), 'timeout_ociosidade_minutos', 10) or 10)
        encerrar_sessoes_ociosas(timeout)
    except Exception as e:
        logger.error("❌ Erro ao encerrar sessões de tratamento ociosas: %s", e)


def _registrar_jobs(scheduler):
    tz_match = getattr(settings, "TIME_ZONE", None) or "America/Sao_Paulo"
    scheduler.add_job(
        _wrap_scheduler_job(buscar_faturas_automatico),
        trigger=CronTrigger.from_crontab('*/20 22-23,0-6 * * *', timezone=tz_match),
        id='buscar_faturas_diario',
        name='Match Nio noturno (22h–7h a cada 20 min)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(finalizar_match_nio_noturno),
        trigger=CronTrigger.from_crontab('0 7 * * *', timezone=tz_match),
        id='finalizar_match_nio_noturno',
        name='Encerra relatório do match Nio (07:00)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(buscar_repescagem_bio_ged_automatico),
        trigger=CronTrigger.from_crontab('0 7 * * *', timezone=tz_match),
        id='buscar_repescagem_bio_ged',
        name='Repescagem Bio — busca GED360 6 meses (07:00)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(buscar_historico_pap_funil_automatico),
        trigger=CronTrigger.from_crontab('0 6 * * *', timezone=tz_match),
        id='buscar_historico_pap_funil',
        name='Histórico PAP Funil — Interesse/Venda 16 dias (06:00)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(enviar_relatorio_historico_pap_automatico),
        trigger=CronTrigger.from_crontab('15 7 * * *', timezone=tz_match),
        id='enviar_relatorio_historico_pap',
        name='Relatório Histórico PAP → Diretoria/Admin (07:15)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(enviar_relatorio_envios_whatsapp_automatico),
        trigger=CronTrigger.from_crontab('20 7 * * *', timezone=tz_match),
        id='enviar_relatorio_envios_whatsapp',
        name='Relatório envios WA #194/#247 → Diretoria/Admin (07:20)',
        replace_existing=True,
        max_instances=1,
    )
    for cron_expr, label in (
        ("30 7 * * *", "07:30"),
        ("0 13 * * *", "13:00"),
        ("0 19 * * *", "19:00"),
    ):
        scheduler.add_job(
            _wrap_scheduler_job(importar_osab_bi_pap_automatico),
            trigger=CronTrigger.from_crontab(cron_expr, timezone=tz_match),
            id=f"importar_osab_bi_pap_{label.replace(':', '')}",
            name=f"OSAB BI PAP → Central Importações ({label})",
            replace_existing=True,
            max_instances=1,
        )
    scheduler.add_job(
        _wrap_scheduler_job(processar_envio_performance_agendado),
        trigger=IntervalTrigger(minutes=1),
        id='processar_envio_performance',
        name='Processar envios programados de Performance (a cada minuto)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_relatorio_esteira_gc_agendado),
        trigger=IntervalTrigger(minutes=1),
        id='processar_relatorio_esteira_gc',
        name='Relatório esteira GC ao WhatsApp (a cada minuto)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_relatorio_pendencia_cliente_agendado),
        trigger=IntervalTrigger(minutes=1),
        id='processar_relatorio_pendencia_cliente',
        name='Relatório pendências CLIENTE por vendedor (a cada minuto)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_fila_boas_vindas),
        trigger=IntervalTrigger(minutes=5),
        id='processar_fila_boas_vindas',
        name='Processar fila de boas-vindas (a cada 5 min)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_disparo_mailing),
        trigger=IntervalTrigger(minutes=2),
        id='processar_disparo_mailing',
        name='Disparo mailings de mercado (a cada 2 min)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_disparo_funil),
        trigger=IntervalTrigger(minutes=2),
        id='processar_disparo_funil',
        name='Disparo templates Funil (a cada 2 min)',
        replace_existing=True,
        max_instances=1,
    )
    tz_cob = getattr(settings, "TIME_ZONE", None) or "America/Sao_Paulo"
    scheduler.add_job(
        _wrap_scheduler_job(enviar_templates_cobranca_nio),
        trigger=CronTrigger.from_crontab("0 9 * * *", timezone=tz_cob),
        id="enviar_templates_cobranca_nio",
        name="Templates Meta cobrança Nio (09:00)",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(processar_relatorio_tratamento_agendado),
        trigger=IntervalTrigger(minutes=1),
        id='processar_relatorio_tratamento',
        name='Relatório tempo de tratamento ao WhatsApp (a cada minuto)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(encerrar_sessoes_tratamento_ociosas),
        trigger=IntervalTrigger(minutes=3),
        id='encerrar_sessoes_tratamento_ociosas',
        name='Encerrar sessões de tratamento ociosas (a cada 3 min)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(_processar_fallback_sonax_auditoria),
        trigger=IntervalTrigger(
            minutes=int(getattr(settings, "SONAX_AUDITORIA_FALLBACK_INTERVAL_MINUTES", 2))
        ),
        id="processar_fallback_sonax_auditoria",
        name="Fallback Sonax auditoria (status + gravação)",
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(sync_status_esteira_pap_automatico),
        trigger=CronTrigger.from_crontab('0 22 * * *', timezone=tz_match),
        id='sync_status_esteira_pap_noturno',
        name='Sync esteira PAP — início 22:00 (America/Sao_Paulo)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(preaquecer_cache_folha_comissionamento),
        trigger=CronTrigger.from_crontab('0 6 * * *', timezone=tz_match),
        id='preaquecer_cache_folha',
        name='Pré-aquecer cache folha comissionamento (06:00)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(preaquecer_cache_folha_comissionamento),
        trigger=CronTrigger.from_crontab('0 12 * * *', timezone=tz_match),
        id='preaquecer_cache_folha_meiodia',
        name='Pré-aquecer cache folha comissionamento (12:00)',
        replace_existing=True,
        max_instances=1,
    )
    tz_sp = getattr(settings, "TIME_ZONE", "America/Sao_Paulo")
    scheduler.add_job(
        _wrap_scheduler_job(lembrete_presenca_supervisor_10h),
        trigger=CronTrigger.from_crontab('0 10 * * 1-5', timezone=tz_sp),
        id='lembrete_presenca_supervisor_10h',
        name='Lembrete presença supervisor (10:00 seg-sex)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(lembrete_presenca_supervisor_11h),
        trigger=CronTrigger.from_crontab('0 11 * * 1-5', timezone=tz_sp),
        id='lembrete_presenca_supervisor_11h',
        name='Lembrete presença supervisor (11:00 seg-sex)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(aplicar_faltas_presenca_12h),
        trigger=CronTrigger.from_crontab('0 12 * * 1-5', timezone=tz_sp),
        id='aplicar_faltas_presenca_12h',
        name='Falta automática presença (12:00 seg-sex)',
        replace_existing=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap_scheduler_job(lista_agendamento_vendedor_diario),
        trigger=CronTrigger.from_crontab('0 8 * * *', timezone=tz_sp),
        id='lista_agendamento_vendedor_diario',
        name='Lista agendamentos vendedor — diário (08:00)',
        replace_existing=True,
        max_instances=1,
    )


def _log_jobs(scheduler):
    jobs = scheduler.get_jobs()
    logger.info("[OK] %s tarefa(s) agendada(s):", len(jobs))
    for job in jobs:
        logger.info("  - %s: %s", job.name, job.trigger)


def create_scheduler(*, blocking=False):
    """Cria scheduler com jobs registrados (não inicia)."""
    cls = BlockingScheduler if blocking else BackgroundScheduler
    scheduler = cls()
    _registrar_jobs(scheduler)
    return scheduler


def start_scheduler(blocking=False):
    """Inicia o agendador. Com blocking=True, bloqueia até encerrar o processo."""
    global _scheduler_instance
    scheduler = create_scheduler(blocking=blocking)
    scheduler.start()
    _scheduler_instance = scheduler
    logger.info("[OK] Agendador iniciado (blocking=%s)", blocking)
    _log_jobs(scheduler)
    return scheduler


def _resolver_url_lock_scheduler() -> str:
    """Retorna URL Postgres direta (unpooled) para pg_try_advisory_lock ou '' se indisponível.

    Nunca retorna URL de PgBouncer em transaction pooling, pois advisory locks de sessão
    não sobrevivem ao multiplex de transações.
    """
    unpooled = (os.environ.get("DATABASE_UNPOOLED_URL") or "").strip()
    if unpooled.startswith(("postgres://", "postgresql://")):
        return unpooled

    from django.db import connection

    if connection.vendor != "postgresql":
        return ""

    db_url = (os.environ.get("DATABASE_URL") or "").strip()
    if not db_url.startswith(("postgres://", "postgresql://")):
        return ""

    use_pgbouncer = (os.environ.get("USE_PGBOUNCER") or "").strip().lower() in ("1", "true", "yes")
    if use_pgbouncer or "pgbouncer" in db_url.lower():
        logger.warning(
            "[SCHEDULER] DATABASE_UNPOOLED_URL ausente e DATABASE_URL usa PgBouncer; "
            "pulando pg_try_advisory_lock para evitar lock de sessão em transaction pooling."
        )
        return ""

    return db_url


@contextmanager
def scheduler_singleton_lock(
    lock_id: int = SCHEDULER_ADVISORY_LOCK_ID,
    *,
    timeout_seconds: float = SCHEDULER_LOCK_TIMEOUT_SECONDS,
    retry_interval: float = SCHEDULER_LOCK_RETRY_INTERVAL_SECONDS,
):
    """Mantém pg_try_advisory_lock aberto numa conexão Postgres dedicada durante o scheduler.

    Em rolling deploys, tenta adquirir o lock repetidamente até `timeout_seconds` para
    dar tempo ao container antigo encerrar no SIGTERM e liberar a trava.

    Yields:
        bool: True se este processo detém o lock (ou se o ambiente não usa Postgres unpooled,
              como SQLite em testes); False se outra instância mantiver o lock após o timeout.
    """
    global _scheduler_lock_conn

    url = _resolver_url_lock_scheduler()
    if not url:
        yield True
        return

    import psycopg2

    conn = psycopg2.connect(
        url,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )
    conn.autocommit = True
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    attempt = 0
    try:
        while True:
            attempt += 1
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_id,))
                row = cur.fetchone()
                acquired = bool(row and row[0])
            if acquired:
                break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "[SCHEDULER] Timeout (%.0fs, %d tentativa(s)): outro processo ainda detém "
                    "pg_advisory_lock(%s) — encerrando com erro para retry controlado.",
                    timeout_seconds,
                    attempt,
                    lock_id,
                )
                yield False
                return

            wait_s = min(max(0.1, float(retry_interval)), remaining)
            logger.info(
                "[SCHEDULER] pg_advisory_lock(%s) ocupado (tentativa %d); "
                "aguardando %.1fs (restam %.0fs) para rolling deploy liberar...",
                lock_id,
                attempt,
                wait_s,
                remaining,
            )
            time.sleep(wait_s)

        _scheduler_lock_conn = conn
        logger.info(
            "[SCHEDULER] pg_advisory_lock(%s) adquirido em conexão dedicada (tentativa %d).",
            lock_id,
            attempt,
        )
        yield True
    finally:
        if _scheduler_lock_conn is conn:
            _scheduler_lock_conn = None
        if acquired:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
                logger.info("[SCHEDULER] pg_advisory_lock(%s) liberado.", lock_id)
            except Exception:
                logger.warning(
                    "[SCHEDULER] Falha ao liberar pg_advisory_lock(%s) (será liberado ao fechar conexão).",
                    lock_id,
                )
        try:
            conn.close()
        except Exception:
            pass


def run_blocking_scheduler(
    *,
    lock_timeout_seconds: float = SCHEDULER_LOCK_TIMEOUT_SECONDS,
    lock_retry_interval: float = SCHEDULER_LOCK_RETRY_INTERVAL_SECONDS,
):
    """Processo dedicado (manage.py run_scheduler / serviço Railway scheduler)."""
    with scheduler_singleton_lock(
        timeout_seconds=lock_timeout_seconds,
        retry_interval=lock_retry_interval,
    ) as acquired:
        if not acquired:
            return False

        scheduler = create_scheduler(blocking=True)

        def _shutdown(signum=None, frame=None):
            logger.info("[SCHEDULER] Sinal %s — encerrando...", signum)
            if scheduler.running:
                scheduler.shutdown(wait=False)

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        logger.info("[SCHEDULER] Processo dedicado iniciado. Ctrl+C ou SIGTERM para parar.")
        _log_jobs(scheduler)
        scheduler.start()
        return True


# Compatibilidade com código legado que importava init_scheduler / scheduler global
scheduler = None


def init_scheduler():
    """Deprecated: use run_blocking_scheduler / manage.py run_scheduler."""
    global scheduler
    logger.warning(
        "[SCHEDULER] init_scheduler() está obsoleto; use: python manage.py run_scheduler"
    )
    scheduler = start_scheduler(blocking=False)
    return scheduler
