"""Testes unitários para o lock singleton (pg_try_advisory_lock) e retry do scheduler."""
import os
import signal
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

import crm_app.scheduler as sched_mod
from crm_app.scheduler import (
    SCHEDULER_ADVISORY_LOCK_ID,
    _resolver_url_lock_scheduler,
    _wrap_scheduler_job,
    run_blocking_scheduler,
    scheduler_singleton_lock,
)


class SchedulerSingletonLockTest(SimpleTestCase):
    def test_sqlite_sem_unpooled_pula_graciosamente(self):
        with patch.dict(os.environ, {"DATABASE_UNPOOLED_URL": "", "DATABASE_URL": ""}, clear=False):
            self.assertEqual(_resolver_url_lock_scheduler(), "")
            with scheduler_singleton_lock() as acquired:
                self.assertTrue(acquired)

    def test_pgbouncer_sem_unpooled_nao_tenta_lock_de_sessao(self):
        fake_conn = MagicMock(vendor="postgresql")
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_UNPOOLED_URL": "",
                    "DATABASE_URL": "postgresql://u:p@pgbouncer.railway.internal:6432/railway",
                },
                clear=False,
            ),
            patch("django.db.connection", fake_conn),
        ):
            self.assertEqual(_resolver_url_lock_scheduler(), "")

    def test_adquire_e_libera_lock_em_conexao_unpooled(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (True,)
        mock_conn = MagicMock(closed=0)
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        with (
            patch.dict(
                os.environ,
                {"DATABASE_UNPOOLED_URL": "postgresql://u:p@postgres.internal:5432/railway"},
                clear=False,
            ),
            patch("psycopg2.connect", return_value=mock_conn) as mock_connect,
        ):
            with scheduler_singleton_lock(timeout_seconds=10, retry_interval=1) as acquired:
                self.assertTrue(acquired)
                self.assertIs(sched_mod._scheduler_lock_conn, mock_conn)

        self.assertIsNone(sched_mod._scheduler_lock_conn)
        mock_connect.assert_called_once()
        self.assertTrue(mock_conn.autocommit)
        calls = [c.args for c in mock_cursor.execute.call_args_list]
        self.assertEqual(
            calls,
            [
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
                ("SELECT pg_advisory_unlock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
            ],
        )
        mock_conn.close.assert_called_once()

    def test_retry_adquire_lock_quando_instancia_antiga_libera_no_rolling_deploy(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.side_effect = [(False,), (False,), (True,)]
        mock_conn = MagicMock(closed=0)
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        fake_clock = iter([100.0, 100.0, 105.0, 110.0])

        with (
            patch.dict(
                os.environ,
                {"DATABASE_UNPOOLED_URL": "postgresql://u:p@postgres.internal:5432/railway"},
                clear=False,
            ),
            patch("psycopg2.connect", return_value=mock_conn),
            patch("crm_app.scheduler.time.monotonic", side_effect=lambda: next(fake_clock)),
            patch("crm_app.scheduler.time.sleep") as mock_sleep,
        ):
            with scheduler_singleton_lock(timeout_seconds=90, retry_interval=5) as acquired:
                self.assertTrue(acquired)

        self.assertEqual(mock_sleep.call_count, 2)
        calls = [c.args for c in mock_cursor.execute.call_args_list]
        self.assertEqual(
            calls,
            [
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
                ("SELECT pg_advisory_unlock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
            ],
        )
        mock_conn.close.assert_called_once()

    def test_lock_ocupado_apos_timeout_retorna_false_e_comando_falha_com_command_error(self):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (False,)
        mock_conn = MagicMock(closed=0)
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        # Relógio avança além do timeout (10s) na 2ª checagem
        fake_clock = iter([100.0, 100.0, 115.0])

        with (
            patch.dict(
                os.environ,
                {"DATABASE_UNPOOLED_URL": "postgresql://u:p@postgres.internal:5432/railway"},
                clear=False,
            ),
            patch("psycopg2.connect", return_value=mock_conn),
            patch("crm_app.scheduler.time.monotonic", side_effect=lambda: next(fake_clock)),
            patch("crm_app.scheduler.time.sleep") as mock_sleep,
            patch("crm_app.scheduler.create_scheduler") as mock_create,
        ):
            resultado = run_blocking_scheduler(lock_timeout_seconds=10, lock_retry_interval=5)

        self.assertFalse(resultado)
        mock_sleep.assert_called_once_with(5.0)
        mock_create.assert_not_called()
        calls = [c.args for c in mock_cursor.execute.call_args_list]
        self.assertEqual(
            calls,
            [
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
                ("SELECT pg_try_advisory_lock(%s)", (SCHEDULER_ADVISORY_LOCK_ID,)),
            ],
        )
        mock_conn.close.assert_called_once()

        # Management command não pode encerrar com exit 0 quando run_blocking_scheduler retorna False
        with patch("crm_app.scheduler.run_blocking_scheduler", return_value=False):
            with self.assertRaises(CommandError):
                call_command("run_scheduler")

    def test_wrap_scheduler_job_aborta_e_sinaliza_sigterm_se_conexao_do_lock_caiu(self):
        executed = []

        @_wrap_scheduler_job
        def job_critico():
            executed.append(True)

        fake_closed_conn = MagicMock(closed=1)
        with (
            patch.object(sched_mod, "_scheduler_lock_conn", fake_closed_conn),
            patch("crm_app.scheduler.os.kill") as mock_kill,
        ):
            job_critico()

        self.assertEqual(executed, [])
        mock_kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
