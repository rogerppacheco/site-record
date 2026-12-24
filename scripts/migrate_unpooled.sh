#!/bin/sh
# Migrations exigem sessão dedicada — não usar PgBouncer (modo transaction).
# Protegido por pg_advisory_lock quando conectado ao Postgres para evitar corrida
# no boot simultâneo de múltiplos serviços (ex.: site-record + site-record-webhook).
set -e

TARGET_URL="${DATABASE_UNPOOLED_URL:-${DATABASE_URL:-}}"
if [ -n "${DATABASE_UNPOOLED_URL:-}" ]; then
  echo "[MIGRATE] Usando DATABASE_UNPOOLED_URL (Postgres direto + advisory lock)"
else
  echo "[MIGRATE] DATABASE_UNPOOLED_URL ausente — usando DATABASE_URL"
fi

if [ -n "${TARGET_URL}" ]; then
  DATABASE_URL="${TARGET_URL}" python - "$@" <<'PY'
import os, subprocess, sys

url = os.environ.get("DATABASE_URL", "")
args = sys.argv[1:]
lock_id = 73910421  # lock exclusivo de migrations do site-record

conn = None
if url.startswith(("postgres://", "postgresql://")):
    try:
        import psycopg2
        conn = psycopg2.connect(url)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_id,))
        print("[MIGRATE] pg_advisory_lock adquirido", flush=True)
    except Exception as exc:
        print(f"[MIGRATE] aviso advisory_lock indisponivel ({exc.__class__.__name__}), prosseguindo...", flush=True)
        conn = None

try:
    rc = subprocess.call([sys.executable, "manage.py", "migrate", *args])
    sys.exit(rc)
finally:
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
PY
else
  python manage.py migrate "$@"
fi
