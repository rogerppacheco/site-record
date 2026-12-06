# Sessões PAP (storage state Playwright)

Este diretório guarda os arquivos `pap_session_<MATRICULA>.json` com cookies e tokens
de sessão do portal PAP Nio / V.tal.

## Segurança

- **Nunca** commite arquivos `*.json` desta pasta — eles contêm JWT e cookies ativos.
- O `.gitignore` bloqueia `pap_sessions/*.json`.
- Se um token já foi exposto no Git, invalide a sessão no PAP (novo login) ou remova o arquivo localmente.

## Desenvolvimento local

Por padrão as sessões ficam em `pap_sessions/` na raiz do projeto (`PAP_SESSIONS_DIR` não definido).

## Produção (Railway)

Há dois serviços relevantes:

| Serviço | Uso | Volume | Env |
|---|---|---|---|
| **site-record** | Consulta STATUS Esteira (thread no web) | `site-record-volume` → `/data/pap_sessions` | `PAP_SESSIONS_DIR=/data/pap_sessions` |
| **site-record-pap** | Worker PAP dedicado (WhatsApp/vender) | `site-record-pap-volume` → `/data/pap_sessions` | `PAP_SESSIONS_DIR=/data/pap_sessions` |

O `railway.toml` (web) e o `railway.pap.toml` (worker) documentam mount + env. Em produção isso já foi aplicado via CLI:

```bash
railway volume add --mount-path /data/pap_sessions   # no serviço linkado
railway variable set PAP_SESSIONS_DIR=/data/pap_sessions --service site-record
```

**Checklist se MFA voltar a pedir a cada lote:**

1. Confirme volume montado em `/data/pap_sessions` no serviço que **roda** a esteira (`site-record`).
2. Confirme `PAP_SESSIONS_DIR=/data/pap_sessions` nesse mesmo serviço.
3. Nos logs, após login OK: `Storage state preservado para reuso: pap_session_<MAT>.json`.
4. Redeploy só é necessário se volume/env acabaram de ser criados (a CLI de variável já dispara redeploy).

As sessões sobrevivem a redeploys sem precisar de MFA de novo enquanto o cookie Microsoft do dispositivo permanecer válido.
