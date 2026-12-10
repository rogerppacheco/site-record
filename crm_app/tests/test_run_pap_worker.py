from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from crm_app.management.commands.run_pap_worker import (
    Command,
    _TIMEOUTS_SEGUIDOS_PARA_RESTART,
    _timeout_job_segundos,
)


class PapWorkerTimeoutTests(SimpleTestCase):
    def test_timeouts_default_cobrem_um_mfa(self) -> None:
        self.assertEqual(_timeout_job_segundos("status_online"), 420)
        self.assertEqual(_timeout_job_segundos("consulta_pedido"), 420)
        self.assertEqual(_timeout_job_segundos("analise_credito"), 480)
        self.assertEqual(_timeout_job_segundos("link_pagamento"), 420)

    def test_primeiro_timeout_nao_encerra_worker(self) -> None:
        cmd = Command()
        cmd._running = True
        job = SimpleNamespace(id=99, tipo="status_online")

        with (
            patch(
                "crm_app.management.commands.run_pap_worker.force_close_db_connections"
            ),
            patch(
                "crm_app.management.commands.run_pap_worker.retry_on_db_connection_error",
                side_effect=[
                    {"processando_requeued": 0},  # startup recuperar
                    {"processando_requeued": 0},  # loop recuperar
                    job,  # reivindicar
                ],
            ),
            patch.object(cmd, "_processar_com_timeout", return_value=True),
            patch(
                "crm_app.management.commands.run_pap_worker.checar_config_outbound",
                return_value=[],
            ),
            patch(
                "crm_app.management.commands.run_pap_worker.time.sleep",
                side_effect=lambda *_a, **_k: setattr(cmd, "_running", False),
            ),
            patch.object(cmd, "stdout", Mock()),
            patch.object(cmd, "stderr", Mock()),
            patch.object(cmd, "style", Mock(SUCCESS=lambda s: s, ERROR=lambda s: s, WARNING=lambda s: s)),
        ):
            # Não deve propagar SystemExit no 1º timeout.
            cmd.handle()

        self.assertEqual(_TIMEOUTS_SEGUIDOS_PARA_RESTART, 3)
