#!/bin/sh
# Migrations exigem sessão dedicada — não usar PgBouncer (modo transaction).
# Usa pg_advisory_lock(73910421) na MESMA conexão/sessão Postgres que executa o
# migrate (evita corrida no boot simultâneo de site-record + site-record-webhook).
set -e

TARGET_URL="${DATABASE_UNPOOLED_URL:-${DATABASE_URL:-}}"
if [ -n "${DATABASE_UNPOOLED_URL:-}" ]; then
  echo "[MIGRATE] Usando DATABASE_UNPOOLED_URL (Postgres direto + advisory lock na mesma sessão)"
else
  echo "[MIGRATE] DATABASE_UNPOOLED_URL ausente — usando DATABASE_URL"
fi

if [ -n "${TARGET_URL}" ]; then
  DATABASE_URL="${TARGET_URL}" python - "$@" <<'PY'
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "gestao_equipes.settings")

import django
django.setup()

from django.core.management import call_command
from django.db import connection

LOCK_ID = 73910421
locked = False
try:
    if connection.vendor == "postgresql":
        connection.ensure_connection()
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", [LOCK_ID])
        locked = True
        print("[MIGRATE] pg_advisory_lock adquirido na mesma sessão Postgres", flush=True)
    call_command("migrate", *sys.argv[1:])
finally:
    if locked:
        try:
            with connection.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", [LOCK_ID])
            print("[MIGRATE] pg_advisory_unlock liberado", flush=True)
        except Exception:
            pass
    connection.close()
PY
else
  python manage.py migrate "$@"
fi
