"""Renovação preventiva de sessões PAP (robôs BO).

Em idle, o worker abre o PAP com o storage_state salvo. Se a Microsoft pedir
Authenticator, o fluxo já notifica CRM/WhatsApp e grava a sessão após aprovação.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

_RENEW_TELEFONE = "system-renew"
_CACHE_RENEWED_PREFIX = "pap_session_renewed_at:"
_DEFAULT_INTERVAL_MIN = 45


def renew_enabled() -> bool:
    return bool(getattr(settings, "PAP_SESSION_RENEW_ENABLED", True))


def renew_interval_seconds() -> float:
    try:
        minutos = float(
            getattr(settings, "PAP_SESSION_RENEW_INTERVAL_MINUTES", _DEFAULT_INTERVAL_MIN)
            or _DEFAULT_INTERVAL_MIN
        )
    except (TypeError, ValueError):
        minutos = float(_DEFAULT_INTERVAL_MIN)
    return max(60.0, minutos * 60.0)


def telefones_aviso_renew() -> List[str]:
    bruto = str(getattr(settings, "PAP_MFA_RENEW_WHATSAPP", "") or "").strip()
    if not bruto:
        return []
    saida: List[str] = []
    for parte in bruto.replace(";", ",").split(","):
        tel = "".join(ch for ch in parte.strip() if ch.isdigit())
        if tel and tel not in saida:
            saida.append(tel)
    return saida


def _chave_renewed(matricula: str) -> str:
    return f"{_CACHE_RENEWED_PREFIX}{(matricula or '').strip().upper()}"


def marcar_renovacao_ok(matricula: str) -> None:
    tt = (matricula or "").strip().upper()
    if not tt:
        return
    try:
        cache.set(_chave_renewed(tt), time.time(), timeout=int(renew_interval_seconds()) * 3)
    except Exception as exc:
        logger.warning(
            "[PAP RENEW] Não gravou marca de renovação de %s: %s",
            tt,
            type(exc).__name__,
        )


def renovacao_recente(matricula: str) -> bool:
    tt = (matricula or "").strip().upper()
    if not tt:
        return False
    try:
        marcado = cache.get(_chave_renewed(tt))
    except Exception:
        return False
    try:
        ts = float(marcado or 0)
    except (TypeError, ValueError):
        return False
    if ts <= 0:
        return False
    return (time.time() - ts) < renew_interval_seconds()


def listar_bos_candidatos() -> List[Any]:
    from usuarios.models import CredencialRoboPAP

    from crm_app.pool_bo_pap import _limpar_locks_expirados

    _limpar_locks_expirados()
    return list(
        CredencialRoboPAP.objects.filter(
            funcao="WHATSAPP_BOT",
            ativo=True,
            em_uso=False,
        )
        .exclude(matricula="")
        .exclude(senha="")
        .order_by("ultimo_uso", "id")
    )


def _alocar_bo(bo) -> bool:
    from usuarios.models import CredencialRoboPAP

    try:
        with transaction.atomic():
            robo = CredencialRoboPAP.objects.select_for_update().get(id=bo.id)
            if robo.em_uso:
                return False
            robo.em_uso = True
            robo.ultimo_uso = timezone.now()
            robo.save(update_fields=["em_uso", "ultimo_uso"])
        logger.info("[PAP RENEW] Robô %s alocado para renovação.", bo.matricula)
        return True
    except Exception as exc:
        logger.warning(
            "[PAP RENEW] Não alocou %s: %s",
            getattr(bo, "matricula", "?"),
            type(exc).__name__,
        )
        return False


def _liberar_bo(bo) -> None:
    from crm_app.pool_bo_pap import liberar_bo

    try:
        liberar_bo(bo.id, _RENEW_TELEFONE)
    except Exception:
        logger.exception(
            "[PAP RENEW] Falha ao liberar robô id=%s",
            getattr(bo, "id", "?"),
        )


def renovar_sessao_bo(
    bo,
    *,
    telefone_aviso: str = "",
    warm_holder: Optional[Any] = None,
) -> Tuple[bool, str]:
    """Abre o PAP com a sessão do BO e persiste se o login OK (com MFA se preciso).

    Quando `warm_holder` é informado (worker dedicado), reaproveita o mesmo
    BrowserContext quente na mesma OS thread sem abrir um 2º Chromium paralelo.
    """
    from crm_app.services_pap_nio import PAPNioAutomation

    matricula = (getattr(bo, "matricula", "") or "").strip()
    senha = (getattr(bo, "senha", "") or "").strip()
    if not matricula or not senha:
        return False, "credencial incompleta"

    telefones = telefones_aviso_renew()
    telefone = (telefone_aviso or "").strip() or (telefones[0] if telefones else "")
    telefone_destino = ",".join(telefones) if len(telefones) > 1 else telefone

    if warm_holder is not None:
        try:
            ok, msg = warm_holder.renovar_sessao(bo, telefone_aviso=telefone_destino)
            if ok:
                marcar_renovacao_ok(matricula)
                logger.info("[PAP RENEW] Renovação quente: sessão OK para %s (%s)", matricula, msg)
                return True, msg or "ok"
            logger.warning("[PAP RENEW] Renovação quente: falhou para %s — %s", matricula, msg)
            return False, msg or "falha"
        except Exception as exc:
            logger.exception("[PAP RENEW] Renovação quente: exceção para %s", matricula)
            return False, str(exc)

    # Vários números: o Playwright notifica o primeiro; os demais recebem cópia no aviso.
    pap = PAPNioAutomation(
        matricula_pap=matricula,
        senha_pap=senha,
        vendedor_nome=f"Renew-{matricula}",
        telefone_aviso_mfa=telefone,
    )
    # Se há mais de um destino, publica MFA para todos via helper do aviso.
    if len(telefones) > 1:
        pap.telefone_aviso_mfa = ",".join(telefones)

    try:
        ok, msg = pap.iniciar_sessao()
        if ok:
            marcar_renovacao_ok(matricula)
            logger.info("[PAP RENEW] Renovação: sessão OK para %s (%s)", matricula, msg)
            return True, msg or "ok"
        logger.warning("[PAP RENEW] Renovação: falhou para %s — %s", matricula, msg)
        return False, msg or "falha"
    except Exception as exc:
        logger.exception("[PAP RENEW] Renovação: exceção para %s", matricula)
        return False, str(exc)
    finally:
        try:
            pap._fechar_sessao()
        except Exception:
            pass


def escolher_proximo_bo_para_renovar(*, ignorar_recente: bool = False) -> Optional[Any]:
    for bo in listar_bos_candidatos():
        if not ignorar_recente and renovacao_recente(bo.matricula):
            continue
        return bo
    return None


def renovar_sessoes_pap_pendentes(
    *,
    max_bos: int = 1,
    force: bool = False,
    warm_holder: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Renova até `max_bos` robôs livres cuja última renovação passou do intervalo.
    Pensado para o idle do worker (um BO por passagem).
    `force=True` ignora PAP_SESSION_RENEW_ENABLED e a marca de renovação recente.
    """
    resumo: Dict[str, Any] = {
        "enabled": renew_enabled(),
        "tentados": 0,
        "ok": 0,
        "falha": 0,
        "pulados": 0,
        "detalhes": [],
    }
    if not renew_enabled() and not force:
        return resumo

    limite = max(1, int(max_bos or 1))
    vistos: set[int] = set()
    while resumo["tentados"] < limite:
        bo = escolher_proximo_bo_para_renovar(ignorar_recente=force)
        if not bo:
            break
        if bo.id in vistos:
            break
        vistos.add(bo.id)
        if not _alocar_bo(bo):
            resumo["pulados"] += 1
            continue
        resumo["tentados"] += 1
        try:
            if warm_holder is not None:
                ok, msg = renovar_sessao_bo(bo, warm_holder=warm_holder)
            else:
                ok, msg = renovar_sessao_bo(bo)
            resumo["detalhes"].append(
                {"matricula": bo.matricula, "ok": ok, "mensagem": (msg or "")[:300]}
            )
            if ok:
                resumo["ok"] += 1
            else:
                resumo["falha"] += 1
        finally:
            _liberar_bo(bo)
    return resumo


# Controle de ritmo no worker (processo).
_ultimo_ciclo_renew_monotonic: float = 0.0


def deve_tentar_renovacao_no_idle(agora: Optional[float] = None) -> bool:
    """True se já passou o intervalo desde o último ciclo de renovação neste processo."""
    global _ultimo_ciclo_renew_monotonic
    if not renew_enabled():
        return False
    agora = time.monotonic() if agora is None else agora
    if _ultimo_ciclo_renew_monotonic <= 0:
        return True
    return (agora - _ultimo_ciclo_renew_monotonic) >= renew_interval_seconds()


def marcar_ciclo_renew_executado(agora: Optional[float] = None) -> None:
    global _ultimo_ciclo_renew_monotonic
    _ultimo_ciclo_renew_monotonic = time.monotonic() if agora is None else agora


def tentar_renovacao_no_idle_worker(*, warm_holder: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """Hook do run_pap_worker: no máximo um BO por ciclo de intervalo."""
    if not deve_tentar_renovacao_no_idle():
        return None
    marcar_ciclo_renew_executado()
    resumo = renovar_sessoes_pap_pendentes(max_bos=1, warm_holder=warm_holder)
    if resumo.get("tentados"):
        logger.info(
            "[PAP RENEW] Ciclo idle: tentados=%s ok=%s falha=%s",
            resumo["tentados"],
            resumo["ok"],
            resumo["falha"],
        )
    return resumo
