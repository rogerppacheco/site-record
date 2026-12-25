"""Aviso no CRM quando o PAP espera aprovação no Microsoft Authenticator."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import threading
import time

logger = logging.getLogger(__name__)

_TTL_SEGUNDOS = 300
_AVISOS_LOCK = threading.Lock()


def mensagem_aviso_mfa(matricula: str, numero: str = "") -> str:
    tt = (matricula or "").strip() or "PAP"
    texto = (
        f"O PAP pediu aprovação no Microsoft Authenticator para {tt}. "
        "Abra o celular e aprove a entrada. O sistema segue sozinho quando a aprovação entrar."
    )
    numero_limpo = (numero or "").strip()
    if numero_limpo:
        texto += f" Número para digitar no aplicativo: {numero_limpo}."
    return texto


def mensagem_aviso_mfa_whatsapp(matricula: str, numero: str = "") -> str:
    """Texto curto para o operador no WhatsApp (bot sem banner do CRM)."""
    tt = (matricula or "").strip() or "PAP"
    numero_limpo = (numero or "").strip()
    if numero_limpo:
        return (
            f"🔐 *PAP pediu Authenticator*\n"
            f"Matrícula: *{tt}*\n"
            f"Número: *{numero_limpo}*\n\n"
            "Abra o Microsoft Authenticator no celular, digite esse número e aprove. "
            "O bot segue sozinho quando a aprovação entrar (válido por poucos minutos)."
        )
    return (
        f"🔐 *PAP pediu Authenticator*\n"
        f"Matrícula: *{tt}*\n\n"
        "Abra o Microsoft Authenticator no celular e aprove a entrada. "
        "O bot segue sozinho quando a aprovação entrar."
    )


def _destinos_whatsapp_mfa(telefone: str) -> list[str]:
    """Aceita um telefone ou vários separados por vírgula/;."""
    saida: list[str] = []
    for parte in (telefone or "").replace(";", ",").split(","):
        digitos = "".join(ch for ch in parte.strip() if ch.isdigit())
        if digitos and digitos not in saida:
            saida.append(digitos)
    return saida


def enviar_aviso_mfa_whatsapp(telefone: str, matricula: str, numero: str = "") -> bool:
    """Envia o número MFA ao operador no WhatsApp. Retorna True se disparou."""
    destinos = _destinos_whatsapp_mfa(telefone)
    if not destinos:
        return False

    def _enviar() -> bool:
        from crm_app.whatsapp_service import WhatsAppService

        servico = WhatsAppService()
        texto = mensagem_aviso_mfa_whatsapp(matricula, numero)
        algum_ok = False
        for destino in destinos:
            ok, _ = servico.enviar_mensagem_texto(
                destino,
                texto,
                variar=False,
            )
            if ok:
                algum_ok = True
                logger.info(
                    "[PAP] Aviso MFA enviado no WhatsApp para %s (matrícula=%s, número=%s).",
                    destino,
                    (matricula or "").strip(),
                    (numero or "").strip() or "-",
                )
            else:
                logger.warning(
                    "[PAP] WhatsApp não confirmou o aviso MFA de %s para %s.",
                    (matricula or "").strip(),
                    destino,
                )
        return algum_ok

    try:
        from crm_app.pap_worker_warm_session import executar_orm_em_thread_limpa

        return executar_orm_em_thread_limpa(_enviar)
    except Exception:
        logger.warning(
            "[PAP] Não foi possível enviar o aviso de MFA no WhatsApp.",
            exc_info=True,
        )
        return False


def publicar_e_notificar_mfa(
    matricula: str,
    numero: str = "",
    *,
    telefone_whatsapp: str = "",
) -> None:
    """Grava o aviso do CRM e, se houver telefone(s), avisa no WhatsApp."""
    publicar_aviso_mfa(matricula, numero)
    if (telefone_whatsapp or "").strip():
        enviar_aviso_mfa_whatsapp(telefone_whatsapp, matricula, numero)


def usuario_ve_aviso_mfa(user) -> bool:
    """BO com senha do PAP, ou equipe interna, já logado no CRM."""
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return True
    return bool(str(getattr(user, "senha_pap", "") or "").strip())


def _caminho_avisos() -> str:
    pasta = os.path.join(tempfile.gettempdir(), "pap_mfa")
    os.makedirs(pasta, exist_ok=True)
    return os.path.join(pasta, "avisos.json")


def _ler_avisos() -> dict:
    caminho = _caminho_avisos()
    try:
        if not os.path.isfile(caminho):
            return {}
        with open(caminho, encoding="utf-8") as arquivo:
            dados = json.load(arquivo)
        return dados if isinstance(dados, dict) else {}
    except Exception:
        return {}


def _gravar_avisos(dados: dict) -> None:
    caminho = _caminho_avisos()
    temporario = caminho + ".tmp"
    with open(temporario, "w", encoding="utf-8") as arquivo:
        json.dump(dados, arquivo)
    os.replace(temporario, caminho)


def _avisos_vivos(dados: dict) -> dict:
    agora = time.time()
    vivos = {}
    for chave, item in (dados or {}).items():
        if not isinstance(item, dict):
            continue
        if agora - float(item.get("em") or 0) > _TTL_SEGUNDOS:
            continue
        vivos[chave] = item
    return vivos


def publicar_aviso_mfa(matricula: str, numero: str = "") -> None:
    """Grava o aviso em arquivo.

    O login roda na thread do Playwright. O cache do banco, a partir dessa
    thread, não chega na tela. O arquivo no mesmo servidor chega.
    """
    tt = (matricula or "").strip()
    if not tt:
        return
    try:
        with _AVISOS_LOCK:
            dados = _avisos_vivos(_ler_avisos())
            dados[tt] = {
                "matricula": tt,
                "numero": (numero or "").strip(),
                "mensagem": mensagem_aviso_mfa(tt, numero),
                "em": time.time(),
            }
            _gravar_avisos(dados)
    except Exception:
        logger.warning("[PAP] Não foi possível publicar o aviso de MFA no CRM.")


def limpar_aviso_mfa(matricula: str = "") -> None:
    tt = (matricula or "").strip()
    try:
        with _AVISOS_LOCK:
            if not tt:
                caminho = _caminho_avisos()
                if os.path.isfile(caminho):
                    os.remove(caminho)
                return
            dados = _avisos_vivos(_ler_avisos())
            dados.pop(tt, None)
            if dados:
                _gravar_avisos(dados)
            else:
                caminho = _caminho_avisos()
                if os.path.isfile(caminho):
                    os.remove(caminho)
    except Exception:
        logger.warning("[PAP] Não foi possível limpar o aviso de MFA no CRM.")


def _caminho_tela(chave: str) -> str:
    pasta = os.path.join(tempfile.gettempdir(), "pap_telas")
    os.makedirs(pasta, exist_ok=True)
    seguro = re.sub(r"[^A-Za-z0-9_-]", "", (chave or "").strip())[:80] or "pap"
    return os.path.join(pasta, seguro + ".jpg")


def publicar_tela_login(chave: str, imagem: bytes) -> None:
    """Guarda a foto da tela de aprovação para o modal da auditoria.

    O login roda na thread do Playwright. Gravar no cache do banco a partir
    dessa thread falha, então a foto vai para um arquivo no mesmo servidor.
    """
    if not (chave or "").strip() or not imagem:
        return
    caminho = _caminho_tela(chave)
    temporario = caminho + ".tmp"
    try:
        with open(temporario, "wb") as arquivo:
            arquivo.write(imagem)
        os.replace(temporario, caminho)
    except Exception as exc:
        logger.warning(
            "[PAP] Não foi possível guardar a tela de login (%s bytes): %s",
            len(imagem),
            type(exc).__name__,
        )


def obter_tela_login_b64(chave: str) -> str:
    if not (chave or "").strip():
        return ""
    caminho = _caminho_tela(chave)
    try:
        if not os.path.isfile(caminho):
            return ""
        if time.time() - os.path.getmtime(caminho) > _TTL_SEGUNDOS:
            return ""
        with open(caminho, "rb") as arquivo:
            return base64.b64encode(arquivo.read()).decode("ascii")
    except Exception as exc:
        logger.warning(
            "[PAP] Não foi possível ler a tela de login: %s",
            type(exc).__name__,
        )
        return ""


def limpar_tela_login(chave: str) -> None:
    if not (chave or "").strip():
        return
    caminho = _caminho_tela(chave)
    try:
        if os.path.isfile(caminho):
            os.remove(caminho)
    except Exception as exc:
        logger.warning(
            "[PAP] Não foi possível limpar a tela de login: %s",
            type(exc).__name__,
        )


def listar_avisos_mfa() -> list:
    try:
        with _AVISOS_LOCK:
            dados = _avisos_vivos(_ler_avisos())
    except Exception:
        logger.warning("[PAP] Não foi possível ler os avisos de MFA no CRM.")
        return []
    saida = []
    for item in dados.values():
        saida.append({
            "matricula": item.get("matricula") or "",
            "numero": item.get("numero") or "",
            "mensagem": item.get("mensagem") or "",
        })
    return saida
