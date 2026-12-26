"""Recalcula totais de SafraM10. Dry-run por padrão; não altera produção sem --aplicar."""
from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from crm_app.models import ContratoM10, SafraM10
from crm_app.services.qualidade_service import _contrato_elegivel_dinamico, _recalcular_totais_safra


class Command(BaseCommand):
    help = (
        "Recalcula SafraM10 e, com --revisar-elegivel, a flag elegivel_bonus. "
        "Sem --aplicar apenas simula."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--mes", default="", help="Safra YYYY-MM. Vazio = todas.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=True,
            help="Somente simula (padrão).",
        )
        parser.add_argument(
            "--aplicar",
            action="store_true",
            help="Persiste o recálculo. Sem esta flag nada é gravado.",
        )
        parser.add_argument(
            "--revisar-elegivel",
            action="store_true",
            help="Também revisa ContratoM10.elegivel_bonus.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        aplicar = bool(options.get("aplicar"))
        dry_run = not aplicar
        mes = (options.get("mes") or "").strip()
        revisar = bool(options.get("revisar_elegivel"))

        safras = SafraM10.objects.all().order_by("mes_referencia")
        if mes:
            if len(mes) != 7 or mes[4] != "-":
                raise CommandError("Use --mes YYYY-MM")
            safras = safras.filter(mes_referencia__startswith=mes)

        modo = "DRY-RUN" if dry_run else "APLICAR"
        self.stdout.write(f"[{modo}] safras={safras.count()} revisar_elegivel={revisar}")

        for safra in safras:
            chave = safra.mes_referencia.strftime("%Y-%m")
            totais = _recalcular_totais_safra(chave, persistir=aplicar)
            self.stdout.write(
                f"{chave} instalados={totais['total_instalados']} "
                f"ativos={totais['total_ativos']} elegiveis={totais['total_elegivel_bonus']}"
            )
            if not revisar:
                continue
            alterados = 0
            contratos = ContratoM10.objects.filter(safra=chave)
            for contrato in contratos.iterator():
                desejado = _contrato_elegivel_dinamico(contrato)
                if bool(contrato.elegivel_bonus) == desejado:
                    continue
                alterados += 1
                if aplicar:
                    ContratoM10.objects.filter(pk=contrato.pk).update(elegivel_bonus=desejado)
            self.stdout.write(f"{chave} elegivel_bonus_divergentes={alterados}")
