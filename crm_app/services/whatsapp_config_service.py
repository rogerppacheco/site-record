"""Resolução do provedor WhatsApp ativo (banco + variáveis de ambiente)."""
from __future__ import annotations

import os
from typing import Any, Dict

from django.conf import settings

from crm_app.models import WhatsAppIntegracaoConfig

_PROVIDERS_VALIDOS = frozenset(
    {
        WhatsAppIntegracaoConfig.PROVIDER_ZAPI,
        WhatsAppIntegracaoConfig.PROVIDER_EVOLUTION,
        WhatsAppIntegracaoConfig.PROVIDER_WHATSATENDE,
        WhatsAppIntegracaoConfig.PROVIDER_HYBRID,
        WhatsAppIntegracaoConfig.PROVIDER_META,
    }
)


def get_active_whatsapp_provider_name() -> str:
    """Provedor efetivo: registro único no banco; fallback para env/settings."""
    try:
        cfg = WhatsAppIntegracaoConfig.load()
        provider = (cfg.provider or "").strip().lower()
        if provider in _PROVIDERS_VALIDOS or provider == 'meta':
            return provider
    except Exception:
        pass
    fallback = (
        getattr(settings, "WHATSAPP_PROVIDER", None)
        or os.environ.get("WHATSAPP_PROVIDER", "zapi")
        or "zapi"
    )
    return str(fallback).strip().lower()


def cliente_usa_cloud_api() -> bool:
    """True quando envios a cliente saem pelo número oficial (Meta Cloud ou WhatsAtende B)."""
    return canal_cliente_pronto()


def canal_cliente_pronto() -> bool:
    """
    Envios a cliente final só saem com número Meta (WhatsAtende B) + interruptor na aba WPP.

    Sem TOKEN_B: sempre False (não cai no número comercial).
    Sem banco (testes): credenciais B bastam.
    """
    if not (_credenciais_whatsatende_cliente_ok() or credenciais_meta_cloud_ok()):
        return False
    try:
        cfg = WhatsAppIntegracaoConfig.load()
    except Exception:
        return True
    return bool(getattr(cfg, "envios_cliente_ativos", False))


def motivo_canal_cliente_bloqueado() -> str:
    """Texto para UI/API quando o canal cliente não pode enviar."""
    from crm_app.services.whatsapp.blocked_cliente_provider import MSG_CANAL_CLIENTE_BLOQUEADO

    if canal_cliente_pronto():
        return ""
    if not (_credenciais_whatsatende_cliente_ok() or credenciais_meta_cloud_ok()):
        return (
            "Número oficial Meta ainda não configurado no servidor "
            "(WHATSATENDE_TOKEN_B / WHATSATENDE_WHATSAPP_ID_B). "
            "O WhatsApp do time comercial não envia mensagens a clientes."
        )
    return MSG_CANAL_CLIENTE_BLOQUEADO


def _bool_request(valor) -> bool:
    if isinstance(valor, str):
        return valor.strip().lower() in ("1", "true", "sim", "on", "yes")
    return bool(valor)


def clear_whatsapp_provider_cache() -> None:
    from crm_app.services.whatsapp.factory import clear_whatsapp_provider_cache as _clear

    _clear()


def _credenciais_zapi_ok() -> bool:
    return bool(
        getattr(settings, "ZAPI_INSTANCE_ID", "")
        and getattr(settings, "ZAPI_TOKEN", "")
    )


def _credenciais_evolution_ok() -> bool:
    return bool(
        getattr(settings, "EVOLUTION_API_URL", "")
        and getattr(settings, "EVOLUTION_API_KEY", "")
    )


def _credenciais_whatsatende_ok() -> bool:
    return bool((getattr(settings, "WHATSATENDE_TOKEN", "") or "").strip())


def _credenciais_whatsatende_conexao_ok() -> bool:
    """Token + ID da conexão A — necessários para QR/status/disconnect."""
    return _credenciais_whatsatende_ok() and bool(
        (getattr(settings, "WHATSATENDE_WHATSAPP_ID", "") or "").strip()
    )


def _credenciais_whatsatende_cliente_ok() -> bool:
    """Número B (oficial) — Qualidade / esteira cliente (#194)."""
    return bool((getattr(settings, "WHATSATENDE_TOKEN_B", "") or "").strip()) and bool(
        (getattr(settings, "WHATSATENDE_WHATSAPP_ID_B", "") or "").strip()
    )


def _credenciais_whatsatende_funil_ok() -> bool:
    """Conexão Funil de Vendas (#247) — independente do Número B."""
    return bool((getattr(settings, "WHATSATENDE_TOKEN_FUNIL", "") or "").strip()) and bool(
        (getattr(settings, "WHATSATENDE_WHATSAPP_ID_FUNIL", "") or "").strip()
    )


def canal_funil_pronto() -> bool:
    """Envios do Funil só saem com TOKEN/ID FUNIL configurados."""
    return _credenciais_whatsatende_funil_ok()


def _credenciais_n8n_ok() -> bool:
    for key in ("N8N_OUTBOUND_WEBHOOK_URL", "N8N_WEBHOOK_URL", "OUTBOUND_WEBHOOK_URL"):
        val = getattr(settings, key, None) or os.environ.get(key, "")
        if val and str(val).strip():
            return True
    return False


def _validar_credenciais_provedor(provider: str) -> None:
    """Garante pré-requisitos mínimos antes de ativar o modo."""
    if provider == WhatsAppIntegracaoConfig.PROVIDER_HYBRID:
        faltando = []
        if not _credenciais_zapi_ok():
            faltando.append("Z-API (ZAPI_INSTANCE_ID / ZAPI_TOKEN)")
        if not _credenciais_whatsatende_cliente_ok() and not _credenciais_meta_ok():
            faltando.append(
                "cliente Cloud API: Meta (META_CLOUD_ACCESS_TOKEN / "
                "META_CLOUD_PHONE_NUMBER_ID) ou WhatsAtende B "
                "(WHATSATENDE_TOKEN_B / WHATSATENDE_WHATSAPP_ID_B)"
            )
        if faltando:
            raise ValueError(
                "Modo híbrido exige credenciais de: " + "; ".join(faltando)
            )
    elif provider == WhatsAppIntegracaoConfig.PROVIDER_META:
        if not _credenciais_meta_ok():
            raise ValueError(
                "Cloud API Meta exige META_CLOUD_ACCESS_TOKEN e "
                "META_CLOUD_PHONE_NUMBER_ID no servidor."
            )
    elif provider == WhatsAppIntegracaoConfig.PROVIDER_WHATSATENDE:
        if not _credenciais_whatsatende_ok() and not _credenciais_whatsatende_cliente_ok():
            raise ValueError(
                "WhatsAtende exige WHATSATENDE_TOKEN (A) e/ou TOKEN_B (cliente)."
            )
    elif provider == WhatsAppIntegracaoConfig.PROVIDER_ZAPI:
        if not _credenciais_zapi_ok():
            raise ValueError("Z-API exige ZAPI_INSTANCE_ID e ZAPI_TOKEN no servidor.")
    elif provider == WhatsAppIntegracaoConfig.PROVIDER_EVOLUTION:
        if not _credenciais_evolution_ok():
            raise ValueError("Evolution exige EVOLUTION_API_URL e EVOLUTION_API_KEY.")


def build_whatsapp_config_payload() -> Dict[str, Any]:
    env_default = (
        getattr(settings, "WHATSAPP_PROVIDER", None)
        or os.environ.get("WHATSAPP_PROVIDER", "zapi")
        or "zapi"
    ).strip().lower()
    cfg = None
    provider = env_default
    atualizado_em = None
    atualizado_por = None
    db_indisponivel = False

    try:
        from django.db import close_old_connections

        close_old_connections()
        cfg = WhatsAppIntegracaoConfig.load()
        provider = get_active_whatsapp_provider_name()
        atualizado_em = cfg.atualizado_em.isoformat() if cfg.atualizado_em else None
        if cfg.atualizado_por_id:
            atualizado_por = (
                cfg.atualizado_por.get_full_name() or cfg.atualizado_por.username
            )
    except Exception:
        db_indisponivel = True

    payload: Dict[str, Any] = {
        "provider": provider,
        "providerLabel": dict(WhatsAppIntegracaoConfig.PROVIDER_CHOICES).get(
            provider, provider
        ),
        "instanceName": getattr(settings, "EVOLUTION_INSTANCE_NAME", "site_record_zap"),
        "whatsatendeWhatsappId": getattr(settings, "WHATSATENDE_WHATSAPP_ID", "") or "",
        "whatsatendeWhatsappIdB": getattr(settings, "WHATSATENDE_WHATSAPP_ID_B", "") or "",
        "whatsatendeWhatsappIdFunil": getattr(settings, "WHATSATENDE_WHATSAPP_ID_FUNIL", "") or "",
        "whatsatendeApiUrl": getattr(
            settings, "WHATSATENDE_API_URL", "https://api.app14.whatsatende.com.br"
        ),
        "zapiConfigured": _credenciais_zapi_ok(),
        "evolutionConfigured": _credenciais_evolution_ok(),
        "whatsatendeConfigured": _credenciais_whatsatende_ok(),
        "whatsatendeConnectionConfigured": _credenciais_whatsatende_conexao_ok(),
        "whatsatendeClienteConfigured": _credenciais_whatsatende_cliente_ok(),
        "whatsatendeFunilConfigured": _credenciais_whatsatende_funil_ok(),
        "whatsatendeConexoes": {
            "a": {
                "label": "A — Interno/equipe",
                "configured": _credenciais_whatsatende_conexao_ok(),
                "whatsappId": getattr(settings, "WHATSATENDE_WHATSAPP_ID", "") or "",
            },
            "b": {
                "label": "B — Cliente/Qualidade",
                "configured": _credenciais_whatsatende_cliente_ok(),
                "whatsappId": getattr(settings, "WHATSATENDE_WHATSAPP_ID_B", "") or "",
            },
            "funil": {
                "label": "Funil — #247",
                "configured": _credenciais_whatsatende_funil_ok(),
                "whatsappId": getattr(settings, "WHATSATENDE_WHATSAPP_ID_FUNIL", "") or "",
            },
        },
        "whatsatendeWebhookTokenConfigured": bool(
            (getattr(settings, "WHATSATENDE_WEBHOOK_TOKEN", "") or "").strip()
        ),
        "hybridReady": _credenciais_zapi_ok()
        and (_credenciais_whatsatende_cliente_ok() or _credenciais_meta_ok()),
        "metaConfigured": _credenciais_meta_ok(),
        "metaVerifyConfigured": bool(
            (getattr(settings, "META_CLOUD_VERIFY_TOKEN", "") or "").strip()
        ),
        "metaAppSecretConfigured": bool(
            (getattr(settings, "META_APP_SECRET", "") or "").strip()
        ),
        "metaPhoneNumberId": getattr(settings, "META_CLOUD_PHONE_NUMBER_ID", "") or "",
        "metaWabaId": getattr(settings, "META_CLOUD_WABA_ID", "") or "",
        "metaApiVersion": getattr(settings, "META_CLOUD_API_VERSION", "v21.0") or "v21.0",
        "n8nConfigured": _credenciais_n8n_ok(),
        "envDefaultProvider": env_default,
        "atualizadoEm": atualizado_em,
        "atualizadoPor": atualizado_por,
        "clienteBackend": "" if db_indisponivel else backend_cliente_efetivo(),
        "mapaHybrid": {
            "interno": "zapi",
            "cliente": "meta" if _credenciais_meta_ok() else "whatsatende_b",
        },
    }
    site_base = (
        f"{getattr(settings, 'SITE_URL', '').rstrip('/')}"
        "/api/crm/webhook-whatsapp/"
    )
    try:
        from crm_app.services.whatsapp.webhook_token import (
            montar_url_webhook_whatsatende,
        )

        payload["whatsatendeWebhookUrl"] = montar_url_webhook_whatsatende()
    except Exception:
        payload["whatsatendeWebhookUrl"] = site_base
    payload["metaWebhookUrl"] = site_base
    if db_indisponivel:
        payload["dbIndisponivel"] = True
        payload["aviso"] = (
            "Banco temporariamente indisponível — exibindo último provedor conhecido "
            "ou padrão do servidor. Tente salvar novamente em instantes."
        )
    return payload


def set_whatsapp_provider(provider: str, user) -> WhatsAppIntegracaoConfig:
    normalized = (provider or "").strip().lower()
    valid = {
        WhatsAppIntegracaoConfig.PROVIDER_ZAPI,
        WhatsAppIntegracaoConfig.PROVIDER_EVOLUTION,
    }
    if normalized not in valid:
        raise ValueError(f"Provedor inválido: {provider}")
    cfg = WhatsAppIntegracaoConfig.load()
    cfg.provider = normalized
    cfg.atualizado_por = user
    cfg.save(update_fields=["provider", "atualizado_por", "atualizado_em"])
    clear_whatsapp_provider_cache()
    return cfg


def update_whatsapp_config(
    *,
    user,
    provider: str | None = None,
    envios_cliente_ativos=None,
    numero_equipe_label=None,
    numero_cliente_label=None,
) -> WhatsAppIntegracaoConfig:
    """Atualiza provedor e/ou papéis dos números (equipe vs cliente)."""
    cfg = WhatsAppIntegracaoConfig.load()
    fields = ["atualizado_por", "atualizado_em"]

    if provider is not None:
        normalized = (provider or "").strip().lower()
        if normalized not in _PROVIDERS_VALIDOS:
            raise ValueError(f"Provedor inválido: {provider}")
        _validar_credenciais_provedor(normalized)
        cfg.provider = normalized
        fields.append("provider")

    if envios_cliente_ativos is not None:
        ativo = _bool_request(envios_cliente_ativos)
        if ativo and not (
            _credenciais_whatsatende_cliente_ok() or credenciais_meta_cloud_ok()
        ):
            raise ValueError(
                "Não é possível liberar envios a clientes sem WhatsAtende B "
                "(WHATSATENDE_TOKEN_B / WHATSATENDE_WHATSAPP_ID_B) nem Meta Cloud "
                "(META_CLOUD_ACCESS_TOKEN / META_CLOUD_PHONE_NUMBER_ID) no servidor."
            )
        cfg.envios_cliente_ativos = ativo
        fields.append("envios_cliente_ativos")
        if (
            ativo
            and cfg.provider == WhatsAppIntegracaoConfig.PROVIDER_ZAPI
            and _credenciais_zapi_ok()
            and (
                _credenciais_whatsatende_cliente_ok() or credenciais_meta_cloud_ok()
            )
        ):
            cfg.provider = WhatsAppIntegracaoConfig.PROVIDER_HYBRID
            if "provider" not in fields:
                fields.append("provider")

    if numero_equipe_label is not None:
        cfg.numero_equipe_label = str(numero_equipe_label or "").strip()[:32]
        fields.append("numero_equipe_label")
    if numero_cliente_label is not None:
        cfg.numero_cliente_label = str(numero_cliente_label or "").strip()[:32]
        fields.append("numero_cliente_label")

    cfg.atualizado_por = user
    cfg.save(update_fields=list(dict.fromkeys(fields)))
    clear_whatsapp_provider_cache()
    return cfg

def _credenciais_meta_ok() -> bool:
    return bool(
        (getattr(settings, "META_CLOUD_ACCESS_TOKEN", os.environ.get("META_CLOUD_ACCESS_TOKEN", "")) or "").strip()
        and (getattr(settings, "META_CLOUD_PHONE_NUMBER_ID", os.environ.get("META_CLOUD_PHONE_NUMBER_ID", "")) or "").strip()
    )

def credenciais_meta_cloud_ok() -> bool:
    """Token de system user + phone_number_id — mínimos para POST /messages."""
    return _credenciais_meta_ok()

def backend_cliente_efetivo() -> str:
    """Backend real dos envios a cliente: meta | whatsatende_b | bloqueado."""
    from crm_app.services.whatsapp.factory import PURPOSE_CLIENTE, resolve_backend_for_purpose

    if not canal_cliente_pronto():
        return "bloqueado"
    backend, _ = resolve_backend_for_purpose(get_active_whatsapp_provider_name(), PURPOSE_CLIENTE)
    return "meta" if backend == "meta" else "whatsatende_b"
