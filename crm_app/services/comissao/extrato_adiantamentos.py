# -*- coding: utf-8 -*-
"""Cálculo de exibição de adiantamentos e linhas de comissão no extrato."""
from .money import _ZERO, _to_decimal, _to_float_money
from .planos_faixas import (
    get_valor_from_faixa,
    plano_tipo_to_chave,
    resolver_valor_comissao_venda,
)

def carregar_valores_adiantamento_esteira_lancamentos(vendedor_id: int | None = None) -> dict[int, float]:
    """Mapa venda_id → valor pago no adiantamento da esteira (instaladas / agendados)."""
    from crm_app.models import LancamentoFinanceiro

    origens_esteira = {'instaladas_comissao', 'esteira_sabado_agendados'}
    qs = LancamentoFinanceiro.objects.filter(tipo='ADIANTAMENTO_COMISSAO')
    if vendedor_id:
        qs = qs.filter(usuario_id=vendedor_id)

    mapa: dict[int, float] = {}
    for lanc in qs.only('valor', 'metadados', 'quantidade_vendas'):
        meta = lanc.metadados if isinstance(lanc.metadados, dict) else {}
        if meta.get('origem') not in origens_esteira:
            continue
        valores_por_venda = meta.get('valores_por_venda_id') or {}
        for vid, val in valores_por_venda.items():
            try:
                mapa[int(vid)] = float(val)
            except (TypeError, ValueError):
                continue
    return mapa


def valor_comissao_tabela_adiantamento(
    venda,
    faixa_adiantamento,
    chave,
    matriz_cache=None,
    cidades_especiais_cache=None,
):
    """Valor por venda: cidade especial → matriz faixa×plano → colunas legadas → comissao_base."""
    from crm_app.services.cnpj_mei_service import tipo_cliente_comissao
    from crm_app.services.comissao_cidade_especial_service import resolver_valor_cidade_especial
    from crm_app.services.comissao_matriz_service import get_valor_faixa_plano

    tipo = tipo_cliente_comissao(venda)
    valor_especial = resolver_valor_cidade_especial(
        venda.plano if venda else None,
        tipo,
        venda=venda,
        cache=cidades_especiais_cache,
    )
    if valor_especial is not None:
        return valor_especial
    if venda.plano and faixa_adiantamento:
        v_matriz = get_valor_faixa_plano(
            faixa_adiantamento, venda.plano, tipo, matriz_cache=matriz_cache,
        )
        if v_matriz is not None:
            return v_matriz
    if faixa_adiantamento and chave:
        v = get_valor_from_faixa(faixa_adiantamento, chave)
        if v is not None:
            return float(v)
    if venda.plano and venda.plano.comissao_base is not None:
        return float(venda.plano.comissao_base)
    return 0.0


def origem_adiantamento_comissao_venda(venda) -> str | None:
    """
    Classifica a origem do adiantamento quando a venda foi antecipada.
    None se não houver antecipação de comissão na folha.
    """
    from crm_app.services.adiantamento_sabado_service import comissao_ja_adiantada_venda

    sab_marcado = bool(getattr(venda, 'adiantamento_sabado_marcado', False))
    sab_quitado = bool(getattr(venda, 'adiantamento_sabado_quitado_em', None))

    if comissao_ja_adiantada_venda(venda):
        if sab_marcado and sab_quitado:
            return 'sabado_quitado_instalacao'
        if sab_marcado:
            return 'sabado'
        if sab_quitado:
            return 'sabado_quitado_instalacao'
        return 'esteira_comissao'

    if sab_marcado and not sab_quitado:
        return 'sabado_pendente'
    return None


def valor_adiantamento_exibicao_folha(
    venda,
    faixa_adiantamento,
    chave,
    origem=None,
    complemento_sabado: float | None = None,
    valores_esteira_lancamento: dict[int, float] | None = None,
    matriz_cache=None,
    cidades_especiais_cache=None,
):
    """
    Valor de comissão antecipada na folha/extrato.
    Adiantamento sábado: valor pago no sábado + complemento de faixa (se instalada).
    Adiantamento comissão (esteira): valor do lançamento ou faixa do perfil do vendedor.
    """
    if origem is None:
        origem = origem_adiantamento_comissao_venda(venda)
    if origem in ('sabado', 'sabado_quitado_instalacao', 'sabado_pendente'):
        from crm_app.services.adiantamento_sabado_service import (
            valor_pago_adiantamento_sabado_venda,
        )

        pago = valor_pago_adiantamento_sabado_venda(venda)
        pago_d = _to_decimal(pago)
        if pago_d > _ZERO:
            comp_d = _to_decimal(complemento_sabado)
            if comp_d != _ZERO and origem in ('sabado', 'sabado_quitado_instalacao'):
                return _to_float_money(pago_d + comp_d)
            if origem == 'sabado_pendente' or comp_d == _ZERO:
                return _to_float_money(pago_d)
            return _to_float_money(pago_d + comp_d)
    if origem == 'esteira_comissao':
        vid = getattr(venda, 'pk', None) or getattr(venda, 'id', None)
        if valores_esteira_lancamento and vid is not None:
            val_lanc = valores_esteira_lancamento.get(int(vid))
            val_lanc_d = _to_decimal(val_lanc)
            if val_lanc is not None and val_lanc_d > _ZERO:
                return _to_float_money(val_lanc_d)
    return valor_comissao_tabela_adiantamento(
        venda,
        faixa_adiantamento,
        chave,
        matriz_cache=matriz_cache,
        cidades_especiais_cache=cidades_especiais_cache,
    )


def label_tipo_comissao_extrato(base_tipo: str | None, origem_adiant: str | None = None) -> str:
    """Rótulo legível para coluna TIPO COMISSÃO do extrato."""
    base = (base_tipo or '').lower()
    if base == 'a_pagar':
        return 'A pagar'
    if base == 'churn':
        return 'Churn (desconto)'
    if base == 'referencia':
        if origem_adiant == 'sabado_pendente':
            return 'Referência — adiant. sábado'
        return 'Referência (tabela)'
    if base == 'antecipada':
        return {
            'esteira_comissao': 'Antecipada — comissão (esteira)',
            'sabado': 'Antecipada — sábado',
            'sabado_quitado_instalacao': 'Antecipada — sábado (quitado na instalação)',
            'sabado_pendente': 'Antecipada — sábado',
        }.get(origem_adiant or '', 'Antecipada — comissão (esteira)')
    return '—'


def valor_comissao_linha_extrato(
    venda,
    *,
    faixa_regra,
    faixa_adiantamento,
    config,
    usar_manual,
    instalada_na_folha=False,
    churn_m1=False,
    complemento_sabado: float | None = None,
    valores_esteira_lancamento: dict[int, float] | None = None,
    matriz_cache=None,
    cidades_especiais_cache=None,
):
    """
    Valor e tipo de comissão exibidos no extrato por venda.
    Retorna (valor float|None, rótulo tipo comissão, código base).
    """
    from crm_app.services.cnpj_mei_service import tipo_cliente_comissao
    from crm_app.services.adiantamento_sabado_service import (
        comissao_ja_adiantada_venda,
        valor_pago_adiantamento_sabado_venda,
    )

    chave = plano_tipo_to_chave(
        venda.plano,
        tipo_cliente_comissao(venda),
        venda=venda,
        cidades_especiais_cache=cidades_especiais_cache,
    )
    origem = origem_adiantamento_comissao_venda(venda)
    if not chave:
        val = None
        if origem in ('sabado', 'sabado_quitado_instalacao', 'sabado_pendente'):
            pago = valor_pago_adiantamento_sabado_venda(venda)
            pago_d = _to_decimal(pago)
            if pago_d > _ZERO:
                comp_d = _to_decimal(complemento_sabado)
                val = _to_float_money(pago_d + comp_d) if comp_d != _ZERO and origem != 'sabado_pendente' else _to_float_money(pago_d)
        base = 'antecipada' if comissao_ja_adiantada_venda(venda) else 'referencia'
        return val, label_tipo_comissao_extrato(base, origem), base

    tabela = valor_comissao_tabela_adiantamento(
        venda,
        faixa_adiantamento,
        chave,
        matriz_cache=matriz_cache,
        cidades_especiais_cache=cidades_especiais_cache,
    )
    val_adiant = valor_adiantamento_exibicao_folha(
        venda,
        faixa_adiantamento,
        chave,
        origem,
        complemento_sabado=complemento_sabado,
        valores_esteira_lancamento=valores_esteira_lancamento,
        matriz_cache=matriz_cache,
        cidades_especiais_cache=cidades_especiais_cache,
    )

    if churn_m1:
        vu = resolver_valor_comissao_venda(
            venda.plano,
            tipo_cliente_comissao(venda),
            faixa_regra=faixa_regra,
            config=config,
            usar_manual=usar_manual,
            chave=chave,
            matriz_cache=matriz_cache,
            venda=venda,
            cidades_especiais_cache=cidades_especiais_cache,
        )
        base = 'churn'
        return (_to_float_money(vu) if vu is not None else tabela), label_tipo_comissao_extrato(base, origem), base

    if instalada_na_folha:
        if comissao_ja_adiantada_venda(venda):
            base = 'antecipada'
            label = label_tipo_comissao_extrato(base, origem)
            comp_d = _to_decimal(complemento_sabado)
            if comp_d > _ZERO and origem in ('sabado', 'sabado_quitado_instalacao'):
                label = f'{label} (+ complemento faixa)'
            elif comp_d < _ZERO and origem in ('sabado', 'sabado_quitado_instalacao'):
                label = f'{label} (ajuste rebaixa faixa)'
            return val_adiant, label, base
        vu = resolver_valor_comissao_venda(
            venda.plano,
            tipo_cliente_comissao(venda),
            faixa_regra=faixa_regra,
            config=config,
            usar_manual=usar_manual,
            chave=chave,
            matriz_cache=matriz_cache,
            venda=venda,
            cidades_especiais_cache=cidades_especiais_cache,
        )
        if vu is not None:
            base = 'a_pagar'
            return _to_float_money(vu), label_tipo_comissao_extrato(base, origem), base
        base = 'referencia'
        return tabela, label_tipo_comissao_extrato(base, origem), base

    base = 'referencia'
    val_ref = val_adiant if origem == 'sabado_pendente' else tabela
    return val_ref, label_tipo_comissao_extrato(base, origem), base

