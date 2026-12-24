#!/usr/bin/env python3
"""Retencao segura em lotes para evolution."Message" (PostgreSQL unpooled).

Uso:
  python scripts/purge_evolution_messages.py --days 90 --dry-run
  python scripts/purge_evolution_messages.py --days 90 --execute
  python scripts/purge_evolution_messages.py --days 60 --batch-size 5000 --sleep 0.25 --dry-run

Regras de seguranca:
  - Exige DATABASE_UNPOOLED_URL (nunca usa PgBouncer em transaction pooling).
  - Opera em autocommit=True com lotes pequenos + pausa configuravel entre lotes.
  - Verifica EXPLAIN antes do loop para confirmar uso de idx_message_instance_ts.
  - Nunca imprime URLs, credenciais ou conteudo de mensagens (PII).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from typing import List, Tuple
from urllib.parse import urlparse


def _resolver_url_unpooled() -> str:
    url = (os.environ.get("DATABASE_UNPOOLED_URL") or "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_UNPOOLED_URL nao definida. Recusando executar purge sem conexao direta unpooled."
        )
    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise RuntimeError("DATABASE_UNPOOLED_URL invalida (esquema esperado: postgres/postgresql).")
    host = (parsed.hostname or "").lower()
    if "pgbouncer" in host:
        raise RuntimeError(
            "DATABASE_UNPOOLED_URL aponta para PgBouncer; use conexao direta ao Postgres."
        )
    return url


def _formatar_host_seguro(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or "?"
    port = parsed.port or 5432
    db = (parsed.path or "").lstrip("/") or "?"
    return f"{host}:{port}/{db}"


def _checar_explain(cur, sample_instance_id: str, cutoff_epoch: int, batch_size: int) -> Tuple[bool, List[str]]:
    cur.execute(
        """
        EXPLAIN (FORMAT TEXT)
        SELECT id
        FROM evolution."Message"
        WHERE "instanceId" = %s
          AND "messageTimestamp" < %s
        ORDER BY "messageTimestamp" ASC
        LIMIT %s
        """,
        (sample_instance_id, cutoff_epoch, batch_size),
    )
    lines = [row[0] for row in cur.fetchall()]
    uses_idx = any("idx_message_instance_ts" in ln for ln in lines)
    return uses_idx, lines


def _coletar_metricas_tabela(cur) -> dict:
    cur.execute(
        """
        SELECT
          pg_size_pretty(pg_total_relation_size('evolution."Message"')) AS total_size,
          pg_size_pretty(pg_relation_size('evolution."Message"')) AS table_size,
          pg_size_pretty(pg_indexes_size('evolution."Message"')) AS indexes_size,
          pg_total_relation_size('evolution."Message"') AS total_bytes,
          n_live_tup,
          n_dead_tup,
          last_autovacuum,
          last_autoanalyze
        FROM pg_stat_user_tables
        WHERE schemaname = 'evolution' AND relname = 'Message'
        """
    )
    row = cur.fetchone()
    if not row:
        return {}
    return {
        "total_size": row[0],
        "table_size": row[1],
        "indexes_size": row[2],
        "total_bytes": row[3],
        "n_live_tup": row[4],
        "n_dead_tup": row[5],
        "last_autovacuum": str(row[6]) if row[6] else None,
        "last_autoanalyze": str(row[7]) if row[7] else None,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Purge seguro em lotes de evolution."Message" por janela de retencao.'
    )
    parser.add_argument("--days", type=int, default=90, help="Dias de retencao a preservar (padrao: 90).")
    parser.add_argument(
        "--cutoff-epoch",
        type=int,
        default=None,
        help="Timestamp Unix (segundos) explicito de corte; sobrescreve --days.",
    )
    parser.add_argument("--batch-size", type=int, default=5000, help="Linhas por lote DELETE (padrao: 5000).")
    parser.add_argument("--sleep", type=float, default=0.25, help="Pausa em segundos entre lotes (padrao: 0.25).")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Somente leitura: mostra plano e contagem por instancia.")
    mode.add_argument("--execute", action="store_true", help="Executa o DELETE em lotes com autocommit.")
    parser.add_argument(
        "--allow-seqscan",
        action="store_true",
        help="Permite continuar mesmo se o EXPLAIN nao mostrar idx_message_instance_ts (nao recomendado).",
    )
    args = parser.parse_args(argv)

    if args.days < 1 and args.cutoff_epoch is None:
        parser.error("--days deve ser >= 1")
    if args.batch_size < 100 or args.batch_size > 50000:
        parser.error("--batch-size deve estar entre 100 e 50000")
    if args.sleep < 0:
        parser.error("--sleep deve ser >= 0")

    cutoff_epoch = (
        int(args.cutoff_epoch)
        if args.cutoff_epoch is not None
        else int(time.time()) - int(args.days) * 86400
    )

    url = _resolver_url_unpooled()
    import psycopg2

    conn = psycopg2.connect(
        url,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
        application_name="purge_evolution_messages",
    )
    conn.autocommit = True

    try:
        with conn.cursor() as cur:
            print(f"[PURGE] Conexao unpooled: {_formatar_host_seguro(url)} (autocommit=True)", flush=True)
            print(
                f"[PURGE] Modo={'EXECUTE' if args.execute else 'DRY-RUN'} | days={args.days} "
                f"| cutoff_epoch={cutoff_epoch} | batch_size={args.batch_size} | sleep={args.sleep}s",
                flush=True,
            )

            pre_stats = _coletar_metricas_tabela(cur)
            print(f"[PURGE] Estado pre-execucao: {pre_stats}", flush=True)

            cur.execute(
                """
                SELECT "instanceId",
                       COUNT(*) AS total_inst,
                       COUNT(*) FILTER (WHERE "messageTimestamp" < %s) AS alvo_inst
                FROM evolution."Message"
                GROUP BY "instanceId"
                ORDER BY alvo_inst DESC, "instanceId"
                """,
                (cutoff_epoch,),
            )
            instancias = cur.fetchall()
            total_geral = sum(r[1] for r in instancias)
            total_alvo = sum(r[2] for r in instancias)

            cur.execute(
                """
                SELECT COUNT(*)
                FROM evolution."Media" me
                JOIN evolution."Message" m ON m.id = me."messageId"
                WHERE m."messageTimestamp" < %s
                """,
                (cutoff_epoch,),
            )
            media_alvo = cur.fetchone()[0]

            cur.execute(
                """
                SELECT COUNT(*)
                FROM evolution."MessageUpdate" mu
                JOIN evolution."Message" m ON m.id = mu."messageId"
                WHERE m."messageTimestamp" < %s
                """,
                (cutoff_epoch,),
            )
            msg_update_alvo = cur.fetchone()[0]

            print(
                f"[PURGE] Resumo alvo: instancias={len(instancias)} | total_atual={total_geral:,} "
                f"| a_remover={total_alvo:,} | restante_previsto={total_geral - total_alvo:,} "
                f"| Media_CASCADE={media_alvo:,} | MessageUpdate_CASCADE={msg_update_alvo:,}",
                flush=True,
            )
            for inst_id, tot_i, alvo_i in instancias:
                print(
                    f"  - instanceId={inst_id} | total={tot_i:>9,} | alvo={alvo_i:>9,} | manter={tot_i - alvo_i:>9,}",
                    flush=True,
                )

            sample_inst = next((r[0] for r in instancias if r[2] > 0), instancias[0][0] if instancias else None)
            if sample_inst:
                uses_idx, plan_lines = _checar_explain(cur, sample_inst, cutoff_epoch, args.batch_size)
                print(f"[PURGE] EXPLAIN (instanceId={sample_inst}) usa idx_message_instance_ts={uses_idx}:", flush=True)
                for ln in plan_lines:
                    print(f"    {ln}", flush=True)
                if not uses_idx and not args.allow_seqscan:
                    print(
                        "[PURGE] ABORTADO: EXPLAIN nao utilizou idx_message_instance_ts "
                        "(passe --allow-seqscan se realmente desejar continuar).",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 2

            if args.dry_run:
                print("[PURGE] DRY-RUN concluido — nenhuma linha foi modificada.", flush=True)
                return 0

            # === MODO EXECUTE ===
            t_start = time.monotonic()
            total_deleted = 0
            total_batches = 0

            for inst_id, _tot_i, alvo_i in instancias:
                if alvo_i <= 0:
                    continue
                inst_deleted = 0
                inst_batches = 0
                t_inst = time.monotonic()
                while True:
                    t_b = time.monotonic()
                    cur.execute(
                        """
                        WITH alvo AS (
                            SELECT id
                            FROM evolution."Message"
                            WHERE "instanceId" = %s
                              AND "messageTimestamp" < %s
                            ORDER BY "messageTimestamp" ASC
                            LIMIT %s
                        )
                        DELETE FROM evolution."Message" m
                        USING alvo
                        WHERE m.id = alvo.id
                        """,
                        (inst_id, cutoff_epoch, args.batch_size),
                    )
                    deleted = cur.rowcount or 0
                    dt_b = time.monotonic() - t_b
                    if deleted == 0:
                        break
                    inst_deleted += deleted
                    inst_batches += 1
                    total_deleted += deleted
                    total_batches += 1
                    if inst_batches == 1 or inst_batches % 10 == 0 or deleted < args.batch_size:
                        print(
                            f"  [DEL] inst={inst_id} | lote={inst_batches:3d} | +{deleted:5d} "
                            f"| inst_acum={inst_deleted:>9,}/{alvo_i:,} | {dt_b*1000:6.1f}ms",
                            flush=True,
                        )
                    if deleted < args.batch_size:
                        break
                    if args.sleep > 0:
                        time.sleep(args.sleep)

                print(
                    f"[PURGE] Instancia concluida: {inst_id} | lotes={inst_batches} "
                    f"| apagadas={inst_deleted:,} | tempo={time.monotonic() - t_inst:.1f}s",
                    flush=True,
                )

            elapsed = time.monotonic() - t_start
            cur.execute('SELECT COUNT(*) FROM evolution."Message"')
            restante_real = cur.fetchone()[0]

            post_stats = _coletar_metricas_tabela(cur)

            # Estimativa para corte futuro de 60 dias (read-only)
            cutoff_60 = int(time.time()) - 60 * 86400
            cur.execute(
                'SELECT COUNT(*) FROM evolution."Message" WHERE "messageTimestamp" < %s',
                (cutoff_60,),
            )
            alvo_60d = cur.fetchone()[0]

            # Checar bloqueios/atividade ativa na tabela evolution."Message"
            cur.execute(
                """
                SELECT COUNT(*) FILTER (WHERE NOT l.granted) AS waiting_locks,
                       COUNT(*) FILTER (WHERE a.state = 'active' AND l.pid <> pg_backend_pid()) AS other_active
                FROM pg_locks l
                LEFT JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE l.relation = 'evolution."Message"'::regclass
                """
            )
            locks_row = cur.fetchone()

            print("\n[PURGE] === RESUMO FINAL ===", flush=True)
            print(
                f"  Total removido     : {total_deleted:,} linhas em {total_batches} lotes ({elapsed:.1f}s)",
                flush=True,
            )
            print(f"  Total restante     : {restante_real:,} linhas", flush=True)
            print(f"  Estimativa Fase 2  : {alvo_60d:,} linhas elegiveis para corte de 60 dias", flush=True)
            print(f"  Locks na tabela    : waiting={locks_row[0]} | other_active={locks_row[1]}", flush=True)
            print(f"  Estado pos-execucao: {post_stats}", flush=True)
            return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
