"""Persistência de sessões PAP entre serviços (esteira vs worker WhatsApp).

Railway não permite o mesmo volume em dois serviços. Por isso o storage_state
fica no volume local de cada um e também no cache Django (tabela compartilhada
via Postgres), para o bot achar a sessão que a esteira gravou e vice-versa.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shutil
from typing import Callable, Iterable, List, Optional, Tuple, TypeVar

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SynchronousOnlyOperation
from django.db import close_old_connections

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_CACHE_PREFIX = "pap_session_state:"
# Cookie Microsoft costuma durar dias/semanas; 14 dias cobre MFA raro.
_CACHE_TTL_DEFAULT = 60 * 60 * 24 * 14


def _ttl_cache() -> int:
    try:
        return int(getattr(settings, "PAP_SESSIONS_CACHE_TTL", _CACHE_TTL_DEFAULT) or _CACHE_TTL_DEFAULT)
    except (TypeError, ValueError):
        return _CACHE_TTL_DEFAULT


def diretorio_principal() -> str:
    return str(
        getattr(settings, "PAP_SESSIONS_DIR", None)
        or os.path.join(settings.BASE_DIR, "pap_sessions")
    )


def diretorios_fallback() -> List[str]:
    """Paths extras (PAP_SESSIONS_FALLBACK_DIRS, separados por vírgula ou ';')."""
    bruto = str(getattr(settings, "PAP_SESSIONS_FALLBACK_DIRS", "") or "").strip()
    if not bruto:
        return []
    saida: List[str] = []
    for parte in bruto.replace(";", ",").split(","):
        caminho = parte.strip()
        if caminho and caminho not in saida and caminho != diretorio_principal():
            saida.append(caminho)
    return saida


def todos_diretorios() -> List[str]:
    dirs = [diretorio_principal()]
    for extra in diretorios_fallback():
        if extra not in dirs:
            dirs.append(extra)
    return dirs


def nome_arquivo_sessao(matricula: str) -> str:
    tt = (matricula or "").strip().upper()
    return f"pap_session_{tt}.json"


def caminho_sessao(matricula: str, pasta: Optional[str] = None) -> str:
    return os.path.join(pasta or diretorio_principal(), nome_arquivo_sessao(matricula))


def _chave_cache(matricula: str) -> str:
    return f"{_CACHE_PREFIX}{(matricula or '').strip().upper()}"


def garantir_diretorios() -> None:
    for pasta in todos_diretorios():
        try:
            os.makedirs(pasta, exist_ok=True)
        except OSError as exc:
            logger.warning("[PAP] Não criou pasta de sessão %s: %s", pasta, type(exc).__name__)


def _ler_json(caminho: str) -> Optional[dict]:
    if not caminho or not os.path.isfile(caminho):
        return None
    try:
        with open(caminho, encoding="utf-8") as arquivo:
            dados = json.load(arquivo)
        return dados if isinstance(dados, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _gravar_json(caminho: str, dados: dict) -> bool:
    pasta = os.path.dirname(caminho)
    try:
        os.makedirs(pasta, exist_ok=True)
        temporario = caminho + ".tmp"
        with open(temporario, "w", encoding="utf-8") as arquivo:
            json.dump(dados, arquivo)
        os.replace(temporario, caminho)
        return True
    except OSError as exc:
        logger.warning(
            "[PAP] Falha ao gravar sessão em %s: %s",
            caminho,
            type(exc).__name__,
        )
        return False


def _cache_em_thread_sync(fn: Callable[[], _T]) -> _T:
    """DatabaseCache/ORM não pode rodar no contexto async do Playwright.

    Em SynchronousOnlyOperation, executa em thread dedicada com conexões limpas.
    """

    def _runner() -> _T:
        close_old_connections()
        try:
            return fn()
        finally:
            close_old_connections()

    try:
        return _runner()
    except SynchronousOnlyOperation:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_runner).result(timeout=20)


def _ler_cache(matricula: str) -> Optional[dict]:
    chave = _chave_cache(matricula)

    def _get():
        return cache.get(chave)

    try:
        bruto = _cache_em_thread_sync(_get)
    except Exception as exc:
        logger.warning("[PAP] Cache de sessão indisponível na leitura: %s", type(exc).__name__)
        return None
    if isinstance(bruto, dict):
        return bruto
    if isinstance(bruto, str) and bruto.strip():
        try:
            dados = json.loads(bruto)
            return dados if isinstance(dados, dict) else None
        except ValueError:
            return None
    return None


def _gravar_cache(matricula: str, dados: dict) -> bool:
    chave = _chave_cache(matricula)
    ttl = _ttl_cache()

    def _set():
        cache.set(chave, dados, timeout=ttl)
        return True

    try:
        return bool(_cache_em_thread_sync(_set))
    except Exception as exc:
        logger.warning("[PAP] Cache de sessão indisponível na gravação: %s", type(exc).__name__)
        return False


def _apagar_cache(matricula: str) -> None:
    chave = _chave_cache(matricula)

    def _delete():
        cache.delete(chave)
        return None

    try:
        _cache_em_thread_sync(_delete)
    except Exception as exc:
        logger.warning("[PAP] Falha ao limpar cache de sessão: %s", type(exc).__name__)


def localizar_sessao(matricula: str) -> Tuple[Optional[str], str]:
    """Retorna (caminho_ou_None, origem) — origem: local|fallback|cache|nenhuma."""
    tt = (matricula or "").strip()
    if not tt:
        return None, "nenhuma"

    primario = caminho_sessao(tt)
    if os.path.isfile(primario):
        return primario, "local"

    for pasta in diretorios_fallback():
        candidato = caminho_sessao(tt, pasta)
        if os.path.isfile(candidato):
            return candidato, "fallback"

    dados = _ler_cache(tt)
    if dados:
        if _gravar_json(primario, dados):
            logger.info(
                "[PAP] Sessão %s restaurada do cache compartilhado → %s",
                tt,
                os.path.basename(primario),
            )
            return primario, "cache"
        return None, "cache"

    return None, "nenhuma"


def preparar_sessao_para_login(matricula: str) -> Tuple[Optional[str], str]:
    """Garante arquivo local antes do Playwright e loga o diagnóstico."""
    garantir_diretorios()
    caminho, origem = localizar_sessao(matricula)
    tt = (matricula or "").strip() or "?"

    if origem == "fallback" and caminho:
        destino = caminho_sessao(tt)
        try:
            if os.path.abspath(caminho) != os.path.abspath(destino):
                shutil.copy2(caminho, destino)
                caminho = destino
                logger.info(
                    "[PAP] Sessão encontrada para %s (fallback) — copiada para o volume local.",
                    tt,
                )
            else:
                logger.info("[PAP] Sessão encontrada para %s (fallback).", tt)
        except OSError as exc:
            logger.warning(
                "[PAP] Sessão fallback de %s não copiou (%s); usando origem.",
                tt,
                type(exc).__name__,
            )
    elif origem == "local":
        logger.info("[PAP] Sessão encontrada para %s (volume local).", tt)
    elif origem == "cache":
        logger.info("[PAP] Sessão encontrada para %s (cache compartilhado entre serviços).", tt)
    else:
        logger.info("[PAP] Sem sessão — %s vai precisar MFA se a Microsoft pedir.", tt)

    return caminho if caminho and os.path.isfile(caminho) else None, origem


def espelhar_arquivo_sessao(matricula: str, caminho_origem: Optional[str] = None) -> bool:
    """Após Playwright salvar o storage_state, replica para fallbacks + cache."""
    tt = (matricula or "").strip()
    if not tt:
        return False
    origem = caminho_origem or caminho_sessao(tt)
    dados = _ler_json(origem)
    if not dados:
        return False

    ok = True
    for pasta in todos_diretorios():
        destino = caminho_sessao(tt, pasta)
        if os.path.abspath(destino) == os.path.abspath(origem):
            continue
        if not _gravar_json(destino, dados):
            ok = False

    if not _gravar_cache(tt, dados):
        ok = False
    else:
        logger.info("[PAP] Sessão de %s espelhada no cache compartilhado.", tt)
    return ok


def gravar_sessao_dados(matricula: str, dados: dict) -> bool:
    """Grava dict de storage_state no primary, fallbacks e cache."""
    tt = (matricula or "").strip()
    if not tt or not isinstance(dados, dict):
        return False
    garantir_diretorios()
    primario = caminho_sessao(tt)
    if not _gravar_json(primario, dados):
        return False
    return espelhar_arquivo_sessao(tt, primario)


def invalidar_sessao(
    matricula: str,
    *,
    preservar_microsoft: bool = False,
    filtrar_dispositivo=None,
) -> None:
    """Remove sessão local/fallback/cache. Com preservar_microsoft, reescreve só cookies MS."""
    tt = (matricula or "").strip()
    if not tt:
        return

    primario = caminho_sessao(tt)
    if preservar_microsoft and filtrar_dispositivo and os.path.isfile(primario):
        dados = _ler_json(primario)
        if dados:
            filtrado = filtrar_dispositivo(dados)
            if filtrado:
                gravar_sessao_dados(tt, filtrado)
                return

    for pasta in todos_diretorios():
        caminho = caminho_sessao(tt, pasta)
        if not os.path.isfile(caminho):
            continue
        try:
            os.remove(caminho)
            logger.info("[PAP] Storage state invalidado: %s", caminho)
        except OSError as exc:
            logger.warning("[PAP] Falha ao remover storage state: %s", exc)
    _apagar_cache(tt)


def caminhos_existentes(matricula: str) -> Iterable[str]:
    tt = (matricula or "").strip()
    for pasta in todos_diretorios():
        caminho = caminho_sessao(tt, pasta)
        if os.path.isfile(caminho):
            yield caminho
