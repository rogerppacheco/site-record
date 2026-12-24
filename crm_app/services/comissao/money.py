# -*- coding: utf-8 -*-
"""Helpers monetários em Decimal e normalização de O.S. para a folha de comissão."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_CENTAVO = Decimal('0.01')


_ZERO = Decimal('0')


def _to_decimal(valor, default: Decimal = _ZERO) -> Decimal:
    """Converte valor monetário para Decimal evitando ruído binário de float."""
    if valor is None or isinstance(valor, bool):
        return default
    if isinstance(valor, Decimal):
        return valor
    try:
        return Decimal(str(valor))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _quantize_money(valor) -> Decimal:
    """Arredonda valor monetário para 2 casas decimais (ROUND_HALF_UP)."""
    return _to_decimal(valor).quantize(_CENTAVO, rounding=ROUND_HALF_UP)


def _to_float_money(valor) -> float:
    """Fronteira de saída JSON/Excel: quantiza em Decimal(0.01) e converte para float."""
    return float(_quantize_money(valor))


def _norm_os(val) -> str | None:
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    s = str(val).strip()
    # Remover prefixos comuns (OS-, OS, etc.) para cruzar com base churn
    for prefix in ('OS-', 'OS', 'os-', 'os'):
        if s.upper().startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):].strip()
            break
    if not s:
        return None
    return s.zfill(8) if len(s) <= 8 else s


def _norm_os_variantes(val) -> set:
    """Retorna variantes normalizadas da O.S. para match (com e sem zeros à esquerda)."""
    n = _norm_os(val)
    if not n:
        return set()
    return {n, n.lstrip('0') or '0'}


def _variantes_os(val) -> set:
    if val is None or (isinstance(val, str) and not str(val).strip()):
        return set()
    s = str(val).strip()
    for prefix in ('OS-', 'OS', 'os-', 'os'):
        if s.upper().startswith(prefix) and len(s) > len(prefix):
            s = s[len(prefix):].strip()
            break
    if s.endswith('.0') and s[:-2].isdigit():
        s = s[:-2]
    if not s:
        return set()
    n = s.zfill(8) if len(s) <= 8 else s
    return {n, n.lstrip('0') or '0'}


MULTA_RECOMPRA = Decimal('500')

