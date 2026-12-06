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

**Railway não permite o mesmo volume em dois serviços.** Por isso o código também
espelha cada `pap_session_*.json` no **cache Django** (tabela Postgres compartilhada).
Assim a esteira grava → o bot restaura no boot/login (e vice-versa), mesmo com discos
separados.

Opcional no mesmo container: `PAP_SESSIONS_FALLBACK_DIRS=/outro/path` (vírgula/`;`).

```bash
railway volume add --mount-path /data/pap_sessions   # no serviço linkado
railway variable set PAP_SESSIONS_DIR=/data/pap_sessions --service site-record
```

**Checklist se MFA voltar a pedir a cada lote:**

1. Confirme volume montado em `/data/pap_sessions` no serviço que **roda** a esteira (`site-record`).
2. Confirme `PAP_SESSIONS_DIR=/data/pap_sessions` nesse mesmo serviço.
3. Nos logs, ao iniciar: `Sessão encontrada para MAT` **ou** `Sem sessão — vai precisar MFA`.
4. Após login OK: `Storage state preservado para reuso` + `espelhada no cache compartilhado`.
5. No bot WhatsApp, se MFA pedir número: mensagem `PAP pediu Authenticator — número XX`.

## Renovação preventiva (MFA)

O worker `site-record-pap` (`run_pap_worker`), quando ocioso, faz health-check periódico
das sessões dos robôs BO livres (`PAP_SESSION_RENEW_INTERVAL_MINUTES`, default 45).
Se a Microsoft pedir Authenticator, o número vai ao CRM e ao WhatsApp em
`PAP_MFA_RENEW_WHATSAPP` (um ou mais números, vírgula).

Comando manual: `python manage.py renovar_sessoes_pap [--max N] [--force]`.

As sessões sobrevivem a redeploys sem precisar de MFA de novo enquanto o cookie Microsoft do dispositivo permanecer válido.
