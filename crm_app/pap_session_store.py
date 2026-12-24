"""Persistência de sessões PAP entre serviços (esteira vs worker WhatsApp).

Railway não permite o mesmo volume em dois serviços. Por isso o storage_state
fica no volume local de cada um e também no cache compartilhado (Redis/DB),
usando envelope com `updated_at` e `has_pap_auth` para que o estado mais
recente e íntegro vença sempre e sessões degradadas nunca envenenem o cache.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import shutil
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, TypeVar

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import SynchronousOnlyOperation
from django.db import close_old_connections

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_CACHE_PREFIX = "pap_session_state:"
# Cookie Microsoft costuma durar dias/semanas; 14 dias cobre MFA raro.
_CACHE_TTL_DEFAULT = 60 * 60 * 24 * 14
_PAP_AUTH_DOMAIN = "pap.niointernet.com.br"
_FRESHNESS_MARGIN_SECONDS = 1.0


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


def _storage_tem_auth_pap(state: Optional[dict]) -> bool:
    """True se o storage_state contiver cookies ou localStorage de pap.niointernet.com.br."""
    if not isinstance(state, dict):
        return False

    for cookie in state.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        dominio = str(cookie.get("domain") or "").lower()
        valor = str(cookie.get("value") or "")
        if _PAP_AUTH_DOMAIN in dominio and valor:
            return True

    for origem in state.get("origins") or []:
        if not isinstance(origem, dict):
            continue
        origin_url = str(origem.get("origin") or "").lower()
        if _PAP_AUTH_DOMAIN not in origin_url:
            continue
        local_storage = origem.get("localStorage") or []
        if isinstance(local_storage, list) and len(local_storage) > 0:
            return True

    return False


storage_tem_auth_pap = _storage_tem_auth_pap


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


def _gravar_json(caminho: str, dados: dict, *, mtime: Optional[float] = None) -> bool:
    pasta = os.path.dirname(caminho)
    try:
        os.makedirs(pasta, exist_ok=True)
        temporario = f"{caminho}.{os.getpid()}.tmp"
        with open(temporario, "w", encoding="utf-8") as arquivo:
            json.dump(dados, arquivo)
        os.replace(temporario, caminho)
        if mtime and mtime > 0:
            try:
                os.utime(caminho, (mtime, mtime))
            except OSError:
                pass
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


def _normalizar_envelope_cache(bruto: Any) -> Optional[Dict[str, Any]]:
    """Converte payload do Redis (envelope novo ou dict legado) em formato padronizado."""
    if isinstance(bruto, str) and bruto.strip():
        try:
            bruto = json.loads(bruto)
        except ValueError:
            return None
    if not isinstance(bruto, dict):
        return None

    # Formato novo: {"updated_at": float, "has_pap_auth": bool, "state": {...}}
    if isinstance(bruto.get("state"), dict) and "updated_at" in bruto:
        state = bruto["state"]
        try:
            updated_at = float(bruto.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        has_auth = bool(bruto.get("has_pap_auth")) if "has_pap_auth" in bruto else _storage_tem_auth_pap(state)
        return {
            "updated_at": updated_at,
            "has_pap_auth": has_auth,
            "state": state,
        }

    # Formato legado: dict puro de storage_state (sem chave "state").
    if "cookies" in bruto or "origins" in bruto:
        return {
            "updated_at": 0.0,
            "has_pap_auth": _storage_tem_auth_pap(bruto),
            "state": bruto,
        }

    return None


def _ler_envelope_cache(matricula: str) -> Optional[Dict[str, Any]]:
    chave = _chave_cache(matricula)

    def _get():
        return cache.get(chave)

    try:
        bruto = _cache_em_thread_sync(_get)
    except Exception as exc:
        logger.warning("[PAP] Cache de sessão indisponível na leitura: %s", type(exc).__name__)
        return None
    return _normalizar_envelope_cache(bruto)


def _ler_cache(matricula: str) -> Optional[dict]:
    env = _ler_envelope_cache(matricula)
    return env["state"] if env else None


def obter_metadados_sessao_cache(matricula: str) -> Optional[Dict[str, Any]]:
    """Retorna apenas metadados (`updated_at`, `has_pap_auth`) sem expor cookies."""
    tt = (matricula or "").strip()
    if not tt:
        return None
    env = _ler_envelope_cache(tt)
    if not env:
        return None
    return {
        "updated_at": float(env.get("updated_at") or 0.0),
        "has_pap_auth": bool(env.get("has_pap_auth")),
    }


def _gravar_cache(
    matricula: str,
    dados: dict,
    *,
    updated_at: Optional[float] = None,
) -> bool:
    chave = _chave_cache(matricula)
    ttl = _ttl_cache()
    has_pap_auth = _storage_tem_auth_pap(dados)

    # Proteção anti-degradação: nunca sobrescrever sessão PAP íntegra no Redis com estado sem auth PAP.
    if not has_pap_auth:
        existente = _ler_envelope_cache(matricula)
        if existente and existente.get("has_pap_auth"):
            logger.warning(
                "[PAP] Gravação degradada (sem auth PAP) bloqueada no cache para %s — mantendo sessão saudável.",
                (matricula or "").strip().upper(),
            )
            return False

    ts = float(updated_at if updated_at is not None else time.time())
    envelope = {
        "updated_at": ts,
        "has_pap_auth": has_pap_auth,
        "state": dados,
    }

    def _set():
        cache.set(chave, envelope, timeout=ttl)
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


def _deve_preferir_cache(
    *,
    local_dados: Optional[dict],
    local_mtime: float,
    env_cache: Optional[Dict[str, Any]],
) -> bool:
    """Decide se o estado do Redis deve substituir o arquivo local."""
    if not env_cache or not isinstance(env_cache.get("state"), dict):
        return False
    if local_dados is None:
        return True

    local_auth = _storage_tem_auth_pap(local_dados)
    cache_auth = bool(env_cache.get("has_pap_auth"))

    # (b) Local degradado (ex.: 1,6 KB só Microsoft) e Redis com sessão PAP íntegra.
    if not local_auth and cache_auth:
        return True
    # Local íntegro nunca deve ser regredido por cache degradado.
    if local_auth and not cache_auth:
        return False

    # (c) Mesmo status de auth: vence Redis estritamente mais novo (+1s de margem).
    cache_ts = float(env_cache.get("updated_at") or 0.0)
    return cache_ts > (local_mtime + _FRESHNESS_MARGIN_SECONDS)


def _mtime_seguro(caminho: str) -> float:
    try:
        return float(os.path.getmtime(caminho))
    except OSError:
        return 0.0


def localizar_sessao_com_metadados(matricula: str) -> Tuple[Optional[str], str, float]:
    """Retorna (caminho_ou_None, origem, updated_at) — origem: local|fallback|cache|nenhuma."""
    tt = (matricula or "").strip()
    if not tt:
        return None, "nenhuma", 0.0

    primario = caminho_sessao(tt)
    local_dados = _ler_json(primario) if os.path.isfile(primario) else None
    local_mtime = _mtime_seguro(primario) if local_dados is not None else 0.0

    origem_disco = "local" if local_dados is not None else "nenhuma"
    caminho_disco = primario if local_dados is not None else None

    if local_dados is None:
        for pasta in diretorios_fallback():
            candidato = caminho_sessao(tt, pasta)
            dados_fb = _ler_json(candidato) if os.path.isfile(candidato) else None
            if dados_fb is not None:
                local_dados = dados_fb
                local_mtime = _mtime_seguro(candidato)
                origem_disco = "fallback"
                caminho_disco = candidato
                break

    env_cache = _ler_envelope_cache(tt)
    if _deve_preferir_cache(
        local_dados=local_dados,
        local_mtime=local_mtime,
        env_cache=env_cache,
    ):
        assert env_cache is not None
        cache_ts = float(env_cache.get("updated_at") or 0.0)
        if _gravar_json(primario, env_cache["state"], mtime=cache_ts if cache_ts > 0 else None):
            ts_final = cache_ts if cache_ts > 0 else _mtime_seguro(primario)
            logger.info(
                "[PAP] Sessão %s sincronizada do cache compartilhado → %s (has_pap_auth=%s)",
                tt,
                os.path.basename(primario),
                bool(env_cache.get("has_pap_auth")),
            )
            return primario, "cache", ts_final
        if caminho_disco and os.path.isfile(caminho_disco):
            return caminho_disco, origem_disco, local_mtime
        return None, "cache", cache_ts

    if caminho_disco and os.path.isfile(caminho_disco):
        return caminho_disco, origem_disco, local_mtime

    return None, "nenhuma", 0.0


def localizar_sessao(matricula: str) -> Tuple[Optional[str], str]:
    """Retorna (caminho_ou_None, origem) — origem: local|fallback|cache|nenhuma."""
    caminho, origem, _updated_at = localizar_sessao_com_metadados(matricula)
    return caminho, origem


def preparar_sessao_com_metadados(matricula: str) -> Tuple[Optional[str], str, float]:
    """Garante arquivo local atualizado antes do Playwright e retorna (caminho, origem, updated_at)."""
    garantir_diretorios()
    caminho, origem, updated_at = localizar_sessao_com_metadados(matricula)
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

    valido = bool(caminho and os.path.isfile(caminho))
    return (caminho if valido else None), origem, (updated_at if valido else 0.0)


def preparar_sessao_para_login(matricula: str) -> Tuple[Optional[str], str]:
    """Garante arquivo local antes do Playwright e loga o diagnóstico."""
    caminho, origem, _updated_at = preparar_sessao_com_metadados(matricula)
    return caminho, origem


def espelhar_arquivo_sessao(matricula: str, caminho_origem: Optional[str] = None) -> bool:
    """Após Playwright salvar o storage_state, replica para fallbacks + cache."""
    tt = (matricula or "").strip()
    if not tt:
        return False
    origem = caminho_origem or caminho_sessao(tt)
    dados = _ler_json(origem)
    if not dados:
        return False

    agora = max(time.time(), _mtime_seguro(origem))
    ok = True
    for pasta in todos_diretorios():
        destino = caminho_sessao(tt, pasta)
        if os.path.abspath(destino) == os.path.abspath(origem):
            continue
        if not _gravar_json(destino, dados, mtime=agora):
            ok = False

    if not _gravar_cache(tt, dados, updated_at=agora):
        ok = False
    else:
        logger.info(
            "[PAP] Sessão de %s espelhada no cache compartilhado (has_pap_auth=%s).",
            tt,
            _storage_tem_auth_pap(dados),
        )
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
                # Mantém fallback MS no disco local sem destruir sessão PAP saudável no Redis.
                _gravar_json(primario, filtrado)
                _gravar_cache(tt, filtrado)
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
