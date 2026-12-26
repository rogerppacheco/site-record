import logging
from celery import shared_task
from crm_app.pap_job_fila import PapJobFila
from crm_app.services.pap_job_processor import processar_job

logger = logging.getLogger(__name__)

@shared_task(bind=True, max_retries=3)
def processar_job_pap_celery(self, job_id):
    """
    Worker Celery para processar filas do PAP.
    Substitui o loop while True do run_pap_worker.py.
    """
    try:
        job = PapJobFila.objects.get(pk=job_id)
        if job.status != PapJobFila.STATUS_PENDENTE:
            logger.warning(f"Job {job_id} já está em status {job.status}. Ignorando.")
            return

        # Marca como processando e executa
        job.status = PapJobFila.STATUS_PROCESSANDO
        job.save(update_fields=['status'])
        
        logger.info(f"[CELERY] Processando Job PAP {job_id} - Tipo: {job.tipo}")
        processar_job(job)
        
    except PapJobFila.DoesNotExist:
        logger.error(f"Job PAP {job_id} não encontrado no banco.")
    except Exception as exc:
        logger.exception(f"Erro ao processar Job PAP {job_id}")
        self.retry(exc=exc, countdown=60)  # Tenta novamente em 60s

@shared_task(bind=True, max_retries=0)
def enviar_atrasados_qualidade_task(self, lente, mes, user_id, fila, forcar=False):
    """Lote idempotente de cobrança de atrasados. Um lock impede dois lotes iguais."""
    from django.core.cache import cache
    from django.contrib.auth import get_user_model
    from crm_app.services.qualidade_service import enviar_cobranca_atrasados_lote

    chave = f"qualidade-atrasados:{mes}:{fila}:{lente}"
    if not cache.add(chave, "1", timeout=60 * 30):
        logger.warning("[Qualidade] Lote já em execução mes=%s fila=%s", mes, fila)
        return {"ok": True, "iniciado": False, "motivo": "lote_em_execucao"}
    try:
        usuario = None
        if user_id:
            usuario = get_user_model().objects.filter(pk=user_id).first()
        return enviar_cobranca_atrasados_lote(
            lente=lente,
            mes=mes,
            user=usuario,
            fila=fila,
            forcar=bool(forcar),
        )
    finally:
        cache.delete(chave)


@shared_task(bind=True, max_retries=1)
def run_legacy_scheduler_job(self, job_func_name):
    from crm_app import scheduler
    func = getattr(scheduler, job_func_name, None)
    if func:
        func()
    else:
        logger.error(f'Funcao {job_func_name} nao encontrada no scheduler.py')


@shared_task(bind=True, max_retries=0)
def varrer_jobs_pendentes_pap(self):
    """
    Varredura periódica da tabela PapJobFila no PostgreSQL.
    Captura jobs que ficaram 'pendente' porque o .delay() do webhook
    falhou (ex: Redis Connection refused no container do webhook).
    Re-despacha cada um diretamente via processar_job_pap_celery.delay().
    """
    from django.utils import timezone
    from datetime import timedelta

    # Busca jobs pendentes criados há mais de 10 segundos (evita conflito com dispatch normal)
    limite = timezone.now() - timedelta(seconds=10)
    jobs_pendentes = (
        PapJobFila.objects
        .filter(status=PapJobFila.STATUS_PENDENTE, criado_em__lte=limite)
        .order_by('prioridade', 'criado_em')[:10]
    )
    
    count = 0
    for job in jobs_pendentes:
        try:
            processar_job_pap_celery.delay(job.id)
            count += 1
            logger.info(f"[VARREDURA] Re-despachado job {job.id} tipo={job.tipo}")
        except Exception as e:
            logger.error(f"[VARREDURA] Falha ao re-despachar job {job.id}: {e}")
    
    if count:
        logger.info(f"[VARREDURA] {count} job(s) pendente(s) re-despachado(s).")


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def processar_lote_funil_whatsapp(self, lote_id: int, limite: int = 40):
    """Processa um FunilDisparoLote em background (templates WhatsAtende Funil)."""
    from crm_app.models import FunilDisparoLote
    from crm_app.services import funil_dispatch_service as disp

    try:
        lote = FunilDisparoLote.objects.get(pk=lote_id)
    except FunilDisparoLote.DoesNotExist:
        logger.error("[FunilCelery] Lote %s não encontrado", lote_id)
        return {"ok": False, "detail": "lote_nao_encontrado"}

    if lote.status != FunilDisparoLote.STATUS_DISPARANDO:
        logger.info(
            "[FunilCelery] Lote %s status=%s — ignorando", lote_id, lote.status
        )
        return {"ok": True, "status": lote.status}

    try:
        lote = disp.processar_lote(lote, limite=limite)
        # Continua até concluir (chunks com rate limit interno).
        if lote.status == FunilDisparoLote.STATUS_DISPARANDO:
            processar_lote_funil_whatsapp.apply_async(
                args=[lote_id],
                kwargs={"limite": limite},
                countdown=3,
            )
        return {
            "ok": True,
            "status": lote.status,
            "cursor": lote.cursor,
            "enviados": lote.enviados,
        }
    except Exception as exc:
        logger.exception("[FunilCelery] Falha no lote %s", lote_id)
        raise self.retry(exc=exc)
