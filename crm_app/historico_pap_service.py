# crm_app/historico_pap_service.py
"""Busca o histórico PAP (venda / interesse / pré-venda) com a sessão do usuário.

Ritmo igual à tela: 15 por página, pausa entre páginas. Não abre Detalhar.
Não grava Venda — só protocolos em HistoricoPapPedido.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional, Tuple

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from crm_app.historico_pap import (
    LIMIT_PAGINA,
    MAX_DIAS_BUSCA,
    PAP_HISTORICO_URL,
    STATUS_LISTA_PADRAO,
    TIPO_API_ALIASES,
    extrair_lista_api,
    map_pedido_api,
    montar_url_vendas,
    montar_xlsx_historico,
    normalizar_pedido,
    parse_arquivo_exportacao,
    tipos_solicitados,
)

logger = logging.getLogger(__name__)

# Fallback em memória caso a tabela de cache (django_cache_table) não esteja inicializada
_IN_MEMORY_CACHE: dict[str, tuple[Any, float]] = {}


def _cache_get(key: str) -> Any:
    try:
        val = cache.get(key)
        if val is not None:
            return val
    except Exception:
        pass
    item = _IN_MEMORY_CACHE.get(key)
    if item:
        val, exp_ts = item
        if exp_ts > time.time():
            return val
        _IN_MEMORY_CACHE.pop(key, None)
    return None


def _cache_set(key: str, val: Any, timeout_seconds: int = 3600) -> None:
    exp_ts = time.time() + timeout_seconds
    _IN_MEMORY_CACHE[key] = (val, exp_ts)
    try:
        cache.set(key, val, timeout_seconds)
    except Exception:
        pass


def _cache_delete(key: str) -> None:
    _IN_MEMORY_CACHE.pop(key, None)
    try:
        cache.delete(key)
    except Exception:
        pass


def limpar_jwt(token: str) -> str:
    """Extrai a sequência pura de Base64/Base64URL do JWT, eliminando Bearer, aspas ou espaços."""
    if not token or not isinstance(token, str):
        return ""
    t = token.strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    t = t.strip("\"'`")
    m = re.search(r"eyJ[A-Za-z0-9_\-\+\/=]{5,}\.[A-Za-z0-9_\-\+\/=]{5,}\.[A-Za-z0-9_\-\+\/=]{5,}", t)
    if m:
        return m.group(0)
    if t.startswith("eyJ") and t.count(".") == 2:
        return t
    return ""


def validar_e_decodificar_jwt(token: str) -> tuple[bool, Optional[dict], str]:
    """
    Valida formato de JWT e verifica se está expirado.
    Retorna (valido, payload_dict, motivo_ou_token_limpo).
    """
    if not token or not isinstance(token, str):
        return False, None, "Token vazio ou formato inválido."
    clean = limpar_jwt(token)
    if not clean:
        return False, None, "Token não possui estrutura de JWT válido (esperado eyJ...)."
    parts = clean.split(".")
    payload_b64 = parts[1]
    rem = len(payload_b64) % 4
    if rem > 0:
        payload_b64 += "=" * (4 - rem)
    try:
        decoded_bytes = base64.urlsafe_b64decode(payload_b64)
        payload = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as exc:
        return False, None, f"Payload do JWT ilegível: {exc}"

    exp = payload.get("exp")
    if exp is not None:
        try:
            exp_ts = float(exp)
            agora = time.time()
            if exp_ts <= agora:
                dt_exp = datetime.fromtimestamp(exp_ts).strftime("%d/%m/%Y %H:%M:%S")
                return False, payload, f"Token expirado em {dt_exp}."
            if exp_ts - agora < 30:
                return False, payload, "Token expirando em menos de 30 segundos."
        except (ValueError, TypeError):
            pass
    return True, payload, clean


def obter_token_cache(matricula: str) -> tuple[Optional[str], Optional[dict]]:
    """Obtém token em cache se ainda for válido e não expirado."""
    matricula_clean = (matricula or "").strip()
    keys_to_check = [f"pap_token_{matricula_clean}"] if matricula_clean else []
    keys_to_check.append("pap_token_global")
    for k in keys_to_check:
        tok = _cache_get(k)
        if tok:
            ok, payload, clean = validar_e_decodificar_jwt(tok)
            if ok:
                return clean, payload
            _cache_delete(k)
    return None, None


def salvar_token_cache(matricula: str, token: str, exp_ts: Optional[float] = None) -> None:
    """Salva token no cache com TTL baseado na expiração do JWT (máx 2 horas)."""
    ok, payload, clean = validar_e_decodificar_jwt(token)
    if not ok:
        return
    agora = time.time()
    exp = exp_ts or (payload.get("exp") if payload else None)
    if exp:
        ttl = max(60, int(float(exp) - agora - 60))
        ttl = min(ttl, 7200)
    else:
        ttl = 3600
    matricula_clean = (matricula or "").strip()
    if matricula_clean:
        _cache_set(f"pap_token_{matricula_clean}", clean, ttl)
    _cache_set("pap_token_global", clean, ttl)


def remover_token_cache(matricula: str) -> None:
    matricula_clean = (matricula or "").strip()
    if matricula_clean:
        _cache_delete(f"pap_token_{matricula_clean}")
    _cache_delete("pap_token_global")


def verificar_cooldown_login(matricula: str) -> tuple[bool, int]:
    """Retorna (esta_em_cooldown, segundos_restantes)."""
    matricula_clean = (matricula or "").strip()
    keys = [f"pap_cooldown_{matricula_clean}"] if matricula_clean else []
    keys.append("pap_cooldown_global")
    agora = time.time()
    for k in keys:
        until = _cache_get(k)
        if until:
            try:
                until_f = float(until)
                if until_f > agora:
                    return True, int(until_f - agora)
            except (ValueError, TypeError):
                pass
            _cache_delete(k)
    return False, 0


def registrar_cooldown_login(matricula: str, segundos: int = 900) -> None:
    """Ativa cooldown de login para evitar bloqueio por tentativas automáticas seguidas."""
    matricula_clean = (matricula or "").strip()
    until = time.time() + segundos
    if matricula_clean:
        _cache_set(f"pap_cooldown_{matricula_clean}", until, segundos)
    _cache_set("pap_cooldown_global", until, segundos)
    logger.warning("[HISTORICO PAP] Cooldown de login ativado por %s segundos para matrícula %s", segundos, matricula_clean)


def limpar_cooldown_login(matricula: str) -> None:
    matricula_clean = (matricula or "").strip()
    if matricula_clean:
        _cache_delete(f"pap_cooldown_{matricula_clean}")
    _cache_delete("pap_cooldown_global")


def _cred_fingerprint_pap(matricula: str, senha: str) -> str:
    raw = f"{(matricula or '').strip()}|{(senha or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _mensagem_indica_falha_credencial_pap(mensagem: str) -> bool:
    """Falha de matrícula/senha (não MFA/OTP temporário nem cooldown)."""
    low = (mensagem or "").lower()
    if not low:
        return False
    # Temporários / operacionais — não pausam a rotina.
    if any(
        x in low
        for x in (
            "cooldown",
            "authenticator",
            "fast pass",
            "otp",
            "playwright",
            "sistema pap ocupado",
            "jwt malformed",
        )
    ):
        return False
    return any(
        x in low
        for x in (
            "login falhou",
            "falha ao logar",
            "credenciais inválidas",
            "invalid credentials",
            "senha expirada",
            "password expired",
            "confira a senha",
            "verifique matrícula",
            "verifique matricula",
            "não tem matrícula/senha",
            "nao tem matricula/senha",
            "matrícula/senha pap",
            "matricula/senha pap",
            "erro_credencial",
            "senha do pap",
        )
    )


def registrar_pausa_rotina_automatica(
    *,
    motivo: str,
    login_pap=None,
    matricula: str = "",
    senha: str = "",
    busca_id: Optional[int] = None,
) -> None:
    """Pausa a rotina 06:00 até matrícula/senha PAP serem atualizadas (ou login ok)."""
    from crm_app.models import HistoricoPapBusca

    if login_pap and (not matricula or not senha):
        from crm_app.pool_historico_pap import resolver_credencial_historico_pap

        mat_r, sen_r, _fonte = resolver_credencial_historico_pap(login_pap)
        matricula = matricula or mat_r
        senha = senha or sen_r
    mat = (matricula or getattr(login_pap, "matricula_pap", None) or "").strip()
    sen = (senha or getattr(login_pap, "senha_pap", None) or "").strip()
    fp = _cred_fingerprint_pap(mat, sen)
    motivo_limpo = (motivo or "Falha de login no PAP.")[:500]
    agora = timezone.now()
    payload_extra = {
        "pausa_rotina_auto": True,
        "cred_fp": fp,
        "motivo_pausa": motivo_limpo,
        "pausada_em": agora.isoformat(),
        "login_pap_id": getattr(login_pap, "id", None),
        "login_pap": getattr(login_pap, "username", "") or "",
    }

    def _gravar():
        if busca_id:
            busca = HistoricoPapBusca.objects.filter(pk=busca_id).first()
            if busca:
                rj = dict(busca.relatorio_json or {})
                rj.update(payload_extra)
                rj["fase"] = "pausado_login"
                HistoricoPapBusca.objects.filter(pk=busca_id).update(
                    status=HistoricoPapBusca.STATUS_ERRO,
                    mensagem=(motivo_limpo + " Rotina automática pausada até atualizar login/senha PAP.")[:500],
                    finalizado_em=agora,
                    relatorio_json=rj,
                )
                return
        hoje = timezone.localdate()
        HistoricoPapBusca.objects.create(
            usuario=None,
            login_pap=login_pap,
            status=HistoricoPapBusca.STATUS_ERRO,
            data_inicio=hoje,
            data_fim=hoje,
            pdv="",
            tipos=["INTERESSE", "VENDA"],
            mensagem=(motivo_limpo + " Rotina automática pausada até atualizar login/senha PAP.")[:500],
            finalizado_em=agora,
            relatorio_json={**payload_extra, "fase": "pausado_login", "origem_automatica": True},
        )

    try:
        # _run_django_sync existe no módulo em tempo de chamada (thread do Playwright).
        _run_django_sync(_gravar)
    except Exception:
        try:
            _gravar()
        except Exception:
            logger.exception("[HISTORICO PAP] Não foi possível gravar pausa da rotina.")
            return
    logger.warning(
        "[HISTORICO PAP] Rotina automática PAUSADA (login): %s (login=%s)",
        motivo_limpo,
        getattr(login_pap, "username", "?"),
    )


def limpar_pausa_rotina_automatica(*, motivo: str = "login_ok") -> int:
    """Remove flags de pausa da rotina (credenciais ok ou atualizadas)."""
    from crm_app.models import HistoricoPapBusca

    def _limpar():
        qs = HistoricoPapBusca.objects.filter(relatorio_json__pausa_rotina_auto=True)
        n = 0
        agora = timezone.now().isoformat()
        for busca in qs.iterator():
            rj = dict(busca.relatorio_json or {})
            if not rj.get("pausa_rotina_auto"):
                continue
            rj["pausa_rotina_auto"] = False
            rj["pausa_liberada_em"] = agora
            rj["pausa_liberada_motivo"] = motivo
            busca.relatorio_json = rj
            busca.save(update_fields=["relatorio_json"])
            n += 1
        return n

    try:
        n = int(_run_django_sync(_limpar) or 0)
    except Exception:
        n = int(_limpar() or 0)
    if n:
        logger.info("[HISTORICO PAP] Pausa da rotina liberada (%s) em %s registro(s).", motivo, n)
    return n


def obter_pausa_rotina_automatica() -> Optional[dict]:
    """
    Se a rotina 06:00 estiver pausada por falha de login, retorna o resumo.
    Libera automaticamente se matrícula/senha do login usado mudaram.
    """
    from crm_app.models import HistoricoPapBusca

    def _obter():
        return (
            HistoricoPapBusca.objects.filter(relatorio_json__pausa_rotina_auto=True)
            .select_related("login_pap")
            .order_by("-iniciado_em")
            .first()
        )

    try:
        busca = _obter()
    except Exception:
        busca = None
    if not busca:
        return None
    rj = busca.relatorio_json or {}
    login = busca.login_pap
    fp_pausa = (rj.get("cred_fp") or "").strip()
    if login and fp_pausa:
        from crm_app.pool_historico_pap import resolver_credencial_historico_pap

        mat_r, sen_r, _fonte = resolver_credencial_historico_pap(login)
        fp_atual = _cred_fingerprint_pap(mat_r, sen_r)
        if fp_atual != fp_pausa:
            limpar_pausa_rotina_automatica(motivo="credenciais_atualizadas")
            return None
    return {
        "pausada": True,
        "motivo": rj.get("motivo_pausa") or busca.mensagem or "Falha de login no PAP.",
        "desde": rj.get("pausada_em") or (busca.finalizado_em.isoformat() if busca.finalizado_em else ""),
        "login_pap": getattr(login, "username", None) or rj.get("login_pap") or "",
        "busca_id": busca.id,
    }


def obter_status_sessao_pap(matricula: str) -> dict:
    """Status resumido para a UI: token ativo, cooldown e expiração."""
    tok, payload = obter_token_cache(matricula)
    em_cooldown, seg_cooldown = verificar_cooldown_login(matricula)
    exp_min = 0
    if payload and payload.get("exp"):
        try:
            exp_min = max(0, int((float(payload["exp"]) - time.time()) // 60))
        except Exception:
            exp_min = 0
    return {
        "tem_token_valido": bool(tok),
        "expira_em_minutos": exp_min,
        "cooldown_ativo": em_cooldown,
        "cooldown_restante_minutos": max(1, seg_cooldown // 60) if em_cooldown else 0,
        "matricula": (matricula or "").strip(),
    }


# Extrai Bearer JWT do cookie/localStorage varrendo todas as chaves e Redux persist.
JS_TOKEN = """
() => {
  const cleanJwt = (s) => {
    if (!s || typeof s !== 'string') return '';
    const m = s.match(/eyJ[A-Za-z0-9_\\-\\+\\/=]{5,}\\.[A-Za-z0-9_\\-\\+\\/=]{5,}\\.[A-Za-z0-9_\\-\\+\\/=]{5,}/);
    return m ? m[0] : '';
  };

  for (const store of [localStorage, sessionStorage]) {
    try {
      for (const key of ['token', 'accessToken', 'access_token', 'authToken', 'jwt', 'auth', 'user']) {
        const val = store.getItem(key);
        const jwt = cleanJwt(val);
        if (jwt) return jwt;
      }
      for (let i = 0; i < store.length; i++) {
        const k = store.key(i);
        const val = store.getItem(k);
        const jwt = cleanJwt(val);
        if (jwt) return jwt;

        if (val && (val.startsWith('{') || val.startsWith('['))) {
          const walk = (o, depth) => {
            if (!o || depth > 5) return '';
            if (typeof o === 'string') {
              const j = cleanJwt(o);
              if (j) return j;
              if (o.startsWith('{') || o.startsWith('[')) {
                try { return walk(JSON.parse(o), depth + 1); } catch (e) {}
              }
              return '';
            }
            if (typeof o === 'object') {
              for (const prop of Object.keys(o)) {
                const res = walk(o[prop], depth + 1);
                if (res) return res;
              }
            }
            return '';
          };
          try {
            const found = walk(JSON.parse(val), 0);
            if (found) return found;
          } catch (e) {}
        }
      }
    } catch (e) {}
  }

  try {
    const cookies = (document.cookie || '').split(';');
    for (const c of cookies) {
      const parts = c.trim().split('=');
      if (parts.length >= 2) {
        const val = decodeURIComponent(parts.slice(1).join('='));
        const jwt = cleanJwt(val);
        if (jwt) return jwt;
      }
    }
  } catch (e) {}

  return '';
}
"""

JS_FETCH = """
async (url) => {
  try {
    const raw = (document.cookie.split(';').map(c => c.trim()).find(c => c.startsWith('token=')) || '').slice(6);
    const headers = { Accept: 'application/json' };
    if (raw) {
      const t = decodeURIComponent(raw);
      headers.Authorization = t.startsWith('Bearer') ? t : ('Bearer ' + t);
    }
    const r = await fetch(url, { credentials: 'include', headers });
    const text = await r.text();
    let json = null;
    try { json = JSON.parse(text); } catch (e) {
      return { ok: false, status: r.status, error: 'parse', preview: text.slice(0, 280) };
    }
    return { ok: r.ok, status: r.status, json };
  } catch (e) {
    return { ok: false, status: 0, error: String((e && e.message) || e || 'fetch_failed') };
  }
}
"""


def _extrair_token_cookies(page) -> str:
    """Extrai o cookie 'token' diretamente dos cookies do Playwright (imune ao path /administrativo)."""
    if not page:
        return ""
    try:
        cookies = page.context.cookies()
        for c in cookies:
            if c.get("name") == "token" and "pap.niointernet.com.br" in (c.get("domain") or ""):
                val = (c.get("value") or "").strip()
                clean = limpar_jwt(val)
                if clean:
                    return clean
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Não foi possível ler cookies do contexto: %s", exc)
    return ""


def _extrair_token(page) -> str:
    if not page:
        return ""
    # 1. Tentar ler do cookie "token" gerenciado pelo Playwright (imune ao path /administrativo)
    c_tok = _extrair_token_cookies(page)
    if c_tok:
        return c_tok
    # 2. Tentar via JS evaluation em localStorage/sessionStorage/document.cookie
    try:
        raw = page.evaluate(JS_TOKEN)
        if raw:
            return limpar_jwt((raw or "").strip())
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Não foi possível ler token da página: %s", exc)
    return ""


def _gerar_anti_replay_hash() -> str:
    """Replica _getAuthorizationToken da SPA: encodeObjectBase64Xor(JSON.stringify(new Date))."""
    from datetime import datetime, timezone as dt_tz

    key = "-5Hsrpt5gb93N5L9ePT2bBC9MI9ThLctvltkuoOqh2Q"
    agora = datetime.now(dt_tz.utc)
    # Equivalente a Date.toISOString() / JSON.stringify(new Date)
    iso = agora.strftime("%Y-%m-%dT%H:%M:%S.") + f"{agora.microsecond // 1000:03d}Z"
    plaintext = json.dumps(iso)  # inclui aspas, como JSON.stringify(new Date)
    encoded = bytearray()
    for i, char in enumerate(plaintext):
        encoded.append(ord(char) ^ ord(key[i % len(key)]))
    return base64.b64encode(bytes(encoded)).decode("ascii")


def _jwt_base_sem_hash(token: str) -> str:
    """Remove hash anti-replay (36) se presente; devolve JWT puro (~297)."""
    t = limpar_jwt(token) or (token or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    parts = t.split(".")
    if len(parts) != 3:
        return t
    sig = parts[2]
    if len(sig) >= 43 + 36:
        return f"{parts[0]}.{parts[1]}.{sig[:-36]}"
    if len(sig) > 43:
        return f"{parts[0]}.{parts[1]}.{sig[:43]}"
    return t


def _headers_auth(token: str, *, regenerar_anti_replay: bool = True) -> dict[str, str]:
    """
    Monta headers como a SPA (_getAuthorizationToken):
    cookie.token + encodeObjectBase64Xor(JSON.stringify(new Date))
    SEM prefixo Bearer.
    """
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://pap.niointernet.com.br",
        "Referer": "https://pap.niointernet.com.br/administrativo/historico",
    }
    if not token:
        return headers

    base_jwt = _jwt_base_sem_hash(token)
    if regenerar_anti_replay:
        t = base_jwt + _gerar_anti_replay_hash()
        logger.info(
            "[HISTORICO PAP] Authorization fresco (jwt=%d + hash36 => %d, sem Bearer).",
            len(base_jwt),
            len(t),
        )
    else:
        # Só para diagnóstico: reutiliza token+hash capturado (pode já estar velho)
        t = limpar_jwt(token) or base_jwt
        logger.info(
            "[HISTORICO PAP] Authorization capturado sem regenerar (len=%d).",
            len(t),
        )

    headers["Authorization"] = t
    return headers


def _fetch_json_http(url: str, headers: dict[str, str]) -> dict:
    try:
        resp = requests.get(url, headers=headers, timeout=60)
        status = resp.status_code
        text = resp.text
        try:
            json_body = resp.json()
        except Exception:
            json_body = None
            try:
                json_body = json.loads(text)
            except Exception:
                return {
                    "ok": False,
                    "status": status,
                    "error": "parse",
                    "preview": (text or "")[:280],
                }
        if status in (401, 403):
            logger.warning("[HISTORICO PAP] API HTTP %s — preview=%s", status, (text or "")[:180].replace("\n", " "))
        return {
            "ok": 200 <= status < 300,
            "status": status,
            "json": json_body,
            "preview": (text or "")[:280],
        }
    except Exception as exc:
        return {"ok": False, "status": 0, "error": f"requests: {exc}"}


def _log_cookies_debug(page, dominio: str = "pap-api.niointernet.com.br") -> None:
    """Loga os cookies e Web Storage (local/session) presentes no contexto Playwright para diagnóstico."""
    if not page:
        return
    try:
        all_cookies = page.context.cookies()
        api_cookies = [c for c in all_cookies if dominio in (c.get("domain") or "")]
        front_cookies = [c for c in all_cookies if "pap.niointernet.com.br" in (c.get("domain") or "")]
        logger.warning(
            "[HISTORICO PAP][DEBUG] Cookies no contexto: total=%d pap-api=%d pap-front=%d",
            len(all_cookies), len(api_cookies), len(front_cookies),
        )
        for c in api_cookies:
            val = (c.get("value") or "")[:50]
            logger.warning(
                "[HISTORICO PAP][DEBUG] Cookie API: name=%s domain=%s path=%s val_inicio=%s",
                c.get("name"), c.get("domain"), c.get("path"), val,
            )
        for c in front_cookies:
            val = (c.get("value") or "")
            logger.warning(
                "[HISTORICO PAP][DEBUG] Cookie FRONT: name=%s domain=%s path=%s dots=%d len=%d val_inicio=%s val_fim=%s",
                c.get("name"), c.get("domain"), c.get("path"),
                val.count("."), len(val), val[:40], val[-20:],
            )
        
        # Dump Web Storage (LocalStorage e SessionStorage)
        try:
            ls_data = page.evaluate("() => { let d={}; for(let i=0; i<localStorage.length; i++) { let k=localStorage.key(i); d[k] = localStorage.getItem(k); } return d; }")
            ss_data = page.evaluate("() => { let d={}; for(let i=0; i<sessionStorage.length; i++) { let k=sessionStorage.key(i); d[k] = sessionStorage.getItem(k); } return d; }")
            
            logger.warning("[HISTORICO PAP][DEBUG] LocalStorage keys: %s", list(ls_data.keys()))
            for k, v in ls_data.items():
                if v and len(v) > 20:
                    logger.warning("[HISTORICO PAP][DEBUG] LocalStorage[%s] (len=%d): %s...%s", k, len(v), v[:40], v[-20:])
                else:
                    logger.warning("[HISTORICO PAP][DEBUG] LocalStorage[%s]: %s", k, v)
                    
            logger.warning("[HISTORICO PAP][DEBUG] SessionStorage keys: %s", list(ss_data.keys()))
        except Exception as exc_ws:
            logger.warning("[HISTORICO PAP][DEBUG] Falha ao ler Web Storage: %s", exc_ws)
            
    except Exception as exc:
        logger.warning("[HISTORICO PAP][DEBUG] Falha ao listar cookies: %s", exc)


def _fetch_json(page, url: str, token: str = "") -> dict:
    """
    Busca JSON da API do PAP.

    NÃO usar page.evaluate(fetch): o bundle.js da SPA intercepta window.fetch
    e as chamadas manuais falham com "Failed to fetch".

    Estratégia:
    1) Playwright APIRequestContext (fora do JS da página) com Authorization da SPA
    2) HTTP requests direto
    3) Fallback regenerando anti-replay (só se o token vier sem hash)
    """
    tok = (token or "").strip()
    if not tok and page:
        tok = limpar_jwt(_extrair_token(page))

    def _parse_playwright_resp(resp) -> dict:
        status = resp.status
        text = resp.text()
        try:
            json_body = resp.json()
        except Exception:
            try:
                json_body = json.loads(text)
            except Exception:
                json_body = None
        return {
            "ok": 200 <= status < 300,
            "status": status,
            "json": json_body,
            "preview": (text or "")[:280],
        }

    def _tentar(headers: dict[str, str], rotulo: str) -> dict:
        auth_len = len(headers.get("Authorization") or "")
        # 1) context.request — bypassa o fetch patchado da SPA
        if page:
            try:
                resp = page.context.request.get(url, headers=headers, timeout=45000)
                parsed = _parse_playwright_resp(resp)
                if parsed["ok"]:
                    logger.info("[HISTORICO PAP] context.request (%s) OK: %s", rotulo, parsed["status"])
                    return parsed
                logger.warning(
                    "[HISTORICO PAP] context.request (%s) %s auth_len=%d — preview=%s",
                    rotulo,
                    parsed["status"],
                    auth_len,
                    (parsed.get("preview") or "")[:180].replace("\n", " "),
                )
                if parsed["status"] not in (401, 403):
                    return parsed
            except Exception as exc:
                logger.warning("[HISTORICO PAP] context.request (%s) falhou (%s)", rotulo, exc)

        # 2) HTTP direto
        resp_http = _fetch_json_http(url, headers)
        if resp_http.get("ok"):
            logger.info("[HISTORICO PAP] HTTP direto (%s) OK", rotulo)
            return resp_http
        logger.warning(
            "[HISTORICO PAP] HTTP direto (%s) %s auth_len=%d — preview=%s",
            rotulo,
            resp_http.get("status"),
            auth_len,
            (resp_http.get("preview") or "")[:120],
        )
        return resp_http

    # Sempre regenera hash fresco (como _getAuthorizationToken da SPA)
    headers_fresh = _headers_auth(tok, regenerar_anti_replay=True)
    res = _tentar(headers_fresh, "hash-fresco")
    if res.get("ok"):
        return res

    # Diagnóstico: tenta o token capturado sem regenerar (pode já estar velho)
    headers_cap = _headers_auth(tok, regenerar_anti_replay=False)
    res2 = _tentar(headers_cap, "capturado-cru")
    if res2.get("ok"):
        return res2

    return res if res.get("status") else res2


def _navegar_ao_historico_spa(page, *, force_reload: bool = False, rapido: bool = False) -> None:
    """Navega para o Histórico de Pedidos via menu lateral da SPA ou goto direto.

    force_reload=True: sempre recarrega a URL do histórico. Necessário na coleta,
    porque o login já pode ter aberto /historico e disparado /vendas antes dos
    listeners/route estarem instalados — sem reload, a SPA não chama de novo.

    rapido=True: waits menores (período curto / "hoje").
    """
    if not page:
        return
    url_atual = (page.url or "").lower()
    ja_no_historico = "administrativo/historico" in url_atual
    settle_reload = 800 if rapido else 2500
    settle_menu = 1200 if rapido else 2000
    settle_goto = 800 if rapido else 2000
    sel_timeout = 6000 if rapido else 10000

    if ja_no_historico and force_reload:
        try:
            logger.info("[HISTORICO PAP] Reload forçado do Histórico para capturar /vendas.")
            try:
                with page.expect_response(
                    lambda r: "/api/portal/vendas" in ((r.url or "").lower()),
                    timeout=8000 if rapido else 12000,
                ):
                    page.goto(PAP_HISTORICO_URL, wait_until="domcontentloaded", timeout=30000 if rapido else 45000)
            except Exception:
                page.goto(PAP_HISTORICO_URL, wait_until="domcontentloaded", timeout=30000 if rapido else 45000)
                page.wait_for_timeout(settle_reload)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] reload histórico: %s", exc)
        try:
            page.wait_for_selector(
                'button#drawer-filter, button:has-text("Filtrar"), button:has-text("Buscar")',
                timeout=sel_timeout,
            )
        except Exception:
            page.wait_for_timeout(800 if rapido else 2000)
        return

    if ja_no_historico:
        try:
            page.wait_for_selector(
                'button#drawer-filter, button:has-text("Filtrar"), button:has-text("Buscar")',
                timeout=sel_timeout,
            )
        except Exception:
            page.wait_for_timeout(1000 if rapido else 3000)
        return

    # Tentar navegação suave pelo menu da SPA (como a Ana faz)
    try:
        btn_pedidos = page.query_selector('text="Pedidos"') or page.query_selector('div:has-text("Pedidos")')
        if btn_pedidos and btn_pedidos.is_visible():
            btn_pedidos.click()
            page.wait_for_timeout(500 if rapido else 800)
            btn_hist = page.query_selector('text="Histórico de Pedidos"') or page.query_selector('a[href*="historico"]')
            if btn_hist and btn_hist.is_visible():
                btn_hist.click()
                page.wait_for_timeout(settle_menu)
                if "historico" in (page.url or "").lower():
                    logger.info("[HISTORICO PAP] Navegação ao Histórico via menu SPA concluída com sucesso!")
                    return
    except Exception as exc:
        logger.debug("[HISTORICO PAP] Navegação por menu SPA falhou (%s); usando goto direto", exc)

    # Fallback: goto direto
    try:
        page.goto(PAP_HISTORICO_URL, wait_until="domcontentloaded", timeout=30000 if rapido else 45000)
        page.wait_for_timeout(settle_goto)
    except Exception as exc:
        logger.warning("[HISTORICO PAP] goto histórico: %s", exc)


def _force_click(page, btn) -> None:
    try:
        btn.click(timeout=2000)
    except Exception:
        try:
            page.evaluate("el => el.click()", btn)
        except Exception:
            pass


PAGINAS_POR_JANELA = 2
ITENS_ALVO_JANELA = 300
ESPERA_429_PADRAO_S = 60
# Espaçamento mínimo entre /vendas (antes 4s). 2s reduz tempo sem martelar o gateway.
INTERVALO_MIN_VENDAS_S = 2.0
_ULTIMO_429 = {"t": 0.0}


def _pap_limitou_recentemente(segundos: int = 300) -> bool:
    return time.time() - _ULTIMO_429["t"] < segundos


def _dividir_periodo(ini: date, fim: date, partes: int) -> list[tuple[date, date]]:
    """Divide [ini, fim] em até `partes` janelas contíguas de dias inteiros."""
    dias = (fim - ini).days + 1
    partes = max(1, min(int(partes or 1), dias))
    tamanho = -(-dias // partes)
    janelas = []
    atual = ini
    while atual <= fim:
        fim_j = min(fim, atual + timedelta(days=tamanho - 1))
        janelas.append((atual, fim_j))
        atual = fim_j + timedelta(days=1)
    return janelas


def _chave_pack_vendas(url: str) -> tuple[str, str, int]:
    from urllib.parse import parse_qs, unquote, urlparse

    qs = parse_qs(urlparse(url or "").query)
    try:
        pg = int((qs.get("page") or ["1"])[0] or 1)
    except (TypeError, ValueError):
        pg = 1
    return (
        unquote((qs.get("dataInicio") or [""])[0])[:10],
        unquote((qs.get("dataFim") or [""])[0])[:10],
        pg,
    )


def _pack_no_periodo(url: str, data_inicio: date | None, data_fim: date | None) -> bool:
    if not data_inicio or not data_fim:
        return True
    ini, fim, _ = _chave_pack_vendas(url)
    return bool(ini and fim) and data_inicio.isoformat() <= ini <= fim <= data_fim.isoformat()


def _datas_url_correspondem(url: str, data_inicio: date | None, data_fim: date | None) -> bool:
    """True se dataInicio/dataFim da query batem com o período pedido (YYYY-MM-DD)."""
    if not url or not data_inicio or not data_fim:
        return True
    from urllib.parse import parse_qs, unquote, urlparse

    qs = parse_qs(urlparse(url).query)
    ini_raw = unquote((qs.get("dataInicio") or [""])[0])
    fim_raw = unquote((qs.get("dataFim") or [""])[0])
    if not ini_raw or not fim_raw:
        return False
    return ini_raw[:10] == data_inicio.isoformat() and fim_raw[:10] == data_fim.isoformat()


def _rotulo_tipo_ui(tipo_crm: str) -> str:
    t = (tipo_crm or "").strip().upper()
    if t in ("INTERESSE", "INTERESSE_SALVO"):
        return "Interesse"
    if t in ("PRE_VENDA", "PRE-VENDA", "PREVENDAS"):
        return "Pré-Venda"
    return "Venda"


def _tipo_api_para_spa(tipo_crm: str) -> str:
    """Valor de tipoVenda na API do histórico (o que a SPA manda ao escolher Tipo)."""
    t = (tipo_crm or "").strip().upper()
    if t in ("INTERESSE", "INTERESSE_SALVO"):
        # SPA usa INTERESSE_SALVO (não INTERESSE) ao filtrar Tipo=Interesse
        return "INTERESSE_SALVO"
    if t in ("PRE_VENDA", "PRE-VENDA", "PREVENDAS"):
        return "PRE_VENDA"
    return "VENDA"


def _status_lista_para_tipo_api(tipo_api: str):
    """Status primário enviado na API.

    Retornos:
      - str: forçar esse status
      - None: remover o parâmetro status
      - Ellipsis (...): preservar o que a SPA mandou

    Interesse: preservar status da SPA (MINHAS_PENDENCIAS) + statusSecundario.
    O que não pode faltar é tipoVenda=INTERESSE_SALVO; o dia a mais (hoje-15)
    fecha o gap 459→523.
    """
    t = (tipo_api or "").upper()
    if t == "VENDA":
        return STATUS_LISTA_PADRAO
    if t in ("INTERESSE", "INTERESSE_SALVO"):
        return ...
    return None


# Legado / atalho XHR JS. A coleta via Filtrar+route.fetch NÃO deve forjar isso:
# a SPA envia o statusSecundario correto (ex.: INTERESSE_SALVO).
STATUS_SECUNDARIO_INTERESSE = (
    "INTERESSE_SALVO,INTERESSE_ENCERRADO,INTERESSE_AUTOMATICO"
)

def _selecionar_tipo_filtro_spa(page, tipo_crm: str) -> bool:
    """
    No drawer Filtros, troca o react-select Tipo (Venda/Interesse/Pré-Venda).

    React-select só confirma opção no mousedown — click simples não marca.
    Evita varrer todos os <div> do drawer (isso selecionava a tela inteira).
    """
    if not page:
        return False
    alvo = _rotulo_tipo_ui(tipo_crm)
    logger.info("[HISTORICO PAP] Selecionando Tipo=%s no drawer...", alvo)

    # 1) Abre o 1º react-select do drawer (campo Tipo)
    aberto = page.evaluate(
        """() => {
            const root = document.querySelector('.MuiDrawer-paper, .MuiDrawer-root, .ant-drawer-open')
                || document;
            const inputs = [...root.querySelectorAll('input[id^="react-select-"]')];
            if (!inputs.length) return { ok: false, reason: 'sem react-select' };
            const inp = inputs[0];
            const control = inp.closest('[class*="control"]') || inp.parentElement;
            if (control) control.click();
            inp.focus();
            inp.click();
            return { ok: true, id: inp.id || '', value: inp.value || '' };
        }"""
    )
    logger.info("[HISTORICO PAP] Abrir select Tipo: %s", aberto)
    page.wait_for_timeout(280)

    # 2) Marca a opção via mousedown (react-select) — só nós de option
    sel = None
    for tentativa in range(4):
        sel = page.evaluate(
            """(alvo) => {
                const norm = (s) => (s || '').trim().toLowerCase()
                    .normalize('NFD').replace(/[\\u0300-\\u036f]/g, '');
                const want = norm(alvo);
                const opts = [
                    ...document.querySelectorAll('[id*="-option-"]'),
                    ...document.querySelectorAll('[class*="-option"]'),
                    ...document.querySelectorAll('[role="option"]'),
                    ...document.querySelectorAll('.MuiMenuItem-root, .MuiAutocomplete-option'),
                ];
                const seen = new Set();
                const candidates = [];
                for (const el of opts) {
                    const t = (el.innerText || el.textContent || '').trim();
                    if (!t || t.length > 40) continue;
                    const key = t + '|' + (el.id || '');
                    if (seen.has(key)) continue;
                    seen.add(key);
                    candidates.push(t);
                    // Apenas igualdade exata — "Venda" não pode casar "Pré-Venda".
                    if (norm(t) === want) {
                        el.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true, cancelable: true }));
                        el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                        el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
                        el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
                        return { ok: true, text: t, id: el.id || '', candidates: candidates.slice(0, 12) };
                    }
                }
                return { ok: false, candidates: candidates.slice(0, 20) };
            }""",
            alvo,
        )
        logger.info("[HISTORICO PAP] Opção Tipo tentativa %s: %s", tentativa + 1, sel)
        if sel and sel.get("ok"):
            page.wait_for_timeout(250)
            break
        # Digita no input e tenta clicar a opção exata (sem Enter cego).
        try:
            page.evaluate(
                """(txt) => {
                    const root = document.querySelector('.MuiDrawer-paper, .MuiDrawer-root') || document;
                    const inp = root.querySelector('input[id^="react-select-"]');
                    if (!inp) return false;
                    inp.focus();
                    const setter = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value'
                    ).set;
                    setter.call(inp, txt);
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                    return true;
                }""",
                alvo,
            )
            page.wait_for_timeout(280)
        except Exception:
            pass
        page.wait_for_timeout(180)

    # 3) Confirma valor exato no control (não aceita "Pré-Venda" quando pediu "Venda")
    conf = page.evaluate(
        """(alvo) => {
            const root = document.querySelector('.MuiDrawer-paper, .MuiDrawer-root') || document;
            const single = root.querySelector('[class*="singleValue"]');
            const blob = ((single && single.innerText) || '').trim();
            const norm = (s) => (s || '').toLowerCase()
                .normalize('NFD').replace(/[\\u0300-\\u036f]/g, '');
            const nBlob = norm(blob);
            const nWant = norm(alvo);
            return {
                temAlvo: nBlob === nWant,
                trecho: blob.slice(0, 80),
            };
        }""",
        alvo,
    )
    ok = bool(sel and sel.get("ok")) or bool(conf and conf.get("temAlvo"))
    logger.info("[HISTORICO PAP] Tipo após seleção ok=%s conf=%s", ok, conf)
    return ok


def _rewritar_url_vendas_periodo(
    url: str,
    data_inicio: date,
    data_fim: date,
    *,
    limit: int = 200,
    tipo_api: str | None = None,
    status: str | None = ...,
    page: int | None = None,
) -> str:
    """Troca dataInicio/dataFim/limit; opcionalmente tipoVenda, status e page."""
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if page is not None:
        pairs = [(k, v) for k, v in pairs if k.lower() != "page"] + [("page", str(page))]
    out: list[tuple[str, str]] = []
    seen_limit = False
    seen_tipo = False
    seen_status = False
    seen_status_sec = False
    tipo_alvo = (_tipo_api_para_spa(tipo_api) if tipo_api else None)
    # Interesse: força tipoVenda=INTERESSE_SALVO; preserva status/statusSecundario/
    # segmento da SPA. Datas/limit vêm do pedido (hoje-15 → hoje = ~523 na UI).
    interesse = tipo_alvo in ("INTERESSE_SALVO", "INTERESSE")
    # status=... sentinel: manter; None: remover; str: setar
    status_mode = ... if interesse else status

    for k, v in pairs:
        lk = k.lower()
        if lk == "datainicio":
            out.append((k, _iso_inicio(data_inicio)))
        elif lk == "datafim":
            out.append((k, _iso_fim(data_fim)))
        elif lk == "limit":
            out.append((k, str(limit)))
            seen_limit = True
        elif lk == "tipovenda":
            if interesse:
                out.append((k, "INTERESSE_SALVO"))
                seen_tipo = True
            elif tipo_alvo:
                out.append((k, tipo_alvo))
                seen_tipo = True
            else:
                out.append((k, v))
                seen_tipo = True
        elif lk == "status":
            if status_mode is ...:
                out.append((k, v))
                seen_status = True
            elif status_mode is None:
                seen_status = True
            else:
                out.append((k, str(status_mode)))
                seen_status = True
        elif lk == "statussecundario":
            out.append((k, v))
            seen_status_sec = True
        else:
            out.append((k, v))
    if not seen_limit:
        out.append(("limit", str(limit)))
    if interesse and not seen_tipo:
        out.append(("tipoVenda", "INTERESSE_SALVO"))
    elif tipo_alvo and not interesse and not seen_tipo:
        out.append(("tipoVenda", tipo_alvo))
    if interesse and not seen_status_sec:
        out.append(("statusSecundario", STATUS_SECUNDARIO_INTERESSE))
    if status_mode is not ... and status_mode is not None and not seen_status:
        out.append(("status", str(status_mode)))
    # Só remove PDV/localidade residual; segmento da SPA fica.
    if tipo_alvo:
        drop = {"pdv", "uf", "estado", "municipio", "cidade"}
        out = [(k, v) for k, v in out if k.lower() not in drop]
    return urlunparse(parsed._replace(query=urlencode(out)))
def _authorization_de_request(request) -> str:
    try:
        auth = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    except Exception:
        return ""
    auth = (auth or "").strip()
    return auth if auth and "eyJ" in auth else ""


def _coletar_via_auth_capturado(
    page,
    *,
    authorization: str,
    data_inicio: date,
    data_fim: date,
    tipo_api: str = "VENDA",
    limit: int = 200,
) -> list[dict]:
    """
    Reconsulta /vendas com o Authorization EXATO da SPA (JWT + hash anti-replay).

    Não regenera o hash: forjar Authorization novo causa 401 jwt malformed.
    """
    auth = (authorization or "").strip()
    if auth.lower().startswith("bearer "):
        auth = auth[7:].strip()
    if not auth or not page:
        return []

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://pap.niointernet.com.br",
        "Referer": "https://pap.niointernet.com.br/administrativo/historico",
        "Authorization": auth,
    }
    data_ini = _iso_inicio(data_inicio)
    data_fim_s = _iso_fim(data_fim)
    packs: list[dict] = []
    total = None
    for page_n in range(1, 51):
        url = montar_url_vendas(
            data_inicio=data_ini,
            data_fim=data_fim_s,
            pdv="",
            tipo_api=tipo_api,
            page=page_n,
            limit=limit,
            status=STATUS_LISTA_PADRAO if tipo_api == "VENDA" else None,
        )
        try:
            resp = page.context.request.get(url, headers=headers, timeout=45000)
            status = resp.status
            try:
                body = resp.json()
            except Exception:
                body = None
            if body is not None and _meta_processamento_assincrono(body) is not None:
                logger.info(
                    "[HISTORICO PAP] Reconsulta page=%s HTTP %s assíncrono — polling…",
                    page_n,
                    status,
                )
                body = _resolver_body_vendas_se_assincrono(
                    page, body, auth_ou_headers=headers, timeout_s=120.0
                )
                if body is None:
                    logger.warning(
                        "[HISTORICO PAP] Reconsulta page=%s: timeout processamentoAssincrono",
                        page_n,
                    )
                    break
                status = 200
            if status < 200 or status >= 300 or body is None:
                preview = ""
                try:
                    preview = (resp.text() or "")[:160]
                except Exception:
                    pass
                logger.warning(
                    "[HISTORICO PAP] Reconsulta período via auth SPA falhou page=%s HTTP %s — %s",
                    page_n,
                    status,
                    preview.replace("\n", " "),
                )
                break
            packs.append({"url": url, "status": status, "json": body})
            lista, total_api = extrair_lista_api(body)
            if total is None:
                total = total_api
            n = len(lista or [])
            logger.info(
                "[HISTORICO PAP] Reconsulta auth SPA page=%s: +%d itens (total=%s) período=%s→%s",
                page_n,
                n,
                total,
                data_inicio,
                data_fim,
            )
            if not lista:
                break
            if total is not None and page_n * limit >= int(total):
                break
            if n < limit:
                break
            time.sleep(0.35)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] Reconsulta auth SPA erro: %s", exc)
            break
    return packs


def _escolher_dia_calendario_ant(page, dia: date) -> bool:
    """Clica o dia no dropdown Ant Design aberto (title=YYYY-MM-DD)."""
    titulo = dia.isoformat()
    seletores = [
        f'.ant-picker-dropdown:not(.ant-picker-dropdown-hidden) td[title="{titulo}"] .ant-picker-cell-inner',
        f'.ant-picker-dropdown:not(.ant-picker-dropdown-hidden) td[title="{titulo}"]',
        f'.ant-picker-dropdown td[title="{titulo}"] .ant-picker-cell-inner',
        f'td[title="{titulo}"] .ant-picker-cell-inner',
    ]
    for sel in seletores:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            loc.click(timeout=2500, force=True)
            page.wait_for_timeout(350)
            return True
        except Exception:
            continue
    # Fallback: clica o número do dia na célula visível do mês
    try:
        day_txt = str(dia.day)
        loc = page.locator(
            ".ant-picker-dropdown:not(.ant-picker-dropdown-hidden) "
            ".ant-picker-cell-in-view:not(.ant-picker-cell-disabled) "
            f".ant-picker-cell-inner:text-is('{day_txt}')"
        ).first
        if loc.count():
            loc.click(timeout=2500, force=True)
            page.wait_for_timeout(350)
            return True
    except Exception:
        pass
    return False


def _interagir_range_picker_ant(page, data_inicio: date, data_fim: date) -> bool:
    """
    Interação real no RangePicker Ant Design.

    O botão Filtrar só habilita depois de mexer nas datas pela UI (calendário),
    não basta setar value via JS.
    """
    if not page:
        return False

    # Garante "movimentação": se ini==fim==hoje, escolhe ontem e depois hoje no fim
    # para o React registrar change (mesmo período efetivo pode ser hoje→hoje).
    pick_ini = data_inicio
    pick_fim = data_fim
    if data_inicio == data_fim:
        # Abre De, escolhe a data; abre Até, escolhe de novo (segundo clique no range)
        pass

    pickers = page.locator(
        ".ant-drawer-open .ant-picker, .ant-drawer-open .ant-picker-range, "
        ".ant-picker-range, .ant-picker"
    )
    inputs = page.locator(
        ".ant-drawer-open .ant-picker-input input, "
        ".ant-picker-input input, "
        "input[placeholder*='De' i], input[placeholder*='Até' i], "
        "input[placeholder*='Data' i]"
    )

    # 1) Clica no primeiro input (De)
    try:
        if inputs.count() > 0:
            inputs.nth(0).click(timeout=3000, force=True)
        elif pickers.count() > 0:
            pickers.first.click(timeout=3000, force=True)
        else:
            logger.warning("[HISTORICO PAP] Nenhum ant-picker encontrado para datas.")
            return False
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Falha ao abrir picker De: %s", exc)
        return False

    page.wait_for_timeout(500)
    try:
        page.wait_for_selector(
            ".ant-picker-dropdown:not(.ant-picker-dropdown-hidden), .ant-picker-panel",
            timeout=5000,
        )
    except Exception:
        logger.warning("[HISTORICO PAP] Dropdown do calendário não abriu (De).")

    ok_ini = _escolher_dia_calendario_ant(page, pick_ini)
    logger.info("[HISTORICO PAP] Calendário De %s → %s", pick_ini, ok_ini)
    page.wait_for_timeout(400)

    # 2) Segundo clique (Até) — range picker costuma abrir o 2º painel sozinho
    try:
        if inputs.count() > 1:
            inputs.nth(1).click(timeout=2500, force=True)
            page.wait_for_timeout(400)
    except Exception:
        pass

    ok_fim = _escolher_dia_calendario_ant(page, pick_fim)
    logger.info("[HISTORICO PAP] Calendário Até %s → %s", pick_fim, ok_fim)
    page.wait_for_timeout(400)

    # Fecha só o popup do calendário (nunca Escape — em MUI fecha o drawer)
    try:
        page.keyboard.press("Enter")
        page.wait_for_timeout(200)
    except Exception:
        pass
    _fechar_apenas_calendario(page)

    return bool(ok_ini or ok_fim)


def _aguardar_filtrar_habilitado(page, timeout_ms: int = 10000) -> bool:
    """Espera button.btn-filters-new / Filtrar ficar habilitado no drawer MUI."""
    fim = time.time() + (timeout_ms / 1000.0)
    while time.time() < fim:
        try:
            enabled = page.evaluate(
                """() => {
                    const root = document.querySelector('.MuiDrawer-root, .ant-drawer-open, [role="dialog"]') || document;
                    const candidates = [
                        ...root.querySelectorAll('button.btn-filters-new'),
                        ...root.querySelectorAll('button'),
                    ];
                    for (const b of candidates) {
                        const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                        if (t === 'filtros' || t === 'filtro') continue;
                        const isFiltrar = b.classList.contains('btn-filters-new')
                            || t === 'filtrar' || t.includes('filtrar');
                        if (!isFiltrar) continue;
                        const disabled = b.disabled
                            || b.getAttribute('disabled') != null
                            || b.classList.contains('Mui-disabled')
                            || b.classList.contains('ant-btn-disabled')
                            || b.getAttribute('aria-disabled') === 'true';
                        if (!disabled) return true;
                    }
                    return false;
                }"""
            )
            if enabled:
                logger.info("[HISTORICO PAP] Botão Filtrar habilitado.")
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
    logger.warning("[HISTORICO PAP] Filtrar continuou desabilitado após mexer nas datas.")
    return False


def _clicar_dia_calendario_aberto(page, dia: date) -> bool:
    """Clica o dia no popup de calendário aberto (MUI Pickers ou Ant Design)."""
    day_num = str(dia.day)
    titulo = dia.isoformat()  # YYYY-MM-DD
    # Títulos/labels comuns em pt-BR
    seletores = [
        # Ant Design
        f'.ant-picker-dropdown:not(.ant-picker-dropdown-hidden) td[title="{titulo}"] .ant-picker-cell-inner',
        f'.ant-picker-dropdown:not(.ant-picker-dropdown-hidden) .ant-picker-cell-in-view:not(.ant-picker-cell-disabled) .ant-picker-cell-inner:text-is("{day_num}")',
        f'.ant-picker-cell-in-view:not(.ant-picker-cell-disabled) .ant-picker-cell-inner:text-is("{day_num}")',
        # Material-UI Pickers (popover)
        f'.MuiPopover-root button.MuiPickersDay-day:not(.MuiPickersDay-dayDisabled):text-is("{day_num}")',
        f'.MuiPopover-root button.MuiPickersDay-root:not(.Mui-disabled):text-is("{day_num}")',
        f'.MuiPickersBasePicker-container button.MuiPickersDay-day:not(.MuiPickersDay-dayDisabled):text-is("{day_num}")',
        f'.MuiPickersPopper-root button:text-is("{day_num}")',
        f'[role="presentation"] button.MuiPickersDay-day:text-is("{day_num}")',
        f'[role="dialog"] button.MuiPickersDay-day:text-is("{day_num}")',
    ]
    for sel in seletores:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            loc.click(timeout=2500, force=True)
            page.wait_for_timeout(400)
            logger.info("[HISTORICO PAP] Dia %s clicado via %s", day_num, sel[:80])
            return True
        except Exception:
            continue

    # Fallback JS: botão/célula com texto exato do dia no popup visível
    try:
        ok = page.evaluate(
            """(dayNum) => {
                const roots = [
                    ...document.querySelectorAll(
                        '.ant-picker-dropdown:not(.ant-picker-dropdown-hidden), .MuiPopover-root, .MuiPickersPopper-root'
                    ),
                ];
                const scope = roots.length ? roots : [];
                for (const root of scope) {
                    const nodes = [
                        ...root.querySelectorAll(
                            'button, .ant-picker-cell-inner, td, [role="gridcell"]'
                        ),
                    ];
                    for (const el of nodes) {
                        const t = (el.innerText || el.textContent || '').trim();
                        if (t !== String(dayNum)) continue;
                        const disabled = el.disabled
                            || el.classList.contains('Mui-disabled')
                            || el.classList.contains('MuiPickersDay-dayDisabled')
                            || el.classList.contains('ant-picker-cell-disabled')
                            || (el.closest && el.closest('.ant-picker-cell-disabled'));
                        if (disabled) continue;
                        // Evita cabeçalho "4ª" etc — só dígitos
                        if (!/^\\d{1,2}$/.test(t)) continue;
                        el.click();
                        return true;
                    }
                }
                return false;
            }""",
            day_num,
        )
        if ok:
            logger.info("[HISTORICO PAP] Dia %s clicado via JS no calendário.", day_num)
            page.wait_for_timeout(400)
            return True
    except Exception as exc:
        logger.debug("[HISTORICO PAP] clique dia JS: %s", exc)
    return False


def _navegar_mes_calendario_se_preciso(page, alvo: date) -> None:
    """Se o calendário aberto estiver em outro mês, tenta ir até o mês alvo (poucos cliques)."""
    try:
        # Até 14 cliques de "mês anterior/próximo" — suficiente para +/- 1 ano
        for _ in range(14):
            info = page.evaluate(
                """() => {
                    const root = document.querySelector(
                        '.ant-picker-dropdown:not(.ant-picker-dropdown-hidden), .MuiPopover-root, .MuiPickersPopper-root'
                    ) || document;
                    const header = root.querySelector(
                        '.ant-picker-header-view, .MuiPickersCalendarHeader-switchHeader, .MuiPickersCalendarHeader-label, .MuiPickersCalendarHeader-transitionContainer'
                    );
                    return (header && (header.innerText || header.textContent) || '').trim();
                }"""
            )
            txt = (info or "").lower()
            # Se já menciona o mês/ano alvo, ok
            meses = {
                1: "jan", 2: "fev", 3: "mar", 4: "abr", 5: "mai", 6: "jun",
                7: "jul", 8: "ago", 9: "set", 10: "out", 11: "nov", 12: "dez",
            }
            alvo_m = meses.get(alvo.month, "")
            if alvo_m and alvo_m in txt and str(alvo.year) in txt:
                return
            # Heurística: se header tem mês posterior, volta; senão avança
            next_btn = page.locator(
                ".ant-picker-header-next-btn, .MuiPickersCalendarHeader-iconButton:last-of-type, "
                "button[aria-label*='next' i], button[aria-label*='próximo' i]"
            ).first
            prev_btn = page.locator(
                ".ant-picker-header-prev-btn, .MuiPickersCalendarHeader-iconButton:first-of-type, "
                "button[aria-label*='previous' i], button[aria-label*='anterior' i]"
            ).first
            # Preferir próximo se o ano/mês parece anterior
            try:
                if str(alvo.year) in txt and alvo_m and alvo_m not in txt:
                    # mês errado no mesmo ano — tenta next
                    if next_btn.count():
                        next_btn.click(timeout=1000, force=True)
                        page.wait_for_timeout(250)
                        continue
                if next_btn.count():
                    next_btn.click(timeout=1000, force=True)
                    page.wait_for_timeout(250)
                elif prev_btn.count():
                    prev_btn.click(timeout=1000, force=True)
                    page.wait_for_timeout(250)
                else:
                    return
            except Exception:
                return
    except Exception:
        return


_SELETOR_INPUTS_DATA_DRAWER = (
    ".MuiDrawer-root .MuiInputBase-adornedEnd input.MuiInputBase-input, "
    ".MuiDrawer-root input.MuiOutlinedInput-inputAdornedEnd, "
    ".drawer .MuiInputBase-adornedEnd input, "
    ".ant-drawer-open .ant-picker-input input"
)


def _digitar_datas_drawer(page, data_inicio: date, data_fim: date) -> bool:
    """
    Preenche De/Até digitando dd/mm/aaaa direto no input, sem depender do popup
    do calendário. Input somente leitura recebe o valor pelo setter nativo +
    eventos input/change (é o que o onChange do React escuta).
    """
    if not page:
        return False
    try:
        loc = page.locator(_SELETOR_INPUTS_DATA_DRAWER)
        n = loc.count()
        if n < 1:
            return False
        alvos = [(0, data_inicio)] + ([(1, data_fim)] if n > 1 else [])
        tudo_ok = True
        for idx, dia in alvos:
            txt = dia.strftime("%d/%m/%Y")
            digitos = re.sub(r"\D", "", txt)
            item = loc.nth(idx)
            try:
                readonly = bool(item.evaluate("(el) => el.readOnly || el.hasAttribute('readonly')"))
            except Exception:
                readonly = False

            # Sempre via setter nativo — evita Control+A na página (selecionava a tela inteira).
            valor = ""
            try:
                valor = item.evaluate(
                    """(el, v) => {
                        el.focus();
                        const setter = Object.getOwnPropertyDescriptor(
                            HTMLInputElement.prototype, 'value'
                        ).set;
                        setter.call(el, v);
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return el.value;
                    }""",
                    txt,
                ) or ""
            except Exception as exc:
                logger.debug("[HISTORICO PAP] setter nativo data idx=%s: %s", idx, exc)

            if not readonly and re.sub(r"\D", "", valor) != digitos:
                try:
                    item.click(timeout=2000)
                    item.fill("")
                    item.type(txt, delay=25)
                    page.wait_for_timeout(150)
                    valor = item.input_value(timeout=1200) or ""
                except Exception as exc:
                    logger.debug("[HISTORICO PAP] digitar data idx=%s: %s", idx, exc)

            try:
                item.evaluate("(el) => el.blur()")
            except Exception:
                pass
            _fechar_apenas_calendario(page)

            ok = re.sub(r"\D", "", valor) == digitos
            logger.info(
                "[HISTORICO PAP] Data digitada idx=%s alvo=%s valor=%r readonly=%s ok=%s",
                idx,
                txt,
                valor,
                readonly,
                ok,
            )
            tudo_ok = tudo_ok and ok
        return tudo_ok
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Digitação De/Até falhou: %s", exc)
        return False


def _diagnosticar_drawer_filtros(page) -> None:
    """Loga inputs do drawer, overlays que surgem ao clicar na data e salva print/HTML."""
    if not page:
        return
    try:
        info = page.evaluate(
            """() => {
                const paper = document.querySelector(
                    '.MuiDrawer-paper, .MuiDrawer-root .MuiPaper-root, .ant-drawer-open .ant-drawer-content'
                );
                const scope = paper || document;
                const inputs = [...scope.querySelectorAll('input')].map((i) => ({
                    type: i.type || '',
                    ro: !!(i.readOnly || i.hasAttribute('readonly')),
                    val: i.value || '',
                    ph: i.placeholder || '',
                    name: i.name || '',
                    id: i.id || '',
                    cls: (i.className || '').toString().slice(0, 80),
                    pai: ((i.parentElement && i.parentElement.className) || '').toString().slice(0, 80),
                }));
                const botoes = [...scope.querySelectorAll('button')].map((b) => ({
                    t: (b.innerText || b.getAttribute('aria-label') || '').trim().slice(0, 30),
                    dis: !!(b.disabled || b.classList.contains('Mui-disabled')),
                    cls: (b.className || '').toString().slice(0, 60),
                }));
                return {
                    temPaper: !!paper,
                    inputs,
                    botoes,
                    html: (paper ? paper.outerHTML : '').slice(0, 4000),
                };
            }"""
        )
        logger.warning("[HISTORICO PAP][DIAG] Inputs do drawer: %s", info.get("inputs"))
        logger.warning("[HISTORICO PAP][DIAG] Botões do drawer: %s", info.get("botoes"))
        logger.warning("[HISTORICO PAP][DIAG] HTML drawer (4k): %s", info.get("html"))
    except Exception as exc:
        logger.warning("[HISTORICO PAP][DIAG] leitura do drawer falhou: %s", exc)

    js_overlays = """() => [...document.body.children]
        .filter((e) => e.offsetParent !== null || getComputedStyle(e).position === 'fixed')
        .map((e) => (e.tagName + '.' + (e.className || '').toString().trim().replace(/\\s+/g, '.')).slice(0, 120))"""
    try:
        antes = set(page.evaluate(js_overlays) or [])
        loc = page.locator(_SELETOR_INPUTS_DATA_DRAWER)
        if loc.count():
            loc.first.click(timeout=2500, force=True)
            page.wait_for_timeout(900)
            depois = page.evaluate(js_overlays) or []
            novos = [x for x in depois if x not in antes]
            logger.warning("[HISTORICO PAP][DIAG] Overlays novos ao clicar na data De: %s", novos)
            _fechar_apenas_calendario(page)
    except Exception as exc:
        logger.warning("[HISTORICO PAP][DIAG] teste de clique na data falhou: %s", exc)

    try:
        base = getattr(settings, "MEDIA_ROOT", "") or "/tmp"
        pasta = os.path.join(str(base), "historico_pap_debug")
        os.makedirs(pasta, exist_ok=True)
        carimbo = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        png = os.path.join(pasta, f"drawer_{carimbo}.png")
        html = os.path.join(pasta, f"drawer_{carimbo}.html")
        page.screenshot(path=png, full_page=True)
        with open(html, "w", encoding="utf-8") as fh:
            fh.write(page.content())
        logger.warning("[HISTORICO PAP][DIAG] Print/HTML salvos: %s | %s", png, html)
    except Exception as exc:
        logger.warning("[HISTORICO PAP][DIAG] salvar print/HTML falhou: %s", exc)


def _interagir_datas_mui_drawer(page, data_inicio: date, data_fim: date) -> bool:
    """
    Abre o calendário (MUI/Ant) nos campos De/Até e CLICA o dia escolhido.

    Só abrir o calendário NÃO habilita Filtrar — é preciso clicar a célula do dia.
    """
    if not page:
        return False

    try:
        loc = page.locator(_SELETOR_INPUTS_DATA_DRAWER)
        n = loc.count()
        logger.info("[HISTORICO PAP] Campos data no drawer: %d (periodo %s→%s)", n, data_inicio, data_fim)
        if n < 1:
            return False

        def _abrir_e_escolher(idx: int, dia: date) -> bool:
            item = loc.nth(idx)
            # Fecha só o calendário anterior (NUNCA Escape — fecha o drawer MUI)
            _fechar_apenas_calendario(page)

            opened = False
            # 1) Clique JS no input
            try:
                handle = item.element_handle()
                if handle:
                    page.evaluate("(el) => el.focus(); el.click();", handle)
                    opened = True
                    page.wait_for_timeout(450)
            except Exception:
                opened = False

            # 2) Playwright click no input (sem force primeiro)
            if not opened:
                try:
                    item.click(timeout=2500)
                    opened = True
                    page.wait_for_timeout(450)
                except Exception:
                    try:
                        item.click(timeout=2000, force=True)
                        opened = True
                        page.wait_for_timeout(450)
                    except Exception:
                        opened = False

            # 3) Ícone do calendário
            if not opened:
                try:
                    adorn = page.locator(
                        ".MuiDrawer-root .MuiInputBase-adornedEnd"
                    ).nth(idx).locator("button").first
                    adorn.click(timeout=2500)
                    opened = True
                    page.wait_for_timeout(450)
                except Exception as exc:
                    logger.warning(
                        "[HISTORICO PAP] Não abriu calendário idx=%s: %s", idx, exc
                    )
                    return False

            try:
                page.wait_for_selector(
                    ".MuiPopover-root, .MuiPickersPopper-root, "
                    ".ant-picker-dropdown:not(.ant-picker-dropdown-hidden), "
                    "button.MuiPickersDay-day, button.MuiPickersDay-root",
                    timeout=5000,
                )
            except Exception:
                logger.warning("[HISTORICO PAP] Popup calendário não apareceu (idx=%s).", idx)

            _navegar_mes_calendario_se_preciso(page, dia)
            ok = _clicar_dia_calendario_aberto(page, dia)
            if not ok:
                try:
                    page.locator(
                        f".MuiPopover-root button:text-is('{dia.day}'), "
                        f".MuiPickersPopper-root button:text-is('{dia.day}')"
                    ).first.click(timeout=2000)
                    ok = True
                    page.wait_for_timeout(350)
                except Exception:
                    ok = False
            logger.info("[HISTORICO PAP] Calendário idx=%s dia=%s ok=%s", idx, dia, ok)
            page.wait_for_timeout(300)
            _fechar_apenas_calendario(page)
            return ok

        ok_de = _abrir_e_escolher(0, data_inicio)
        ok_ate = True
        if n > 1:
            ok_ate = _abrir_e_escolher(1, data_fim)
        else:
            ok_ate = _clicar_dia_calendario_aberto(page, data_fim) or ok_de

        _fechar_apenas_calendario(page)
        return bool(ok_de and ok_ate)
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Interação calendário De/Até falhou: %s", exc)
        return False


def _preencher_datas_filtro_spa(page, data_inicio: date | None = None, data_fim: date | None = None) -> None:
    """Mexer nas datas pela UI (MUI primeiro; Ant fallback) para habilitar Filtrar."""
    if not page:
        return
    ini = data_inicio or timezone.localdate()
    fim = data_fim or timezone.localdate()

    ok = _digitar_datas_drawer(page, ini, fim) and _aguardar_filtrar_habilitado(page, timeout_ms=2500)
    if not ok:
        ok = _interagir_datas_mui_drawer(page, ini, fim)
    if not ok:
        ok = _interagir_range_picker_ant(page, ini, fim)
    logger.info("[HISTORICO PAP] Interação datas %s→%s ok=%s", ini, fim, ok)


class SessaoPapExpirada(Exception):
    """A SPA redirecionou para o login (Microsoft/V.tal): sessão do PAP caiu no meio da busca."""


def _garantir_pagina_no_pap(page) -> None:
    try:
        url = (page.url or "").lower() if page else ""
    except Exception:
        return
    if "login.microsoftonline.com" in url or "login.microsoft.com" in url or "login.vtal.com" in url:
        raise SessaoPapExpirada(url[:120])


def _contar_itens_e_total_packs(packs: list[dict]) -> tuple[int, int | None]:
    """Soma itens únicos por pacote e o maior total_api reportado."""
    from crm_app.historico_pap import extrair_lista_api

    n = 0
    total: int | None = None
    for pack in packs or []:
        lista, tot = extrair_lista_api(pack.get("json"))
        n += len(lista or [])
        if tot is not None:
            try:
                ti = int(tot)
            except (TypeError, ValueError):
                continue
            if total is None or ti > total:
                total = ti
    return n, total


PAP_API_BASE = "https://pap-api.niointernet.com.br"
_STATUS_PROC_PRONTO = frozenset({
    "CONCLUIDO", "CONCLUIDA", "DONE", "FINISHED", "COMPLETED", "SUCESSO", "SUCCESS", "OK", "READY",
})
_STATUS_PROC_PENDENTE = frozenset({
    "PENDENTE", "PROCESSANDO", "PENDING", "PROCESSING", "EM_PROCESSAMENTO", "IN_PROGRESS", "QUEUED",
})
_STATUS_PROC_ERRO = frozenset({"ERRO", "ERROR", "FAILED", "FALHA", "CANCELADO", "CANCELLED"})


def _absolutizar_url_pap_api(url_ou_path: str) -> str:
    u = (url_ou_path or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    return f"{PAP_API_BASE}/{u.lstrip('/')}"


def _meta_processamento_assincrono(body: Any) -> dict | None:
    """Extrai ticket HTTP 202 do PAP (`processamentoAssincrono`)."""
    if not isinstance(body, dict):
        return None
    pa = body.get("processamentoAssincrono") or body.get("processamento_assincrono")
    if not isinstance(pa, dict):
        return None
    if pa.get("urlStatus") or pa.get("url") or pa.get("id"):
        return pa
    return None


def _desembrulhar_resultado_processamento(body: Any) -> Any:
    if not isinstance(body, dict):
        return body
    for key in ("resultado", "result", "response", "conteudo", "payload"):
        inner = body.get(key)
        if isinstance(inner, list):
            return {"data": {"vendas": inner, "total": len(inner)}}
        if isinstance(inner, dict):
            lista, tot = extrair_lista_api(inner)
            if lista or tot or any(k in inner for k in ("data", "vendas", "pedidos", "content", "items", "total")):
                return inner
    data = body.get("data")
    if isinstance(data, dict) and _meta_processamento_assincrono(data) is None:
        lista, tot = extrair_lista_api(data)
        if lista or tot or any(k in data for k in ("vendas", "pedidos", "content", "items", "total")):
            return data
    return body


def _status_texto_processamento(body: Any, meta: dict | None = None) -> str:
    candidatos: list[Any] = []
    if isinstance(meta, dict):
        candidatos.extend([meta.get("status"), meta.get("situacao"), meta.get("state")])
    if isinstance(body, dict):
        candidatos.extend([body.get("status"), body.get("situacao"), body.get("state")])
    for raw in candidatos:
        s = str(raw or "").strip().upper()
        if s:
            return s
    return ""


def _resposta_processamento_pronta(body: Any) -> tuple[bool, Any]:
    """
    Decide se o poll de /processamento já devolveu o payload de /vendas.

    Retorna (pronto, corpo_para_coleta). Se ainda pendente: (False, None).
    """
    if body is None:
        return False, None
    if isinstance(body, list):
        return True, body
    if not isinstance(body, dict):
        return False, None

    meta = _meta_processamento_assincrono(body)
    st = _status_texto_processamento(body, meta)
    if st in _STATUS_PROC_ERRO:
        return True, body
    if st in _STATUS_PROC_PENDENTE:
        return False, None

    lista, tot = extrair_lista_api(body)
    if lista or (
        meta is None
        and any(k in body for k in ("data", "vendas", "pedidos", "content", "items", "total", "totalElements"))
    ):
        return True, body

    if st in _STATUS_PROC_PRONTO:
        return True, _desembrulhar_resultado_processamento(body)

    if meta is not None and not lista:
        # Ainda é só o ticket (ou poll devolveu o mesmo envelope).
        return False, None

    unwrapped = _desembrulhar_resultado_processamento(body)
    if unwrapped is not body:
        return _resposta_processamento_pronta(unwrapped)

    return False, None


def _timeout_processamento_s(meta: dict, default_s: float = 120.0) -> float:
    """Usa expiresIn do ticket quando houver (segundos ou ms)."""
    raw = meta.get("expiresIn") if isinstance(meta, dict) else None
    try:
        exp = float(raw)
    except (TypeError, ValueError):
        return default_s
    if exp <= 0:
        return default_s
    # Valores grandes (>1000) costumam ser milissegundos.
    segundos = exp / 1000.0 if exp > 1000 else exp
    return min(max(segundos, 5.0), max(default_s, 180.0))


def _aguardar_resultado_processamento_assincrono(
    *,
    request_get,
    body_inicial: Any,
    headers: dict | None = None,
    timeout_s: float = 120.0,
) -> Any | None:
    """
    Faz poll em urlStatus até o PAP devolver a lista de vendas.

    `request_get(url, headers) -> (status_http, body_json|None)`.
    """
    meta = _meta_processamento_assincrono(body_inicial)
    if not meta:
        return body_inicial

    path = meta.get("urlStatus") or meta.get("url") or ""
    if not path and meta.get("id"):
        path = f"api/portal/processamento/{meta.get('id')}"
    url = _absolutizar_url_pap_api(str(path))
    if not url:
        logger.warning("[HISTORICO PAP] processamentoAssincrono sem urlStatus/id.")
        return None

    try:
        pooling_ms = int(meta.get("pooling") or meta.get("polling") or 1000)
    except (TypeError, ValueError):
        pooling_ms = 1000
    pooling_ms = min(max(pooling_ms, 400), 5000)
    limite_s = _timeout_processamento_s(meta, default_s=timeout_s)
    hdrs = dict(headers or {})
    t0 = time.time()
    logger.info(
        "[HISTORICO PAP] Poll processamentoAssincrono id=%s pooling=%sms timeout=%.0fs → %s",
        meta.get("id") or "—",
        pooling_ms,
        limite_s,
        url[:220],
    )

    ultimo_preview = ""
    while time.time() - t0 < limite_s:
        try:
            status, body = request_get(url, hdrs)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] Poll processamento falhou: %s", exc)
            time.sleep(pooling_ms / 1000.0)
            continue

        pronto, payload = _resposta_processamento_pronta(body)
        if pronto:
            lista, tot = extrair_lista_api(payload)
            logger.info(
                "[HISTORICO PAP] Processamento pronto em %.1fs (HTTP %s, itens=%s total=%s)",
                time.time() - t0,
                status,
                len(lista or []),
                tot,
            )
            return payload

        preview = ""
        try:
            preview = str(body)[:160] if body is not None else f"HTTP {status}"
        except Exception:
            preview = f"HTTP {status}"
        if preview != ultimo_preview:
            logger.info(
                "[HISTORICO PAP] Processamento pendente (%.0fs): HTTP %s preview=%s",
                time.time() - t0,
                status,
                preview.replace("\n", " "),
            )
            ultimo_preview = preview
        time.sleep(pooling_ms / 1000.0)

    logger.warning(
        "[HISTORICO PAP] Timeout (%.0fs) aguardando processamentoAssincrono %s",
        limite_s,
        meta.get("id") or url[:120],
    )
    return None


def _headers_poll_pap(auth_ou_headers) -> dict[str, str]:
    """Monta headers mínimos para poll do /processamento (reusa Authorization da SPA)."""
    if isinstance(auth_ou_headers, dict):
        auth = (
            auth_ou_headers.get("authorization")
            or auth_ou_headers.get("Authorization")
            or ""
        )
        accept = auth_ou_headers.get("accept") or auth_ou_headers.get("Accept") or "application/json, text/plain, */*"
    else:
        auth = str(auth_ou_headers or "")
        accept = "application/json, text/plain, */*"
    auth = (auth or "").strip()
    out = {
        "Accept": accept,
        "Origin": "https://pap.niointernet.com.br",
        "Referer": "https://pap.niointernet.com.br/administrativo/historico",
    }
    if auth:
        out["Authorization"] = auth
    return out


def _request_get_pap_json(page, url: str, headers: dict) -> tuple[int, Any]:
    """GET via APIRequestContext do Playwright; devolve (status, json|None)."""
    resp = page.context.request.get(url, headers=headers, timeout=60000)
    status = int(resp.status or 0)
    body = None
    try:
        body = resp.json()
    except Exception:
        try:
            text = resp.text()
            body = json.loads(text) if text else None
        except Exception:
            body = None
    return status, body


def _resolver_body_vendas_se_assincrono(page, body: Any, *, auth_ou_headers, timeout_s: float = 120.0) -> Any | None:
    """Se body for ticket 202, faz poll; senão devolve o próprio body."""
    if _meta_processamento_assincrono(body) is None:
        return body
    headers = _headers_poll_pap(auth_ou_headers)

    def _get(url: str, hdrs: dict) -> tuple[int, Any]:
        return _request_get_pap_json(page, url, hdrs)

    return _aguardar_resultado_processamento_assincrono(
        request_get=_get,
        body_inicial=body,
        headers=headers,
        timeout_s=timeout_s,
    )


def _disparar_vendas_via_spa_js(
    page,
    *,
    data_inicio: date,
    data_fim: date,
    page_n: int = 1,
    limit: int = 200,
    tipo_crm: str | None = None,
) -> dict | None:
    """
    Dispara GET /vendas a partir do browser com JWT do cookie + anti-replay fresco
    (mesmo algoritmo da SPA: XOR + base64 de JSON.stringify(new Date)).

    Respeita tipo_crm (VENDA / INTERESSE / PRE_VENDA). Retorna o JSON da API ou None.
    """
    if not page or not data_inicio or not data_fim:
        return None
    from crm_app.historico_pap import STATUS_LISTA_PADRAO, montar_url_vendas

    tipo_api = _tipo_api_para_spa(tipo_crm) if tipo_crm else "VENDA"
    status = _status_lista_para_tipo_api(tipo_api)
    if status is None and tipo_api == "VENDA":
        status = STATUS_LISTA_PADRAO
    status_sec = (
        STATUS_SECUNDARIO_INTERESSE
        if tipo_api in ("INTERESSE_SALVO", "INTERESSE")
        else None
    )
    url = montar_url_vendas(
        data_inicio=_iso_inicio(data_inicio),
        data_fim=_iso_fim(data_fim),
        pdv="",
        tipo_api=tipo_api,
        page=max(1, int(page_n or 1)),
        limit=max(1, int(limit or 200)),
        status=status,
        status_secundario=status_sec,
    )
    logger.info(
        "[HISTORICO PAP] XHR JS /vendas tipo=%s page=%s",
        tipo_api,
        page_n,
    )
    try:
        result = page.evaluate(
            """async (url) => {
                const key = '-5Hsrpt5gb93N5L9ePT2bBC9MI9ThLctvltkuoOqh2Q';
                const antiReplay = () => {
                    const plaintext = JSON.stringify(new Date());
                    let out = '';
                    for (let i = 0; i < plaintext.length; i++) {
                        out += String.fromCharCode(
                            plaintext.charCodeAt(i) ^ key.charCodeAt(i % key.length)
                        );
                    }
                    return btoa(out);
                };
                const readCookie = (name) => {
                    const m = document.cookie.match(
                        new RegExp('(?:^|; )' + name.replace(/([.$?*|{}()\\[\\]\\\\/+^])/g, '\\\\$1') + '=([^;]*)')
                    );
                    return m ? decodeURIComponent(m[1]) : '';
                };
                // Mesma ordem do _getAuthorizationToken da SPA: cookie "token" e,
                // na falta dele, user.token do localStorage. Varredura genérica por último.
                let token = readCookie('token') || readCookie('Token') || '';
                let tokenSrc = token ? 'cookie' : '';
                if (!token) {
                    try {
                        for (const k of Object.keys(localStorage || {})) {
                            const raw = localStorage.getItem(k) || '';
                            if (!raw.includes('eyJ')) continue;
                            try {
                                const obj = JSON.parse(raw);
                                const t = obj && obj.user && obj.user.token;
                                if (typeof t === 'string' && t.includes('eyJ')) {
                                    token = t; tokenSrc = 'ls:' + k + '.user.token'; break;
                                }
                            } catch (e) {}
                        }
                    } catch (e) {}
                }
                if (!token) {
                    try {
                        for (const k of Object.keys(localStorage || {})) {
                            const v = localStorage.getItem(k) || '';
                            if (v.includes('eyJ') && v.length > 80) { token = v; tokenSrc = 'ls:' + k; break; }
                        }
                    } catch (e) {}
                }
                token = (token || '').replace(/^Bearer\\s+/i, '').replace(/^[\"']|[\"']$/g, '').trim();
                const m = token.match(/eyJ[A-Za-z0-9_\\-+/=]+\\.[A-Za-z0-9_\\-+/=]+\\.[A-Za-z0-9_\\-+/=]+/);
                if (!m) return { ok: false, error: 'sem_jwt', tokenLen: token.length, tokenSrc };
                let jwt = m[0];
                const parts = jwt.split('.');
                if (parts.length === 3 && parts[2].length >= 43 + 36) {
                    jwt = parts[0] + '.' + parts[1] + '.' + parts[2].slice(0, -36);
                } else if (parts.length === 3 && parts[2].length > 43) {
                    jwt = parts[0] + '.' + parts[1] + '.' + parts[2].slice(0, 43);
                }
                // SPA envia JWT+hash SEM prefixo Bearer
                const auth = jwt + antiReplay();

                const bodyText = await new Promise((resolve) => {
                    try {
                        const xhr = new XMLHttpRequest();
                        xhr.open('GET', url, true);
                        xhr.setRequestHeader('Accept', 'application/json, text/plain, */*');
                        xhr.setRequestHeader('Authorization', auth);
                        xhr.withCredentials = true;
                        xhr.onload = () => resolve({ status: xhr.status, text: xhr.responseText || '' });
                        xhr.onerror = () => resolve({ status: 0, text: 'xhr_error' });
                        xhr.send();
                    } catch (e) {
                        resolve({ status: 0, text: String((e && e.message) || e) });
                    }
                });
                let json = null;
                try { json = JSON.parse(bodyText.text || ''); } catch (e) {}
                return {
                    ok: bodyText.status >= 200 && bodyText.status < 300 && !!json,
                    status: bodyText.status,
                    preview: (bodyText.text || '').slice(0, 200),
                    json,
                    authLen: auth.length,
                    tokenSrc,
                    url,
                };
            }""",
            url,
        )
        logger.info(
            "[HISTORICO PAP] Disparo JS /vendas status=%s ok=%s authLen=%s tokenSrc=%s preview=%s",
            (result or {}).get("status"),
            (result or {}).get("ok"),
            (result or {}).get("authLen"),
            (result or {}).get("tokenSrc"),
            str((result or {}).get("preview") or "")[:160].replace("\n", " "),
        )
        if result and result.get("ok") and isinstance(result.get("json"), dict):
            return {"url": result.get("url") or url, "status": result.get("status"), "json": result["json"]}
        return None
    except Exception as exc:
        logger.warning("[HISTORICO PAP] Disparo JS /vendas falhou: %s", exc)
        return None


def _painel_filtros_visivel(page) -> bool:
    """True se o drawer MUI/Ant de filtros está aberto com Período/De/Até."""
    if not page:
        return False
    try:
        return bool(
            page.evaluate(
                """() => {
                    const d = document.querySelector(
                        '.MuiDrawer-root.MuiDrawer-modal, .MuiDrawer-root.drawer, .ant-drawer-open'
                    );
                    if (!d) return false;
                    const txt = d.innerText || '';
                    return /Filtros/i.test(txt) && /Per[ií]odo/i.test(txt) && /\\bDe\\b/.test(txt);
                }"""
            )
        )
    except Exception:
        return False


def _scroll_drawer_ate_filtrar(page) -> None:
    """Rola o drawer MUI/Ant até o botão Filtrar (abaixo da dobra)."""
    try:
        page.evaluate(
            """() => {
                const roots = [
                    ...document.querySelectorAll(
                        '.MuiDrawer-paper, .MuiDrawer-root .MuiPaper-root, .MuiDrawer-root, '
                        + '.ant-drawer-open .ant-drawer-body, .ant-drawer-open, [role=\"dialog\"]'
                    ),
                ];
                for (const el of roots) {
                    if (el && el.scrollHeight > el.clientHeight + 20) {
                        el.scrollTop = el.scrollHeight;
                    }
                }
                const btn = document.querySelector(
                    '.MuiDrawer-root button.btn-filters-new, .MuiDrawer-root button'
                );
                if (btn) {
                    const t = (btn.innerText || '').toLowerCase();
                    if (t.includes('filtrar') || btn.classList.contains('btn-filters-new')) {
                        btn.scrollIntoView({ block: 'center' });
                    }
                }
                for (const b of document.querySelectorAll('.MuiDrawer-root button, .ant-drawer-open button')) {
                    const t = (b.innerText || '').trim().toLowerCase();
                    if (t === 'filtrar' || b.classList.contains('btn-filters-new')) {
                        b.scrollIntoView({ block: 'center' });
                        break;
                    }
                }
            }"""
        )
        page.wait_for_timeout(400)
    except Exception as exc:
        logger.debug("[HISTORICO PAP] scroll drawer: %s", exc)


def _calendario_popup_visivel(page) -> bool:
    try:
        return bool(
            page.locator(
                ".MuiPopover-root, .MuiPickersPopper-root, "
                ".ant-picker-dropdown:not(.ant-picker-dropdown-hidden)"
            ).count()
        )
    except Exception:
        return False


def _fechar_apenas_calendario(page) -> None:
    """Fecha o popup do calendário SEM fechar o drawer MUI.

    Escape no MuiDrawer-modal fecha o drawer inteiro — nunca usar Escape aqui.
    """
    if not page or not _calendario_popup_visivel(page):
        return
    try:
        # Clique seguro DENTRO do papel do drawer (título/área Período)
        alvo = page.locator(
            ".MuiDrawer-paper .titulo-filtro, "
            ".MuiDrawer-root .MuiPaper-root .titulo-filtro, "
            ".MuiDrawer-paper"
        ).first
        if alvo.count():
            alvo.click(timeout=1500, position={"x": 24, "y": 24})
            page.wait_for_timeout(300)
    except Exception:
        pass
    # Se ainda aberto, clica no label Período via JS (ainda dentro do drawer)
    try:
        if _calendario_popup_visivel(page):
            page.evaluate(
                """() => {
                    const paper = document.querySelector('.MuiDrawer-paper, .MuiDrawer-root .MuiPaper-root');
                    if (!paper) return;
                    const label = [...paper.querySelectorAll('div,span,p,label')]
                        .find((e) => /^Per[ií]odo$/i.test((e.innerText || '').trim()));
                    (label || paper).click();
                }"""
            )
            page.wait_for_timeout(300)
    except Exception:
        pass


def _clicar_filtrar_no_drawer(page) -> bool:
    """Clica Filtrar habilitado estritamente dentro do papel do drawer (nunca no backdrop)."""
    if not page:
        return False

    if not _painel_filtros_visivel(page):
        logger.warning("[HISTORICO PAP] Drawer fechado antes do clique em Filtrar.")
        return False

    _fechar_apenas_calendario(page)

    # Preferência: clique JS no botão dentro de .MuiDrawer-paper (sem coordenadas de mouse)
    try:
        clicked = page.evaluate(
            """() => {
                const paper = document.querySelector(
                    '.MuiDrawer-paper, .MuiDrawer-root .MuiPaper-root, .ant-drawer-open .ant-drawer-content'
                );
                if (!paper) return { ok: false, reason: 'sem_paper' };
                const candidates = [
                    ...paper.querySelectorAll('button.btn-filters-new'),
                    ...paper.querySelectorAll('button'),
                ];
                for (const b of candidates) {
                    const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                    if (t === 'filtros' || t === 'filtro') continue;
                    const isFiltrar = b.classList.contains('btn-filters-new')
                        || t === 'filtrar'
                        || (t.includes('filtrar') && !t.includes('filtros'));
                    if (!isFiltrar) continue;
                    const disabled = b.disabled
                        || b.getAttribute('disabled') != null
                        || b.classList.contains('Mui-disabled')
                        || b.classList.contains('ant-btn-disabled')
                        || b.getAttribute('aria-disabled') === 'true';
                    if (disabled) return { ok: false, reason: 'disabled', text: t };
                    b.scrollIntoView({ block: 'center', inline: 'nearest' });
                    b.click();
                    return { ok: true, text: t || 'btn-filters-new' };
                }
                return { ok: false, reason: 'nao_achou' };
            }"""
        )
        logger.info("[HISTORICO PAP] Clique Filtrar (JS no paper): %s", clicked)
        if clicked and clicked.get("ok"):
            # Clique já ocorreu no evaluate; espera curta pela rede (sem sleep 2.8s).
            page.wait_for_timeout(700)
            return True
        if clicked and clicked.get("reason") == "disabled":
            logger.warning("[HISTORICO PAP] Filtrar ainda disabled no paper.")
            return False
    except Exception as exc:
        logger.debug("[HISTORICO PAP] JS Filtrar no paper: %s", exc)

    # Playwright: só seletores DENTRO do paper, sem force
    seletores = [
        '.MuiDrawer-paper button.btn-filters-new:not([disabled])',
        '.MuiDrawer-root .MuiPaper-root button.btn-filters-new:not([disabled])',
        '.MuiDrawer-paper button:has-text("Filtrar"):not([disabled])',
        '.ant-drawer-open .ant-drawer-body button:has-text("Filtrar"):not([disabled])',
        '.ant-drawer-open .ant-drawer-footer button:has-text("Filtrar"):not([disabled])',
    ]
    for sel in seletores:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            loc.scroll_into_view_if_needed(timeout=2000)
            logger.info("[HISTORICO PAP] Clicando Filtrar no paper: %s", sel)
            try:
                with page.expect_response(
                    lambda r: "/api/portal/vendas" in ((r.url or "").lower()),
                    timeout=8000,
                ):
                    loc.click(timeout=5000)  # SEM force — evita acertar backdrop
            except Exception:
                loc.click(timeout=5000)
                page.wait_for_timeout(900)
            return True
        except Exception as exc:
            logger.debug("[HISTORICO PAP] clique paper '%s': %s", sel, exc)

    logger.warning("[HISTORICO PAP] Não conseguiu clicar Filtrar dentro do drawer.")
    return False


def _abrir_drawer_filtros(page, *, log_abrir: bool = True) -> bool:
    """Abre o drawer Filtros se estiver fechado. Retorna True se ficou visível."""
    if not page:
        return False
    if _painel_filtros_visivel(page):
        return True
    for sel in (
        '#drawer-filter',
        'button#drawer-filter',
        'button.drawer-button',
        'button:has-text("Filtros")',
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if log_abrir:
                logger.info("[HISTORICO PAP] Abrindo filtros com '%s'...", sel)
            else:
                # Paginação: reabre sem contar como novo ciclo de Tipo/datas.
                logger.info(
                    "[HISTORICO PAP] Reabrindo drawer p/ paginação ('%s') — sem refazer Tipo/datas.",
                    sel,
                )
            loc.click(timeout=4000, force=True)
            page.wait_for_timeout(2200)
            break
        except Exception:
            continue
    fim_w = time.time() + 10
    while time.time() < fim_w:
        if _painel_filtros_visivel(page):
            logger.info("[HISTORICO PAP] Painel de filtros visível.")
            return True
        try:
            if page.locator(
                ".MuiDrawer-root .MuiInputBase-adornedEnd input"
            ).count() >= 2:
                logger.info("[HISTORICO PAP] Painel detectado pelos inputs De/Até.")
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
    logger.warning("[HISTORICO PAP] Drawer de filtros não ficou visível.")
    return False


def _filtrar_rapido_paginacao(page) -> bool:
    """Reabre o drawer se preciso e clica Filtrar — sem refazer Tipo/datas.

    O route.fetch reescreve page/janela. XHR forjado cai em 401 jwt malformed;
    por isso a paginação precisa do Filtrar nativo da SPA.
    """
    if not page:
        return False
    if not _painel_filtros_visivel(page):
        if not _abrir_drawer_filtros(page, log_abrir=False):
            return False
    _scroll_drawer_ate_filtrar(page)
    if _aguardar_filtrar_habilitado(page, timeout_ms=3000) and _clicar_filtrar_no_drawer(page):
        logger.info("[HISTORICO PAP] Filtrar (rápido, sem refazer filtros) clicado.")
        return True
    logger.info("[HISTORICO PAP] Filtrar rápido indisponível.")
    return False


def _tentar_clicar_filtrar(
    page,
    *,
    data_inicio: date | None = None,
    data_fim: date | None = None,
    tipo_crm: str | None = None,
    rapido: bool = False,
) -> None:
    """Abre Filtros, escolhe Tipo (se pedido), dias no calendário, clica Filtrar DENTRO do drawer.

    rapido=True: reabre o drawer se fechado e só clica Filtrar (sem refazer Tipo/datas).
    O route já reescreve período/tipo/página — usado na paginação por janelas.
    """
    if not page:
        return

    if rapido:
        _filtrar_rapido_paginacao(page)
        return

    _abrir_drawer_filtros(page, log_abrir=True)

    try:
        page.wait_for_selector(
            ".MuiDrawer-root .MuiInputBase-adornedEnd input, "
            ".MuiDrawer-paper input.MuiOutlinedInput-input",
            timeout=6000,
        )
    except Exception:
        pass

    if tipo_crm:
        try:
            _selecionar_tipo_filtro_spa(page, tipo_crm)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] Falha ao selecionar Tipo=%s: %s", tipo_crm, exc)

    # PDV residual no drawer (ex.: 1068561 de filtro anterior) estreita/ zera a lista.
    try:
        limpou = page.evaluate(
            """() => {
                const root = document.querySelector('.MuiDrawer-paper, .MuiDrawer-root, .ant-drawer-open')
                    || document;
                const labels = [...root.querySelectorAll('label, span, p, div')];
                const pdvLabel = labels.find((el) => {
                    const t = (el.innerText || '').trim().toLowerCase();
                    return t === 'pdv' || t.startsWith('pdv');
                });
                let input = null;
                if (pdvLabel) {
                    const wrap = pdvLabel.closest('.MuiFormControl-root, .ant-form-item, div') || pdvLabel.parentElement;
                    input = wrap && wrap.querySelector('input');
                }
                if (!input) {
                    input = [...root.querySelectorAll('input')].find((i) => {
                        const ph = (i.placeholder || '').toLowerCase();
                        const name = (i.name || i.id || '').toLowerCase();
                        return ph.includes('pdv') || name.includes('pdv');
                    });
                }
                if (!input || !input.value) return { ok: false, reason: 'sem_pdv', value: '' };
                const prev = input.value;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(input, '');
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));
                return { ok: true, prev };
            }"""
        )
        if limpou and limpou.get("ok"):
            logger.info("[HISTORICO PAP] PDV residual limpo no drawer (era %s).", limpou.get("prev"))
    except Exception as exc:
        logger.debug("[HISTORICO PAP] limpar PDV drawer: %s", exc)

    _preencher_datas_filtro_spa(page, data_inicio, data_fim)

    # Garante que o drawer não fechou ao escolher datas
    if not _painel_filtros_visivel(page):
        logger.warning("[HISTORICO PAP] Drawer fechou após datas — reabrindo uma vez.")
        _abrir_drawer_filtros(page, log_abrir=True)
        if tipo_crm:
            try:
                _selecionar_tipo_filtro_spa(page, tipo_crm)
            except Exception:
                pass
        _preencher_datas_filtro_spa(page, data_inicio, data_fim)

    _fechar_apenas_calendario(page)
    _scroll_drawer_ate_filtrar(page)
    enabled = _aguardar_filtrar_habilitado(page, timeout_ms=10000)
    logger.info("[HISTORICO PAP] Filtrar enabled=%s drawer_open=%s", enabled, _painel_filtros_visivel(page))
    if not enabled:
        _diagnosticar_drawer_filtros(page)

    if not _painel_filtros_visivel(page):
        logger.warning("[HISTORICO PAP] Drawer fechado antes do Filtrar — abortando clique.")
        return

    _scroll_drawer_ate_filtrar(page)
    if _clicar_filtrar_no_drawer(page):
        logger.info("[HISTORICO PAP] Filtrar clicado com sucesso.")
        return

    logger.warning(
        "[HISTORICO PAP] Filtrar não clicável (disabled=%s ou seletor errado).",
        not enabled,
    )


def _url_eh_api_pap(url: str) -> bool:
    return "pap-api.niointernet.com.br" in ((url or "").lower())


def _url_eh_vendas_pap(url: str) -> bool:
    u = (url or "").lower()
    return _url_eh_api_pap(u) and "/api/portal/vendas" in u


def _coletar_vendas_via_rede_spa(
    page,
    *,
    data_inicio: date | None = None,
    data_fim: date | None = None,
    timeout_ms: int = 50000,
    max_paginas_ui: int = 8,
    tipo_crm: str | None = None,
    ao_progresso=None,
) -> list[dict]:
    """
    Captura /api/portal/vendas pela rede da SPA (modo seguro).

    1) Intercepta o XHR da própria SPA com route.fetch (headers/Authorization frescos).
    2) Atalho: XHR via page.evaluate (JWT + anti-replay fresco) — evita drawer/calendário.
    3) Se o período divergir, reescreve dataInicio/dataFim (+ tipoVenda/status se tipo_crm).
    4) Nunca reutiliza Authorization fora do request original (anti-replay → jwt malformed).
    """
    if not page:
        return []

    collected: list[dict] = []
    periodo_curto = bool(data_inicio and data_fim and data_inicio == data_fim)
    dias_periodo = 1
    if data_inicio and data_fim:
        dias_periodo = max(1, (data_fim - data_inicio).days + 1)
    auto_load_s = 3.0 if periodo_curto else min(8.0, timeout_ms / 1000.0)
    # Períodos longos: a API demora; espera cresce com os dias (mín. 12s, máx. 45s).
    filtrar_s = 8.0 if periodo_curto else min(45.0, max(12.0, 6.0 + dias_periodo * 2.5))
    erros: list[str] = []
    captured_auth = {"value": ""}
    # Página que o próximo /vendas da SPA deve buscar. Só requests disparados pela
    # própria SPA passam no anti-replay; XHR forjado recebe 401 "jwt malformed".
    pagina_alvo: dict[str, int | None] = {"n": None}
    # Sub-período do próximo /vendas: o gateway do PAP dá 504 em páginas profundas (offset ≥ 400).
    janela_alvo: dict[str, date | None] = {"ini": None, "fim": None}
    bloqueio_ate = {"t": 0.0}
    ultimo_disparo = {"t": 0.0}

    def _respeitar_limite_pap() -> None:
        """Pausa enquanto o PAP pede (429) e espaça os /vendas para não estourar o limite."""
        espera = max(bloqueio_ate["t"] - time.time(), ultimo_disparo["t"] + INTERVALO_MIN_VENDAS_S - time.time())
        fim_espera = time.time() + max(0.0, espera)
        while time.time() < fim_espera:
            page.wait_for_timeout(int(min(2000, (fim_espera - time.time()) * 1000)) + 1)
        ultimo_disparo["t"] = time.time()
    # Páginas profundas com limit=200 chegam a levar >30s na API do PAP.
    fetch_pendentes = {"n": 0}
    timeout_fetch_ms = 120000
    # Playwright 1.54 ignora route.fetch(timeout=) e usa o default do APIRequestContext (30s).
    try:
        req_ctx = page.context.request
        getattr(req_ctx, "_impl_obj", req_ctx)._timeout_settings.set_default_timeout(timeout_fetch_ms)
    except Exception as exc:
        logger.debug("[HISTORICO PAP] timeout do request context não ajustado: %s", exc)
    seen_urls: set[str] = set()
    tipo_api = _tipo_api_para_spa(tipo_crm) if tipo_crm else None
    status_rewrite = _status_lista_para_tipo_api(tipo_api) if tipo_api else ...

    def _matched() -> list[dict]:
        if not data_inicio or not data_fim:
            return list(collected)
        return [p for p in collected if _datas_url_correspondem(p.get("url") or "", data_inicio, data_fim)]

    def _append_pack(url: str, status: int, body: dict) -> None:
        key = f"{status}|{(url or '')[:400]}"
        if key in seen_urls:
            return
        seen_urls.add(key)
        collected.append({"url": url, "status": status, "json": body})

    def _on_request(request):
        try:
            if not _url_eh_api_pap(request.url):
                return
            # Diagnóstico: o que a SPA está chamando (ajuda quando /vendas não dispara)
            u = request.url or ""
            if "/api/portal/" in u.lower():
                logger.info(
                    "[HISTORICO PAP] SPA→pap-api %s %s",
                    request.method,
                    u[:500],
                )
            auth = _authorization_de_request(request)
            if auth:
                captured_auth["value"] = auth
        except Exception:
            pass

    page.on("request", _on_request)

    def _on_route(route):
        """
        Intercepta /vendas da SPA e refaz o request com route.fetch.

        Importante: NÃO usar route.continue_(url=...). Trocar a URL no continue_
        costuma perder/alterar Authorization em cross-origin → SPA não recebe
        /vendas e o fallback com auth reutilizado cai em jwt malformed (anti-replay).

        route.fetch reutiliza os headers EXATOS do request da SPA (token fresco).
        """
        req = route.request
        method = (req.method or "").upper()
        if method != "GET" or not _url_eh_vendas_pap(req.url):
            try:
                route.continue_()
            except Exception:
                pass
            return

        # Sempre reescreve: período + limit=200; se tipo_crm, força tipoVenda/status.
        final_url = req.url
        rewrote = False
        if data_inicio and data_fim:
            novo = _rewritar_url_vendas_periodo(
                req.url,
                janela_alvo["ini"] or data_inicio,
                janela_alvo["fim"] or data_fim,
                limit=200,
                tipo_api=tipo_api,
                status=status_rewrite if tipo_api else ...,
                page=pagina_alvo["n"],
            )
            if novo != req.url:
                final_url = novo
                rewrote = True
                logger.info(
                    "[HISTORICO PAP] route.fetch reescrevendo /vendas "
                    "(período+limit=200 tipo=%s page=%s) → %s→%s | %s",
                    tipo_api or "SPA",
                    pagina_alvo["n"] or "SPA",
                    janela_alvo["ini"] or data_inicio,
                    janela_alvo["fim"] or data_fim,
                    (final_url or "")[:240],
                )

        fetch_pendentes["n"] += 1
        try:
            if rewrote:
                api_resp = route.fetch(url=final_url, timeout=timeout_fetch_ms)
            else:
                api_resp = route.fetch(timeout=timeout_fetch_ms)
            status = api_resp.status
            body = None
            preview = ""
            try:
                body = api_resp.json()
            except Exception:
                try:
                    text = api_resp.text()
                    preview = (text or "")[:180]
                    body = json.loads(text) if text else None
                except Exception:
                    body = None

            if status == 429:
                try:
                    espera = int((api_resp.headers or {}).get("retry-after") or 0)
                except (TypeError, ValueError):
                    espera = 0
                espera = min(max(espera, ESPERA_429_PADRAO_S), 300)
                bloqueio_ate["t"] = time.time() + espera
                _ULTIMO_429["t"] = time.time()
                cabecalhos_limite = {
                    k: v
                    for k, v in (api_resp.headers or {}).items()
                    if any(s in k.lower() for s in ("retry", "ratelimit", "rate-limit", "x-rate", "quota", "reset"))
                }
                logger.warning(
                    "[HISTORICO PAP] PAP limitou as consultas (429) — pausa de %ss. Cabeçalhos=%s",
                    espera,
                    cabecalhos_limite,
                )

            # HTTP 202 + processamentoAssincrono: poll urlStatus antes de gravar o pacote
            # (senão a coleta termina com total_api=0 “silencioso”).
            resolvido_async = False
            if body is not None and _meta_processamento_assincrono(body) is not None:
                logger.info(
                    "[HISTORICO PAP] /vendas HTTP %s com processamentoAssincrono — aguardando resultado…",
                    status,
                )
                resolvido = _resolver_body_vendas_se_assincrono(
                    page,
                    body,
                    auth_ou_headers=dict(req.headers or {}),
                    timeout_s=max(90.0, filtrar_s * 2),
                )
                if resolvido is None:
                    erros.append("processamentoAssincrono: timeout sem resultado")
                    logger.warning(
                        "[HISTORICO PAP] /vendas assíncrono sem resultado — keys=%s preview=%s",
                        list(body.keys())[:12] if isinstance(body, dict) else "?",
                        (preview or str(body)[:180]).replace("\n", " "),
                    )
                    route.fulfill(response=api_resp)
                    return
                body = resolvido
                status = 200
                resolvido_async = True

            if status < 200 or status >= 300:
                erros.append(f"HTTP {status}: {preview}")
                logger.warning(
                    "[HISTORICO PAP] route.fetch /vendas %s — preview=%s",
                    status,
                    (preview or "").replace("\n", " "),
                )
            elif body is not None:
                _append_pack(final_url, status, body)
                n_itens, tot_api = _contar_itens_e_total_packs(
                    [{"url": final_url, "status": status, "json": body}]
                )
                logger.info(
                    "[HISTORICO PAP] Capturado /vendas via route.fetch "
                    "(status=%s, rewrite=%s, itens=%s, total_api=%s, url=%s)",
                    status,
                    rewrote,
                    n_itens,
                    tot_api,
                    (final_url or "")[:500],
                )
                if n_itens == 0 and status != 200:
                    try:
                        keys = list(body.keys())[:12] if isinstance(body, dict) else type(body).__name__
                    except Exception:
                        keys = "?"
                    logger.warning(
                        "[HISTORICO PAP] /vendas vazio com HTTP %s — keys=%s preview=%s",
                        status,
                        keys,
                        (preview or str(body)[:180]).replace("\n", " "),
                    )

            if resolvido_async and body is not None:
                try:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(body, ensure_ascii=False),
                    )
                except Exception:
                    route.fulfill(response=api_resp)
            else:
                route.fulfill(response=api_resp)
            return
        except Exception as exc:
            logger.warning(
                "[HISTORICO PAP] route.fetch /vendas falhou: %s — tentando continue_ com headers",
                exc,
            )
            try:
                headers = dict(req.headers)
                if rewrote:
                    route.continue_(url=final_url, headers=headers)
                else:
                    route.continue_(headers=headers)
            except Exception:
                try:
                    route.continue_()
                except Exception:
                    try:
                        route.abort()
                    except Exception:
                        pass
        finally:
            fetch_pendentes["n"] = max(0, fetch_pendentes["n"] - 1)

    route_installed = False
    try:
        # Sempre intercepta /vendas: captura com headers da SPA + ajusta período se preciso
        page.route("**/api/portal/vendas**", _on_route)
        route_installed = True

        # Sem XHR JS no atalho: anti-replay forjado cai em jwt malformed (401)
        # e só atrasa com reload. Coleta via Filtrar da SPA + route.fetch.

        # Sempre recarrega COM route/listeners já ativos — o login já pode ter
        # aberto o histórico e disparado /vendas antes da interceptação.
        _navegar_ao_historico_spa(page, force_reload=True, rapido=periodo_curto)
        _garantir_pagina_no_pap(page)
        if not periodo_curto:
            try:
                dbg = page.evaluate(
                    """() => ({
                        url: location.href,
                        title: document.title,
                        nInputs: document.querySelectorAll('input').length,
                        nButtons: document.querySelectorAll('button').length,
                        btnTexts: [...document.querySelectorAll('button')]
                            .map(b => (b.innerText || b.getAttribute('aria-label') || '').trim())
                            .filter(Boolean)
                            .slice(0, 25),
                        inputHints: [...document.querySelectorAll('input')].slice(0, 25).map(i => ({
                            type: i.type || '',
                            ph: i.placeholder || '',
                            name: i.name || '',
                            id: i.id || '',
                            cls: (i.className || '').toString().slice(0, 60),
                            vis: !!(i.offsetParent || (i.getClientRects && i.getClientRects().length))
                        }))
                    })"""
                )
                logger.info("[HISTORICO PAP] DOM pós-reload: %s", dbg)
            except Exception as exc:
                logger.debug("[HISTORICO PAP] DOM debug falhou: %s", exc)

        # 1) Espera auto-load da SPA
        fim_load = time.time() + auto_load_s
        while time.time() < fim_load and not collected and not captured_auth["value"]:
            page.wait_for_timeout(250 if periodo_curto else 400)

        matched = _matched()
        # Auto-load da SPA é sempre Tipo=Venda — se pedimos Interesse/Pré-venda, força Filtrar
        auto_ok = bool(matched) and (not tipo_api or tipo_api == "VENDA")
        # Se veio /vendas (mesmo fora do período) e o rewrite falhou, ainda devolve o capturado
        if not auto_ok and collected and not matched and not (data_inicio and data_fim) and not tipo_api:
            return list(collected)

        if not auto_ok:
            # 2) Filtrar na UI (Tipo + datas). Limpa pacotes VENDA do auto-load se trocamos tipo.
            if tipo_api and tipo_api != "VENDA":
                collected.clear()
                seen_urls.clear()
            for pausa_429 in range(4):
                _respeitar_limite_pap()
                if pausa_429 == 0:
                    # Uma vez por tipo: abre drawer, Tipo + datas + Filtrar.
                    _tentar_clicar_filtrar(
                        page,
                        data_inicio=data_inicio,
                        data_fim=data_fim,
                        tipo_crm=tipo_crm,
                        rapido=False,
                    )
                else:
                    # Retentativas: Filtrar rápido (reabre drawer se fechou; sem refazer Tipo).
                    _tentar_clicar_filtrar(
                        page,
                        data_inicio=data_inicio,
                        data_fim=data_fim,
                        tipo_crm=tipo_crm,
                        rapido=True,
                    )
                fim = time.time() + filtrar_s
                while time.time() < fim and not _matched():
                    # Não abandona enquanto route.fetch ainda está em voo.
                    if fetch_pendentes["n"] > 0:
                        fim = max(fim, time.time() + 8.0)
                    elif collected or bloqueio_ate["t"] > time.time():
                        break
                    page.wait_for_timeout(250 if periodo_curto else 350)
                if collected or bloqueio_ate["t"] <= time.time():
                    break

        matched = _matched()
        if not matched and collected:
            # Aceita o que a SPA trouxe (melhor que zero) se rewrite não casou período
            logger.warning(
                "[HISTORICO PAP] /vendas capturado fora do período pedido — usando pacotes da SPA."
            )
            matched = list(collected)

        if matched:
            # Paginação: SPA default ≈15; se total_api > itens, busca próximas páginas
            n_itens, total_api = _contar_itens_e_total_packs(matched)
            logger.info(
                "[HISTORICO PAP] Após Filtrar: itens=%s total_api=%s pacotes=%s",
                n_itens,
                total_api,
                len(matched),
            )

            espera_fetch_s = timeout_fetch_ms / 1000.0 + 10

            def _aguardar_sem_fetch_pendente() -> None:
                # Novo Filtrar com fetch em curso fecha/reabre o drawer e perde o request.
                fim_p = time.time() + espera_fetch_s
                while fetch_pendentes["n"] > 0 and time.time() < fim_p:
                    page.wait_for_timeout(500)

            def _pack_de(ini: date, fim: date, pg: int) -> dict | None:
                alvo = (ini.isoformat(), fim.isoformat(), pg)
                for p in reversed(collected):
                    if _chave_pack_vendas(p.get("url") or "") == alvo:
                        return p
                return None

            def _lidos() -> int:
                vistos: set[str] = set()
                for p in collected:
                    if not _pack_no_periodo(p.get("url") or "", data_inicio, data_fim):
                        continue
                    for item in extrair_lista_api(p.get("json"))[0] or []:
                        if isinstance(item, dict) and item.get("numeroPedido"):
                            vistos.add(str(item.get("numeroPedido")))
                return len(vistos)

            def _buscar(ini: date, fim: date, pg: int) -> dict | None:
                tentativa = 0
                pausas_429 = 0
                while tentativa < 3:
                    tentativa += 1
                    pack = _pack_de(ini, fim, pg)
                    if pack:
                        return pack
                    _aguardar_sem_fetch_pendente()
                    if bloqueio_ate["t"] > time.time():
                        pausas_429 += 1
                        if pausas_429 > 4:
                            return None
                        tentativa -= 1
                    _respeitar_limite_pap()
                    _garantir_pagina_no_pap(page)
                    janela_alvo["ini"], janela_alvo["fim"] = ini, fim
                    pagina_alvo["n"] = pg
                    inicio_pg = time.time()
                    # Paginação/janelas: Filtrar nativo da SPA (anti-replay válido).
                    # Reabre o drawer só se fechou; NÃO refaz Tipo/datas (route reescreve).
                    _tentar_clicar_filtrar(
                        page,
                        data_inicio=data_inicio,
                        data_fim=data_fim,
                        tipo_crm=tipo_crm,
                        rapido=True,
                    )
                    # Sem request → Filtrar não disparou; com request, espera a API.
                    sem_request_s = 10 if tentativa <= 1 else 20
                    while not _pack_de(ini, fim, pg):
                        decorrido = time.time() - inicio_pg
                        if decorrido > espera_fetch_s or bloqueio_ate["t"] > time.time():
                            break
                        if decorrido > sem_request_s and fetch_pendentes["n"] == 0:
                            break
                        page.wait_for_timeout(400)
                    logger.info(
                        "[HISTORICO PAP] Janela %s→%s página %s %s em %.0fs (tentativa %s).",
                        ini,
                        fim,
                        pg,
                        "capturada" if _pack_de(ini, fim, pg) else "NÃO veio",
                        time.time() - inicio_pg,
                        tentativa,
                    )
                return _pack_de(ini, fim, pg)

            total_api = int(total_api or 0)
            paginas_periodo = -(-total_api // 200)
            pendentes: list[tuple[date, date, int | None]] = []
            if paginas_periodo > PAGINAS_POR_JANELA and data_inicio and data_fim:
                partes = -(-total_api // ITENS_ALVO_JANELA)
                pendentes = [(i, f, None) for i, f in _dividir_periodo(data_inicio, data_fim, partes)]
            elif paginas_periodo > 1 and data_inicio and data_fim:
                pendentes = [(data_inicio, data_fim, total_api)]

            if pendentes:
                logger.info(
                    "[HISTORICO PAP] Coleta por janelas: total_api=%s janelas=%s",
                    total_api,
                    [(str(i), str(f)) for i, f, _ in pendentes],
                )
            feitas = 0
            falhas_seguidas = 0
            requisicoes = 0
            while pendentes and requisicoes < max(max_paginas_ui, 10) * 2:
                ini, fim, total_janela = pendentes.pop(0)
                if total_janela is None:
                    requisicoes += 1
                    pack = _buscar(ini, fim, 1)
                    if not pack:
                        falhas_seguidas += 1
                        logger.warning("[HISTORICO PAP] Janela %s→%s sem resposta.", ini, fim)
                        if falhas_seguidas >= 3:
                            break
                        continue
                    falhas_seguidas = 0
                    feitas += 1
                    total_janela = int(extrair_lista_api(pack.get("json"))[1] or 0)
                    if total_janela > PAGINAS_POR_JANELA * 200 and fim > ini:
                        meio = ini + timedelta(days=(fim - ini).days // 2)
                        pendentes[:0] = [(ini, meio, None), (meio + timedelta(days=1), fim, None)]
                        continue
                for pg in range(2, -(-total_janela // 200) + 1):
                    requisicoes += 1
                    if _buscar(ini, fim, pg):
                        feitas += 1
                        falhas_seguidas = 0
                    else:
                        falhas_seguidas += 1
                if ao_progresso:
                    try:
                        estimadas = feitas + PAGINAS_POR_JANELA * len(pendentes)
                        ao_progresso(feitas, max(estimadas, feitas), min(_lidos(), total_api), total_api)
                    except Exception as exc:
                        logger.debug("[HISTORICO PAP] progresso falhou: %s", exc)
                if falhas_seguidas >= 3:
                    break
            _aguardar_sem_fetch_pendente()
            pagina_alvo["n"] = None
            janela_alvo["ini"] = janela_alvo["fim"] = None

            final = [p for p in collected if _pack_no_periodo(p.get("url") or "", data_inicio, data_fim)]
            final = final or matched
            logger.info(
                "[HISTORICO PAP] Coleta SPA final: pacotes=%s únicos=%s total_api=%s",
                len(final),
                _lidos(),
                total_api,
            )
            return final

        # 3) Disparo no browser: cookie JWT + anti-replay fresco (igual à SPA)
        if data_inicio and data_fim:
            logger.warning(
                "[HISTORICO PAP] UI não trouxe /vendas — disparando XHR no browser com anti-replay fresco."
            )
            pack = _disparar_vendas_via_spa_js(
                page,
                data_inicio=data_inicio,
                data_fim=data_fim,
                tipo_crm=tipo_crm,
            )
            # Aguardar route capturar o mesmo XHR, se interceptou
            fim_js = time.time() + 8.0
            while time.time() < fim_js and not _matched() and not collected:
                page.wait_for_timeout(300)
            if pack and not collected:
                _append_pack(pack["url"], pack["status"], pack["json"])
            matched = _matched() or list(collected)
            if matched:
                logger.info("[HISTORICO PAP] Coleta via disparo JS OK (%d pacote(s)).", len(matched))
                return matched

        # 4) Diagnóstico final
        if captured_auth["value"]:
            logger.warning(
                "[HISTORICO PAP] Havia Authorization da SPA (len=%d) mas /vendas não retornou dados.",
                len(captured_auth["value"]),
            )
        else:
            logger.warning(
                "[HISTORICO PAP] Nenhum request pap-api com Authorization foi observado após reload."
            )
        if not collected and erros:
            logger.warning(
                "[HISTORICO PAP] Rede SPA sem sucesso em /vendas. Último erro: %s",
                erros[-1][:200],
            )
        return _matched()
    finally:
        if route_installed:
            try:
                page.unroute("**/api/portal/vendas**", _on_route)
            except Exception:
                try:
                    page.unroute("**/api/portal/vendas**")
                except Exception:
                    pass
        try:
            page.remove_listener("request", _on_request)
        except Exception:
            pass


def _run_django_sync(func, timeout_seconds: int = 300):
    import queue

    import django.db

    q = queue.Queue()

    def worker():
        try:
            django.db.close_old_connections()
            q.put(("ok", func()))
        except Exception as e:
            q.put(("err", e))
        finally:
            django.db.close_old_connections()

    t = threading.Thread(target=worker, daemon=True, name="hist-pap-orm")
    t.start()
    t.join(timeout=timeout_seconds)
    if not q.empty():
        kind, payload = q.get()
        if kind == "err":
            raise payload
        return payload
    raise TimeoutError("django_sync_timeout")


def _intervalo() -> float:
    lo = float(getattr(settings, "HISTORICO_PAP_INTERVALO_MIN_SEG", 4))
    hi = float(getattr(settings, "HISTORICO_PAP_INTERVALO_MAX_SEG", 6))
    if hi < lo:
        hi = lo
    return random.uniform(lo, hi)


def _validar_credenciais(usuario) -> Tuple[bool, str]:
    from crm_app.pool_historico_pap import resolver_credencial_historico_pap

    matricula, senha, fonte = resolver_credencial_historico_pap(usuario)
    if not matricula or not senha:
        return False, (
            "Sem matrícula/senha para o histórico PAP. Cadastre a Conta de Serviço "
            "«Auditoria/Histórico (Excel PAP)» na Governança (ou matrícula/senha no usuário)."
        )
    logger.info("[HISTORICO PAP] Credencial OK matricula=%s fonte=%s", matricula[:12], fonte)
    return True, matricula


def busca_em_andamento():
    from django.utils import timezone
    from datetime import timedelta
    from crm_app.models import HistoricoPapBusca

    # Mês cheio = várias páginas de 200 com até ~2 min cada na API do PAP.
    limite_timeout = timezone.now() - timedelta(minutes=45)
    HistoricoPapBusca.objects.filter(
        status__in=[
            HistoricoPapBusca.STATUS_PENDENTE,
            HistoricoPapBusca.STATUS_EM_ANDAMENTO,
        ],
        iniciado_em__lt=limite_timeout
    ).update(
        status=HistoricoPapBusca.STATUS_ERRO, 
        mensagem='Cancelado por inatividade (Timeout de 45 min)'
    )

    return (
        HistoricoPapBusca.objects.filter(
            status__in=[
                HistoricoPapBusca.STATUS_PENDENTE,
                HistoricoPapBusca.STATUS_EM_ANDAMENTO,
            ]
        )
        .select_related("login_pap")
        .order_by("-iniciado_em")
        .first()
    )


def registrar_exportacao(usuario, nome: str, content: bytes) -> dict:
    from crm_app.models import HistoricoPapPedido

    pares = parse_arquivo_exportacao(nome, content)
    if not pares:
        raise ValueError("Não achei a coluna Pedido (protocolo) neste arquivo.")

    conhecidos = set(
        HistoricoPapPedido.objects.filter(
            numero_pedido__in=[p[0] for p in pares]
        ).values_list("numero_pedido", flat=True)
    )
    novos = 0
    objs = []
    for ped, tipo, payload in pares:
        if ped in conhecidos:
            continue
        conhecidos.add(ped)
        objs.append(
            HistoricoPapPedido(
                numero_pedido=ped,
                tipo_venda=tipo or HistoricoPapPedido.TIPO_VENDA,
                origem="exportacao",
                payload=payload if isinstance(payload, dict) else {"numeroPedido": ped},
                pdv="",
            )
        )
        novos += 1
        if len(objs) >= 500:
            HistoricoPapPedido.objects.bulk_create(objs, ignore_conflicts=True)
            objs = []
    if objs:
        HistoricoPapPedido.objects.bulk_create(objs, ignore_conflicts=True)
    return {
        "lidos": len(pares),
        "novos": novos,
        "ja_existiam": len(pares) - novos,
        "total_base": HistoricoPapPedido.objects.count(),
        "grava_venda": False,
    }


def serializar_busca(busca, *, em_andamento: bool) -> dict:
    from crm_app.pap_mfa_aviso import obter_tela_login_b64

    login_user = getattr(busca, "login_pap", None)
    return {
        "id": busca.id,
        "status": busca.status,
        "em_andamento": em_andamento,
        "data_inicio": busca.data_inicio.isoformat() if busca.data_inicio else "",
        "data_fim": busca.data_fim.isoformat() if busca.data_fim else "",
        "pdv": busca.pdv or "",
        "tipos": busca.tipos or [],
        "encontrados": busca.encontrados,
        "novos": busca.novos,
        "ignorados": busca.ignorados,
        "por_tipo": busca.por_tipo or {},
        "mensagem": busca.mensagem or "",
        "grava_venda": False,
        "login_pap": getattr(login_user, "username", None) or "",
        "tela_login": obter_tela_login_b64(f"historico-{busca.id}"),
        "iniciado_em": busca.iniciado_em.isoformat() if busca.iniciado_em else "",
        "finalizado_em": busca.finalizado_em.isoformat() if busca.finalizado_em else "",
    }


def criar_e_iniciar_busca(
    usuario,
    *,
    data_inicio: date,
    data_fim: date,
    pdv: str,
    tipos: list[str],
    token_manual: str = "",
    origem_automatica: bool = False,
):
    from django.db import transaction

    from crm_app.models import HistoricoPapBusca
    from crm_app.pool_historico_pap import obter_login_historico_pap

    if data_fim < data_inicio:
        return None, "Data fim anterior à data início."
    # PAP: (fim - início).days <= 15 (ex.: 11/11→26/11). Contagem inclusiva chega a 16.
    dias_diff = (data_fim - data_inicio).days
    if dias_diff > MAX_DIAS_BUSCA:
        return None, (
            f"O PAP Nio limita o período a no máximo {MAX_DIAS_BUSCA} dias "
            f"(diferença pedida: {dias_diff}; inclusivo: {dias_diff + 1}). Ajuste as datas."
        )

    tipos_ok = tipos_solicitados(tipos)
    if "INTERESSE" in tipos_ok:
        from datetime import timedelta as _td

        from django.utils import timezone as _tz

        from crm_app.historico_pap import MAX_DIAS_RETROATIVOS_INTERESSE

        minimo = _tz.localdate() - _td(days=MAX_DIAS_RETROATIVOS_INTERESSE)
        if data_inicio < minimo:
            return None, (
                f"O PAP só permite consultar Interesse dos últimos {MAX_DIAS_RETROATIVOS_INTERESSE} dias. "
                f"Escolha uma data inicial a partir de {minimo.strftime('%d/%m/%Y')} "
                "ou desmarque Interesse para buscar Venda/Pré-venda em períodos antigos."
            )
    pdv = (pdv or "").strip()
    token_manual = (token_manual or "").strip()

    with transaction.atomic():
        login_pap, err_pool = obter_login_historico_pap()
        if err_pool:
            if origem_automatica and _mensagem_indica_falha_credencial_pap(err_pool):
                registrar_pausa_rotina_automatica(motivo=err_pool, login_pap=None)
            return None, err_pool

        ok, msg = _validar_credenciais(login_pap)
        if not ok and not token_manual:
            if origem_automatica:
                registrar_pausa_rotina_automatica(motivo=msg, login_pap=login_pap)
            return None, msg

        busca = HistoricoPapBusca.objects.create(
            usuario=usuario,
            login_pap=login_pap,
            status=HistoricoPapBusca.STATUS_EM_ANDAMENTO,
            data_inicio=data_inicio,
            data_fim=data_fim,
            pdv=pdv,
            tipos=tipos_ok,
            mensagem=f"Usando login Diretoria: {login_pap.username}" + (" (Token manual)" if token_manual else ""),
            relatorio_json={
                "fase": "iniciando",
                "login_pap": login_pap.username,
                "token_manual": bool(token_manual),
                "origem_automatica": bool(origem_automatica),
            },
        )
        login_id = login_pap.id
        busca_id = busca.id

    t = threading.Thread(
        target=_runner,
        args=(busca_id, login_id, token_manual),
        name=f"hist-pap-{busca_id}",
        daemon=True,
    )
    t.start()
    return busca_id, None


def xlsx_novos_da_busca(busca_id: int) -> tuple[bytes, str]:
    from crm_app.models import HistoricoPapBusca, HistoricoPapPedido

    busca = HistoricoPapBusca.objects.get(pk=busca_id)
    numeros = [normalizar_pedido(n) for n in (busca.novos_numeros or [])]
    numeros = [n for n in numeros if n]
    linhas = []
    if numeros:
        qs = HistoricoPapPedido.objects.filter(numero_pedido__in=numeros)
        by_num = {p.numero_pedido: p for p in qs}
        for n in numeros:
            p = by_num.get(n)
            if not p:
                continue
            if p.payload:
                linhas.append(map_pedido_api(p.payload, p.tipo_venda))
            else:
                linhas.append({"tipo_venda": p.tipo_venda, "pedido": p.numero_pedido, "status": p.status})
    nome = f"Historico_PAP_novos_{busca.data_inicio}_{busca.data_fim}.xlsx"
    return montar_xlsx_historico(linhas), nome


def xlsx_periodo_da_busca(busca_id: int) -> tuple[bytes, str, int]:
    """
    Excel no padrão da busca: todos os pedidos do histórico PAP no período/tipos
    da busca (o que a coleta cobre), não só os 'novos'.
    """
    from datetime import datetime, time

    from django.db.models import Q
    from django.utils import timezone

    from crm_app.models import HistoricoPapBusca, HistoricoPapPedido

    busca = HistoricoPapBusca.objects.get(pk=busca_id)
    ini = timezone.make_aware(datetime.combine(busca.data_inicio, time.min))
    fim = timezone.make_aware(datetime.combine(busca.data_fim, time.max))
    tipos = list(busca.tipos or []) or ["VENDA"]

    qs = (
        HistoricoPapPedido.objects.filter(tipo_venda__in=tipos)
        .filter(
            Q(data_criacao_pap__gte=ini, data_criacao_pap__lte=fim)
            | Q(data_criacao_pap__isnull=True, capturado_em__gte=ini, capturado_em__lte=fim)
        )
        .order_by("data_criacao_pap", "numero_pedido")
    )
    linhas = []
    for p in qs:
        if p.payload:
            linhas.append(map_pedido_api(p.payload, p.tipo_venda))
        else:
            linhas.append({"tipo_venda": p.tipo_venda, "pedido": p.numero_pedido, "status": p.status})
    nome = f"Historico_PAP_{busca.data_inicio}_{busca.data_fim}.xlsx"
    return montar_xlsx_historico(linhas), nome, len(linhas)


def _atualizar(busca_id: int, **kwargs):
    from crm_app.models import HistoricoPapBusca

    HistoricoPapBusca.objects.filter(pk=busca_id).update(**kwargs)


def _runner(busca_id: int, login_pap_id: int, token_manual: str = ""):
    import django.db

    django.db.close_old_connections()
    try:
        _executar_busca(busca_id, login_pap_id, token_manual=token_manual)
    except Exception as exc:
        logger.exception("[HISTORICO PAP] Falha no job %s", busca_id)
        msg = f"Falha ao buscar o histórico PAP: {exc}"[:500]
        try:
            _run_django_sync(
                lambda: _atualizar(
                    busca_id,
                    status="erro",
                    mensagem=msg,
                    finalizado_em=timezone.now(),
                )
            )
        except Exception:
            logger.exception("[HISTORICO PAP] Nem o status de erro pôde ser gravado.")
    finally:
        django.db.close_old_connections()


def _iso_inicio(d: date) -> str:
    return f"{d.isoformat()}T00:00:00-03:00"


def _iso_fim(d: date) -> str:
    return f"{d.isoformat()}T23:59:59-03:00"


def _pedido_conhecido(numero: str) -> bool:
    from crm_app.models import HistoricoPapPedido

    return HistoricoPapPedido.objects.filter(numero_pedido=numero).exists()


def _atualizar_payload_existente(numero: str, tipo: str, pdv: str, payload: dict) -> bool:
    """Atualiza status e payload de um protocolo já gravado pelo Buscar do PAP."""
    from crm_app.models import HistoricoPapPedido

    if not numero or not isinstance(payload, dict):
        return False
    tem_dado = bool(
        payload.get("numeroPedido")
        or payload.get("chaveStatusPrimario")
        or payload.get("status")
        or payload.get("subStatus")
    )
    if not tem_dado:
        return False
    existente = HistoricoPapPedido.objects.filter(numero_pedido=numero).first()
    if not existente:
        return False
    campos = []
    if existente.payload != payload:
        existente.payload = payload
        campos.append("payload")
    novo_status = str(payload.get("chaveStatusPrimario") or payload.get("status") or "")[:80]
    if novo_status and existente.status != novo_status:
        existente.status = novo_status
        campos.append("status")
    if tipo and existente.tipo_venda != tipo:
        existente.tipo_venda = tipo
        campos.append("tipo_venda")
    if pdv and (existente.pdv or "") != pdv:
        existente.pdv = pdv
        campos.append("pdv")
    raw = payload.get("dataCriacao")
    if raw and not existente.data_criacao_pap:
        try:
            existente.data_criacao_pap = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            campos.append("data_criacao_pap")
        except Exception:
            pass
    if not campos:
        return False
    existente.save(update_fields=campos)
    return True


def _salvar_novo(numero: str, tipo: str, pdv: str, payload: dict) -> bool:
    from crm_app.models import HistoricoPapPedido

    if not numero:
        return False
        
    existente = HistoricoPapPedido.objects.filter(numero_pedido=numero).first()
    if existente:
        _atualizar_payload_existente(numero, tipo, pdv, payload)
        return False
        
    data_criacao = None
    raw = payload.get("dataCriacao")
    if raw:
        try:
            data_criacao = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except Exception:
            data_criacao = None
    HistoricoPapPedido.objects.create(
        numero_pedido=numero,
        tipo_venda=tipo,
        pdv=pdv or "",
        status=str(payload.get("status") or payload.get("chaveStatusPrimario") or "")[:80],
        data_criacao_pap=data_criacao,
        origem="api",
        payload=payload,
    )
    return True





def _classificar_tipo_item(item: dict, tipos_filtro: list[str] | None) -> str | None:
    """Mapeia um item da API para TIPO_* do modelo, respeitando filtro da busca."""
    from crm_app.models import HistoricoPapPedido
    from crm_app.historico_pap import normalizar_tipo

    raw = (
        item.get("tipoVenda")
        or item.get("tipo_venda")
        or item.get("tipo")
        or ""
    )
    tipo = normalizar_tipo(raw) if raw else ""
    if not tipo:
        # Histórico padrão costuma ser VENDA quando o filtro da SPA é VENDA
        tipo = "VENDA"
    permitidos = tipos_filtro or ["VENDA", "INTERESSE", "PRE_VENDA"]
    if tipo not in permitidos:
        return None
    return getattr(HistoricoPapPedido, f"TIPO_{tipo.replace('-', '_')}", tipo)


def _executar_loop_busca(page, *, busca_id: int, busca) -> tuple[bool, str]:
    """
    Coleta o relatório do Histórico PAP.

    Estratégia principal: deixar a SPA chamar /api/portal/vendas e capturar
    a resposta na rede do Playwright (sem forjar Authorization).

    Motivo: context.request/requests com JWT+hash (mesmo fresco) recebem
    401 jwt malformed; a SPA autenticada consegue.

    Fallback: API HTTP direta (legado) — só se a rede SPA não trouxer nada.
    Alternativa operacional: upload da exportação PAP (registrar_exportacao).
    """
    from crm_app.models import HistoricoPapBusca, HistoricoPapPedido
    from crm_app.historico_pap import normalizar_pedido, extrair_lista_api, montar_url_vendas, TIPO_API_ALIASES
    from django.utils import timezone

    encontrados = 0
    novos = 0
    ignorados = 0
    novos_numeros = []
    por_tipo = {}
    vendas_para_processar = []
    origem_coleta = "spa_rede"

    data_ini = _iso_inicio(busca.data_inicio)
    data_fim = _iso_fim(busca.data_fim)
    pdv = busca.pdv
    tipos = list(busca.tipos or [])

    # ─── PASSO 1: Capturar /vendas da própria SPA (um Filtrar por tipo) ───────────
    # VENDA primeiro (auto-load da SPA); INTERESSE depois (Filtrar SPA + datas/limit).
    tipos_base = tipos or ["VENDA", "INTERESSE", "PRE_VENDA"]
    ordem = {"VENDA": 0, "INTERESSE": 1, "PRE_VENDA": 2}
    tipos_loop = sorted(tipos_base, key=lambda t: ordem.get((t or "").upper(), 9))
    logger.info(
        "[HISTORICO PAP] Coleta via rede da SPA (sem forjar token). Tipos=%s período=%s→%s",
        tipos_loop,
        data_ini[:10],
        data_fim[:10],
    )
    respostas_spa: list[dict] = []
    periodo_curto = bool(
        getattr(busca, "data_inicio", None)
        and getattr(busca, "data_fim", None)
        and busca.data_inicio == busca.data_fim
    )
    timeout_coleta = 25000 if periodo_curto else 55000
    max_paginas = 10 if periodo_curto else 60
    total_api_por_tipo: dict[str, int] = {}
    def _progresso(tipo_crm):
        def _cb(paginas, total_paginas, lidos, total_api):
            _run_django_sync(
                lambda: _atualizar(
                    busca_id,
                    encontrados=lidos,
                    mensagem=f"{tipo_crm}: página {paginas}/{total_paginas} ({lidos} de {total_api} pedidos)…",
                )
            )
        return _cb

    tipos_sem_pacote: list[str] = []
    for tipo_crm in tipos_loop:
        packs = _coletar_vendas_via_rede_spa(
            page,
            data_inicio=busca.data_inicio,
            data_fim=busca.data_fim,
            timeout_ms=timeout_coleta,
            max_paginas_ui=max_paginas,
            tipo_crm=tipo_crm,
            ao_progresso=_progresso(tipo_crm),
        )
        if packs:
            respostas_spa.extend(packs)
            _, tot = _contar_itens_e_total_packs(packs)
            total_api_por_tipo[tipo_crm] = int(tot or 0)
            logger.info(
                "[HISTORICO PAP] Tipo %s: %d pacote(s) SPA (total_api=%s)",
                tipo_crm,
                len(packs),
                tot,
            )
        else:
            tipos_sem_pacote.append(tipo_crm)
            por_tipo.setdefault(tipo_crm, {"encontrados": 0, "novos": 0, "ignorados": 0})
            total_api_por_tipo.setdefault(tipo_crm, 0)
            logger.warning("[HISTORICO PAP] Tipo %s: nenhum pacote SPA", tipo_crm)

    itens_brutos: list[dict] = []
    spa_ok = False
    if respostas_spa:
        spa_ok = True
        for pack in respostas_spa:
            lista, total = extrair_lista_api(pack.get("json"))
            lista = lista or []
            tipo_url = ""
            try:
                from urllib.parse import parse_qs, urlparse
                qs = parse_qs(urlparse(pack.get("url") or "").query)
                tipo_url = ((qs.get("tipoVenda") or qs.get("tipovenda") or [""])[0] or "").upper()
                # Interesse da SPA vem só com statusSecundario (sem tipoVenda).
                if not tipo_url:
                    sec = ((qs.get("statusSecundario") or qs.get("statussecundario") or [""])[0] or "").upper()
                    if "INTERESSE" in sec:
                        tipo_url = "INTERESSE"
            except Exception:
                tipo_url = ""
            for x in lista:
                if not isinstance(x, dict):
                    continue
                item = dict(x)
                if tipo_url and not (
                    item.get("tipoVenda") or item.get("tipo_venda") or item.get("tipo")
                ):
                    item["tipoVenda"] = tipo_url
                itens_brutos.append(item)
            logger.info(
                "[HISTORICO PAP] Pacote SPA /vendas: +%d itens (total API=%s, tipoUrl=%s)",
                len(lista),
                total,
                tipo_url or "?",
            )

    # ─── PASSO 2: Fallback seguro — reload + Filtrar de novo (sem reusar Authorization) ─
    if not spa_ok and _pap_limitou_recentemente(120):
        return False, (
            "O PAP bloqueou temporariamente as consultas desta conta por excesso de "
            "requisições (HTTP 429). Aguarde uns 10 minutos e rode a busca de novo."
        )
    if not spa_ok:
        origem_coleta = "spa_rede_retry"
        logger.warning(
            "[HISTORICO PAP] Rede SPA sem pacote /vendas — retry: reload histórico + Filtrar "
            "(sem reutilizar Authorization)."
        )
        try:
            page.goto(PAP_HISTORICO_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(800)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] goto histórico (retry): %s", exc)

        for tipo_crm in tipos_loop:
            packs = _coletar_vendas_via_rede_spa(
                page,
                data_inicio=busca.data_inicio,
                data_fim=busca.data_fim,
                timeout_ms=timeout_coleta,
                max_paginas_ui=max_paginas,
                tipo_crm=tipo_crm,
            )
            if packs:
                spa_ok = True
                for pack in packs:
                    lista, total = extrair_lista_api(pack.get("json"))
                    lista = lista or []
                    itens_brutos.extend([x for x in lista if isinstance(x, dict)])
                    logger.info(
                        "[HISTORICO PAP] Pacote SPA /vendas (retry %s): +%d itens (total API=%s)",
                        tipo_crm,
                        len(lista),
                        total,
                    )

        if not spa_ok:
            if _pap_limitou_recentemente():
                return False, (
                    "O PAP bloqueou temporariamente as consultas desta conta por excesso de "
                    "requisições (HTTP 429). Aguarde uns 10 minutos e rode a busca de novo."
                )
            return False, (
                "Nenhum pedido obtido: a SPA não disparou /api/portal/vendas no Histórico. "
                "Alternativa estável: exportar no PAP e enviar o arquivo no site "
                "(registrar exportação)."
            )

    vistos = set()
    for v in itens_brutos:
        ped = normalizar_pedido(v.get("numeroPedido"))
        if not ped or ped in vistos:
            continue
        t_api = _classificar_tipo_item(v, tipos or None)
        if not t_api:
            continue
        pdv_venda = str(v.get("identificadorPdv") or "").strip()
        if pdv and pdv_venda != pdv:
            continue
        vistos.add(ped)
        vendas_para_processar.append((ped, t_api, pdv_venda, v))

    # ─── PASSO 3: Gravar no banco ────────────────────────────────────────────────
    def _processar_banco():
        nonlocal encontrados, ignorados, novos, por_tipo, novos_numeros
        from crm_app.models import HistoricoPapPedido

        numeros = [ped for ped, _, _, _ in vendas_para_processar]
        conhecidos = set(
            HistoricoPapPedido.objects.filter(numero_pedido__in=numeros).values_list(
                "numero_pedido", flat=True
            )
        )
        pendentes_create: list = []

        def _flush_novos() -> None:
            nonlocal pendentes_create
            if not pendentes_create:
                return
            HistoricoPapPedido.objects.bulk_create(pendentes_create, ignore_conflicts=True)
            pendentes_create = []

        for ped, t_api, pdv_venda, v in vendas_para_processar:
            encontrados += 1
            if t_api not in por_tipo:
                por_tipo[t_api] = {"encontrados": 0, "novos": 0, "ignorados": 0}
            por_tipo[t_api]["encontrados"] += 1
            if ped in conhecidos:
                _atualizar_payload_existente(ped, t_api, pdv_venda, v)
                ignorados += 1
                por_tipo[t_api]["ignorados"] += 1
                continue

            data_criacao = None
            raw = v.get("dataCriacao") if isinstance(v, dict) else None
            if raw:
                try:
                    data_criacao = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                except Exception:
                    data_criacao = None
            pendentes_create.append(
                HistoricoPapPedido(
                    numero_pedido=ped,
                    tipo_venda=t_api,
                    pdv=pdv_venda or "",
                    status=str(
                        (v or {}).get("status")
                        or (v or {}).get("chaveStatusPrimario")
                        or ""
                    )[:80],
                    data_criacao_pap=data_criacao,
                    origem="api",
                    payload=v if isinstance(v, dict) else {"numeroPedido": ped},
                )
            )
            conhecidos.add(ped)
            novos += 1
            por_tipo[t_api]["novos"] += 1
            novos_numeros.append(ped)
            if len(pendentes_create) >= 200:
                _flush_novos()
        _flush_novos()

    _run_django_sync(_processar_banco)

    status_final = (
        HistoricoPapBusca.STATUS_CANCELADO
        if _job_cancelado(busca_id)
        else HistoricoPapBusca.STATUS_CONCLUIDO
    )
    msg = (
        "Busca efetuada via rede da SPA (resposta de /vendas capturada)."
        if origem_coleta == "spa_rede"
        else "Busca efetuada com Authorization capturado da SPA (reconsulta de período)."
    )
    incompletos = []
    for tipo_crm, total_api in total_api_por_tipo.items():
        coletados = (por_tipo.get(tipo_crm) or {}).get("encontrados", 0)
        if total_api and coletados < total_api:
            incompletos.append(f"{tipo_crm}: {coletados} de {total_api}")
    if tipos_sem_pacote:
        msg += f" Sem retorno SPA para: {', '.join(tipos_sem_pacote)}."
        logger.warning(
            "[HISTORICO PAP] Busca %s sem pacote para tipos=%s",
            busca_id,
            tipos_sem_pacote,
        )
    if incompletos:
        msg += " ATENÇÃO: coleta incompleta (" + "; ".join(incompletos) + ") — rode a busca de novo."
        if _pap_limitou_recentemente():
            msg += " O PAP limitou as consultas (HTTP 429): espere uns 10 minutos antes."
        logger.warning("[HISTORICO PAP] Busca %s incompleta: %s", busca_id, incompletos)
    _run_django_sync(
        lambda: _atualizar(
            busca_id,
            status=status_final,
            encontrados=encontrados,
            novos=novos,
            ignorados=ignorados,
            por_tipo=por_tipo,
            novos_numeros=novos_numeros,
            mensagem=msg,
            finalizado_em=timezone.now(),
            relatorio_json={
                "fase": "concluido",
                "origem": origem_coleta,
                "por_tipo": por_tipo,
                "total_api_por_tipo": total_api_por_tipo,
            },
        )
    )
    return True, ""





def _executar_busca(busca_id: int, login_pap_id: int, token_manual: str = ""):
    """
    Fluxo alinhado ao site-record (Bearer + cookies-first + API direta),
    com reúso de sessão para reduzir logins na Nio.

    Só invalida storage state se a API rejeitar o token (401/invalid signature),
    e nesse caso faz no máximo 1 re-login fresco.
    """
    from django.contrib.auth import get_user_model
    from crm_app.models import HistoricoPapBusca
    from crm_app.services_pap_nio import PAPNioAutomation
    import os
    from django.conf import settings
    from django.utils import timezone

    User = get_user_model()
    login_pap = _run_django_sync(lambda: User.objects.get(pk=login_pap_id))
    busca = _run_django_sync(lambda: HistoricoPapBusca.objects.get(pk=busca_id))

    from crm_app.pool_historico_pap import resolver_credencial_historico_pap

    matricula, senha, fonte_credencial = resolver_credencial_historico_pap(login_pap)
    origem_automatica = bool((busca.relatorio_json or {}).get("origem_automatica"))
    logger.info(
        "[HISTORICO PAP] Busca #%s usando matricula=%s fonte=%s",
        busca_id,
        matricula[:12],
        fonte_credencial,
    )

    def _marcar_erro(mensagem: str) -> None:
        _run_django_sync(
            lambda: _atualizar(
                busca_id,
                status=HistoricoPapBusca.STATUS_ERRO,
                mensagem=(mensagem or "")[:500],
                finalizado_em=timezone.now(),
            )
        )

    def _pausar_se_falha_login(mensagem: str) -> None:
        if origem_automatica and _mensagem_indica_falha_credencial_pap(mensagem):
            registrar_pausa_rotina_automatica(
                motivo=mensagem,
                login_pap=login_pap,
                matricula=matricula,
                senha=senha,
                busca_id=busca_id,
            )

    def _token_rejeitado(err_msg: str) -> bool:
        low = (err_msg or "").lower()
        # jwt malformed ao forjar hash é bug nosso — NÃO é sessão morta; cooldown queima o Igor.
        if "jwt malformed" in low or "forjar authorization" in low:
            return False
        return (
            "401" in low
            or "403" in low
            or "invalid signature" in low
            or "sessão/token rejeitado" in low
            or "token da sessão pap inválido" in low
            or "não foi possível extrair o token" in low
        )

    em_cooldown, seg_cooldown = verificar_cooldown_login(matricula)
    if em_cooldown:
        min_restantes = max(1, seg_cooldown // 60)
        _marcar_erro(
            f"Cooldown de segurança ativo ({min_restantes} min restantes) para proteger "
            f"o usuário {login_pap.username} contra bloqueios de login na Nio."
        )
        return

    automacao = PAPNioAutomation(
        matricula_pap=matricula,
        senha_pap=senha,
        vendedor_nome=getattr(login_pap, "username", "Historico-PAP") or "Historico-PAP",
        headless=getattr(settings, "PAP_HEADLESS", True),
        capture_screenshots=False,
        # Mesmo caminho rápido do crédito: evita networkidle/sleeps longos (~10–20s).
        optimize_for_credit=True,
        # Sem slow_mo: histórico não precisa “mostrar clique”; reduz minutos por busca.
        slow_mo=0,
        url_pos_login=PAP_HISTORICO_URL,
    )
    automacao.tela_login_chave = f"historico-{busca_id}"

    def _persistir_sessao() -> None:
        """Regrava storage_state para o próximo ciclo não precisar logar de novo."""
        try:
            path = getattr(automacao, "storage_state_path", None)
            ctx = getattr(automacao, "context", None)
            if path and ctx:
                ctx.storage_state(path=path)
                logger.info("[HISTORICO PAP] Sessão salva em %s", path)
        except Exception as exc:
            logger.warning("[HISTORICO PAP] Não foi possível salvar sessão: %s", exc)

    def _rodar_com_sessao(*, forcar_login_fresco: bool) -> tuple[bool, str]:
        if forcar_login_fresco and hasattr(automacao, "storage_state_path"):
            path = automacao.storage_state_path
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                    logger.warning(
                        "[HISTORICO PAP] Storage state invalidado (token rejeitado). "
                        "Um único re-login fresco será tentado."
                    )
                except Exception:
                    pass

        ok, msg = automacao.iniciar_sessao()
        if not ok:
            return False, msg or "Falha ao logar no PAP."

        limpar_cooldown_login(matricula)
        limpar_pausa_rotina_automatica(motivo="login_ok")
        _persistir_sessao()
        try:
            ok_loop = _executar_loop_busca(page=automacao.page, busca_id=busca_id, busca=busca)
            _persistir_sessao()
            return ok_loop
        except SessaoPapExpirada as exc:
            logger.warning(
                "[HISTORICO PAP] Busca %s: sessão caiu no login (%s) — relogin único e recomeço.",
                busca_id,
                exc,
            )
        _run_django_sync(
            lambda: _atualizar(busca_id, mensagem="Sessão do PAP expirou — refazendo login e recomeçando…")
        )
        ok_relogin, msg_relogin = automacao.garantir_sessao_ativa(PAP_HISTORICO_URL)
        if not ok_relogin:
            return False, f"A sessão do PAP expirou durante a busca e o novo login não funcionou: {msg_relogin}"
        _persistir_sessao()
        try:
            ok_loop = _executar_loop_busca(page=automacao.page, busca_id=busca_id, busca=busca)
            _persistir_sessao()
            return ok_loop
        except SessaoPapExpirada:
            return False, (
                "A sessão do PAP expirou de novo logo após o novo login (tela de login Microsoft). "
                "Tente novamente em alguns minutos."
            )

    try:
        # Apenas 1 tentativa com sessão reutilizada (sem segundo login automático).
        # jwt malformed NÃO se resolve com re-login e queima tentativas na Nio.
        sucesso, err_msg = _rodar_com_sessao(forcar_login_fresco=False)

        if sucesso:
            return

        if "Falha ao logar" in (err_msg or "") or _mensagem_indica_falha_credencial_pap(err_msg or ""):
            registrar_cooldown_login(matricula, 900)
            msg_err = (err_msg or "Falha ao logar no PAP.") + " Cooldown anti-bloqueio ativado."
            if origem_automatica and _mensagem_indica_falha_credencial_pap(err_msg or ""):
                _pausar_se_falha_login(err_msg or "Falha ao logar no PAP.")
            else:
                _marcar_erro(msg_err)
            return

        if _token_rejeitado(err_msg):
            remover_token_cache(matricula)
            # Cooldown longo: protege login Igor; use token manual no Funil se precisar testar.
            registrar_cooldown_login(matricula, 1800)
            _marcar_erro(
                (err_msg or "Token rejeitado pela API do PAP.")
                + " Cooldown anti-bloqueio ativado (sem novo login automático)."
            )
            return

        _marcar_erro(err_msg or "Falha na busca do histórico PAP.")
        _pausar_se_falha_login(err_msg or "")
    finally:
        try:
            _persistir_sessao()
        except Exception:
            pass
        try:
            automacao._fechar_sessao()
        except Exception:
            pass


def _job_cancelado(busca_id: int) -> bool:
    from crm_app.models import HistoricoPapBusca

    def _chk():
        st = HistoricoPapBusca.objects.filter(pk=busca_id).values_list("status", flat=True).first()
        return st == HistoricoPapBusca.STATUS_CANCELADO

    try:
        return bool(_run_django_sync(_chk))
    except Exception:
        return False


def _buscar_tipo(
    page, *, busca_id: int, tipo: str, data_ini: str, data_fim: str, pdv: str, token: str = ""
) -> dict:
    aliases = TIPO_API_ALIASES.get(tipo, (tipo,))
    last_err = ""
    for alias in aliases:
        if tipo == "PRE_VENDA":
            lista_status = ("PRE_VENDA", None)
        elif tipo in ("INTERESSE", "INTERESSE_SALVO"):
            lista_status = ("MINHAS_PENDENCIAS", None)
        else:
            lista_status = (STATUS_LISTA_PADRAO, None)

        for status in lista_status:
            url = montar_url_vendas(
                data_inicio=data_ini,
                data_fim=data_fim,
                pdv=pdv,
                tipo_api=alias,
                page=1,
                status=status,
            )
            resp = _fetch_json(page, url, token=token)
            if not isinstance(resp, dict):
                last_err = "resposta inválida"
                continue
            if not resp.get("ok"):
                last_err = f"HTTP {resp.get('status')} {resp.get('error') or ''}".strip()
                # 401/403: token/sessão inválidos — aborta todos os tipos
                if resp.get("status") in (401, 403):
                    return {
                        "encontrados": 0,
                        "novos": 0,
                        "ignorados": 0,
                        "novos_numeros": [],
                        "tipo_api": alias,
                        "erro": (
                            f"{last_err}. Sessão/token rejeitado pela API do PAP. "
                            "Não é bloqueio de login; verifique se a Ana abre o Histórico no PAP "
                            "e se a matrícula/senha estão corretas."
                        ),
                        "erro_fatal": True,
                    }
                continue
            lista, total = extrair_lista_api(resp.get("json"))
            if resp.get("status") == 200 and (lista is not None):
                # lista vazia com total 0 ainda é sucesso (período sem pedidos)
                return _paginar_tipo(
                    page,
                    busca_id=busca_id,
                    tipo=tipo,
                    tipo_api=alias,
                    data_ini=data_ini,
                    data_fim=data_fim,
                    pdv=pdv,
                    status=status,
                    primeira=lista or [],
                    total=total or 0,
                    
                )
        time.sleep(_intervalo())
    logger.warning("[HISTORICO PAP] Tipo %s não retornou dados (%s)", tipo, last_err)
    return {
        "encontrados": 0,
        "novos": 0,
        "ignorados": 0,
        "novos_numeros": [],
        "tipo_api": aliases[0],
        "erro": last_err,
    }


def _paginar_tipo(
    page,
    *,
    busca_id: int,
    tipo: str,
    tipo_api: str,
    data_ini: str,
    data_fim: str,
    pdv: str,
    status: Optional[str],
    primeira: list[dict],
    total: int,
    token: str = "",
) -> dict:
    encontrados = 0
    novos = 0
    ignorados = 0
    novos_numeros: list[str] = []
    paginas = max(1, (int(total or 0) + LIMIT_PAGINA - 1) // LIMIT_PAGINA) if total else 1
    paginas = min(paginas, 80)

    def _ingerir(lista: list[dict]):
        nonlocal encontrados, novos, ignorados
        for p in lista:
            ped = normalizar_pedido(p.get("numeroPedido") or p.get("pedido"))
            if not ped:
                continue
            encontrados += 1

            def _one():
                if _pedido_conhecido(ped):
                    _atualizar_payload_existente(ped, tipo, pdv, p)
                    return False
                return _salvar_novo(ped, tipo, pdv, p)

            if _run_django_sync(_one):
                novos += 1
                novos_numeros.append(ped)
            else:
                ignorados += 1

    _ingerir(primeira)
    for page_n in range(2, paginas + 1):
        if _job_cancelado(busca_id):
            break
        time.sleep(_intervalo())
        url = montar_url_vendas(
            data_inicio=data_ini,
            data_fim=data_fim,
            pdv=pdv,
            tipo_api=tipo_api,
            page=page_n,
            status=status,
        )
        resp = _fetch_json(page, url, token=token)
        if not isinstance(resp, dict) or not resp.get("ok"):
            logger.warning("[HISTORICO PAP] Falha página %s tipo %s: %s", page_n, tipo, resp)
            break
        lista, _ = extrair_lista_api(resp.get("json"))
        if not lista:
            break
        _ingerir(lista)
        _run_django_sync(
            lambda: _atualizar(
                busca_id,
                encontrados=encontrados,
                novos=novos,
                ignorados=ignorados,
                relatorio_json={"fase": f"{tipo} p.{page_n}/{paginas}"},
            )
        )
    return {
        "encontrados": encontrados,
        "novos": novos,
        "ignorados": ignorados,
        "novos_numeros": novos_numeros,
        "tipo_api": tipo_api,
    }
