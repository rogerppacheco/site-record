# -*- coding: utf-8 -*-
"""Mapeamento de planos, bandas, faixas de comissão e estimativa de vendas instaladas."""
from datetime import date, datetime

from .money import _ZERO, _to_decimal, _to_float_money

CHAVES_PLANO = [
    '500MB_PAP',
    '600MB_PAP',
    '600MB_ESP_PAP',
    '700MB_PAP',
    '800MB_PAP',
    '1GB_PAP',
    '500MB_CNPJ',
    '600MB_CNPJ',
    '600MB_ESP_CNPJ',
    '700MB_CNPJ',
    '800MB_CNPJ',
    '1GB_CNPJ',
]


LABELS_CHAVE_PLANO = {
    '500MB_PAP': '500MB PAP',
    '600MB_PAP': '600MB PAP',
    '600MB_ESP_PAP': '600MB Cidade Especial PAP',
    '700MB_PAP': '700MB PAP',
    '800MB_PAP': '800MB PAP',
    '1GB_PAP': '1GB PAP',
    '500MB_CNPJ': '500MB CNPJ',
    '600MB_CNPJ': '600MB CNPJ',
    '600MB_ESP_CNPJ': '600MB Cidade Especial CNPJ',
    '700MB_CNPJ': '700MB CNPJ',
    '800MB_CNPJ': '800MB CNPJ',
    '1GB_CNPJ': '1GB CNPJ',
}


_CHAVE_PARA_LEGADO = {
    '600MB_PAP': '500MB_PAP',
    '600MB_ESP_PAP': '500MB_PAP',
    '600MB_CNPJ': '500MB_CNPJ',
    '600MB_ESP_CNPJ': '500MB_CNPJ',
    # Sem coluna manual 800MB: fallback temporário na coluna 700MB.
    '800MB_PAP': '700MB_PAP',
    '800MB_CNPJ': '700MB_CNPJ',
}


_BANDA_POR_VELOCIDADE_MBPS = {
    400: '400MB',
    500: '500MB',
    600: '600MB',
    700: '700MB',
    800: '800MB',
    900: '900MB',
    1000: '1GB',
}


INICIO_PLANOS_NOVOS_COMISSAO = date(2026, 10, 1)


def _banda_por_nome(nome) -> str | None:
    if not nome or not isinstance(nome, str):
        return None
    n = nome.upper().replace(' ', '')
    if '400' in n:
        return '400MB'
    if '500' in n:
        return '500MB'
    if '600' in n:
        return '600MB'
    if '700' in n:
        return '700MB'
    if '800' in n:
        return '800MB'
    if '900' in n:
        return '900MB'
    if '1GB' in n or '1G' in n:
        return '1GB'
    return None


def _plano_nome_to_banda(plano_ou_nome):
    """
    Banda do plano (ex.: 600MB). Aceita o nome ou o objeto Plano.

    Com Plano, o nome tem prioridade (preserva a classificação dos planos já
    pagos) e `gdp_velocidade_mbps` cobre nomes sem velocidade reconhecível.
    """
    if plano_ou_nome is None or isinstance(plano_ou_nome, str):
        return _banda_por_nome(plano_ou_nome)
    banda = _banda_por_nome(getattr(plano_ou_nome, 'nome', None))
    if banda:
        return banda
    velocidade = getattr(plano_ou_nome, 'gdp_velocidade_mbps', None)
    if isinstance(velocidade, int):
        return _BANDA_POR_VELOCIDADE_MBPS.get(velocidade)
    return None


def _banda_legado_comissao(banda: str | None) -> str | None:
    """
    Normaliza banda para colunas legadas das faixas (500/700/1GB).

    Grade GDP atual: 600/700/800/1GB têm linha própria na folha.
    Apenas bandas sem coluna (400→500, 900→800) ainda herdam degrau vizinho.
    """
    if not banda:
        return None
    if banda == '400MB':
        return '500MB'
    if banda == '600MB':
        # Colunas legadas manuais ainda usam 500MB; a folha já tem linha 600MB.
        return '500MB'
    if banda == '900MB':
        return '800MB'
    return banda


def chave_legado_lookup(chave: str | None) -> str | None:
    """Converte chave de exibição (ex.: 600MB_ESP_PAP) para coluna legada da matriz."""
    if not chave:
        return None
    return _CHAVE_PARA_LEGADO.get(chave, chave)


def data_instalacao_efetiva_folha(venda):
    """
    Data de instalação usada na folha (OSAB + física no cliente):
    - OSAB e física preenchidas → data física (no cliente)
    - Só OSAB → OSAB
    - Só física → física
    """
    osab = getattr(venda, 'data_instalacao', None)
    fis = getattr(venda, 'data_instalacao_fisica', None)
    if osab and fis:
        return fis
    if osab:
        return osab
    return fis


def _coerce_data_comissao(valor):
    """Aceita date/datetime. Ignora MagicMock e outros objetos sem data real."""
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    return None


def data_referencia_regra_plano(venda):
    """
    Data que decide se a venda usa o catálogo novo ou as colunas antigas.
    Prioridade igual à folha: instalação efetiva, depois pedido.
    """
    if venda is None:
        return None
    anotada = _coerce_data_comissao(getattr(venda, 'data_folha_comissao', None))
    if anotada:
        return anotada
    osab = _coerce_data_comissao(getattr(venda, 'data_instalacao', None))
    fisica = _coerce_data_comissao(getattr(venda, 'data_instalacao_fisica', None))
    if osab and fisica:
        return fisica
    if osab or fisica:
        return osab or fisica
    return (
        _coerce_data_comissao(getattr(venda, 'data_pedido', None))
        or _coerce_data_comissao(getattr(venda, 'data_criacao', None))
    )


def comissao_aplica_planos_novos(venda) -> bool:
    """True a partir de 01/10/2026. Sem data, mantém o catálogo novo (operação atual)."""
    if venda is None:
        return True
    ref = data_referencia_regra_plano(venda)
    if ref is None:
        return True
    return ref >= INICIO_PLANOS_NOVOS_COMISSAO


def plano_tipo_to_chave(
    plano_ou_nome,
    tipo_cliente,
    *,
    venda=None,
    cidades_especiais_cache=None,
):
    """
    Retorna a chave de exibição na folha (ex.: 600MB_ESP_PAP, 800MB_PAP).

    - 600MB em cidade de oferta especial → 600MB_ESP_*
    - 600/700/800/1GB → linha própria (grade GDP)
    - 400MB agrega em 500MB_*; 900MB agrega em 800MB_*
    """
    banda_real = _plano_nome_to_banda(plano_ou_nome)
    if not banda_real:
        return None
    sufixo = 'PAP' if tipo_cliente == 'CPF' else 'CNPJ'

    if banda_real == '600MB':
        from crm_app.services.comissao_cidade_especial_service import (
            venda_em_cidade_oferta_especial,
        )
        if venda is not None and venda_em_cidade_oferta_especial(
            venda, cache=cidades_especiais_cache,
        ):
            chave = f'600MB_ESP_{sufixo}'
        else:
            chave = f'600MB_{sufixo}'
        return chave if chave in CHAVES_PLANO else None

    if banda_real == '900MB':
        chave = f'800MB_{sufixo}'
        return chave if chave in CHAVES_PLANO else None

    if banda_real in ('500MB', '700MB', '800MB', '1GB'):
        chave = f'{banda_real}_{sufixo}'
        return chave if chave in CHAVES_PLANO else None

    banda = _banda_legado_comissao(banda_real)
    if not banda:
        return None
    chave = f'{banda}_{sufixo}'
    return chave if chave in CHAVES_PLANO else None


def chave_linha_folha(
    venda,
    tipo_cliente,
    *,
    cidades_especiais_cache=None,
    chave_banda: str | None = None,
) -> str | None:
    """
    Linha da tabela da folha.

    A partir de 01/10/2026 segue a grade GDP 500/600/700/800/1GB.
    Antes disso, cada plano cadastrado fica na própria linha, para o valor
    unitário não misturar produtos da mesma velocidade (ex.: 1GB e 1GB SEM MESH).
    """
    if chave_banda is None:
        chave_banda = plano_tipo_to_chave(
            getattr(venda, 'plano', None),
            tipo_cliente,
            venda=venda,
            cidades_especiais_cache=cidades_especiais_cache,
        )
    if venda is None or comissao_aplica_planos_novos(venda):
        return chave_banda
    plano = getattr(venda, 'plano', None)
    plano_id = getattr(plano, 'id', None) or getattr(venda, 'plano_id', None)
    if not isinstance(plano_id, int):
        return chave_banda
    sufixo = 'PAP' if tipo_cliente == 'CPF' else 'CNPJ'
    especial = 'ESP_' if chave_banda and '_ESP_' in chave_banda else ''
    return f'plano_{plano_id}_{especial}{sufixo}'


def label_linha_folha(chave, venda=None, tipo_cliente: str | None = None) -> str:
    """Rótulo da linha. Nos meses antigos usa o nome do plano cadastrado."""
    if chave in LABELS_CHAVE_PLANO:
        return LABELS_CHAVE_PLANO[chave]
    if venda is not None and isinstance(chave, str) and chave.startswith('plano_'):
        nome = label_plano_folha(venda, tipo_cliente)
        if '_ESP_' in chave:
            if nome.endswith(' PAP'):
                return nome[:-4] + ' Cidade Especial PAP'
            if nome.endswith(' CNPJ'):
                return nome[:-5] + ' Cidade Especial CNPJ'
        return nome
    return LABELS_CHAVE_PLANO.get(chave, str(chave or ''))


def _sufixo_tipo_cliente(tipo_cliente: str) -> str:
    return 'PAP' if tipo_cliente == 'CPF' else 'CNPJ'


def chave_agrupamento_folha(venda, tipo_cliente: str | None = None) -> str:
    """Agrupa a folha pelo plano cadastrado, não pela grade fixa 500/700/1GB."""
    if tipo_cliente is None:
        from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

        tipo_cliente = tipo_cliente_comissao(venda)
    sufixo = _sufixo_tipo_cliente(tipo_cliente)
    plano = getattr(venda, 'plano', None)
    plano_id = getattr(plano, 'id', None) or getattr(venda, 'plano_id', None)
    if plano_id:
        return f'plano_{int(plano_id)}_{sufixo}'
    return f'sem_plano_{sufixo}'


def label_plano_folha(venda, tipo_cliente: str | None = None) -> str:
    """Rótulo do resumo/extrato: nome do plano cadastrado + PAP/CNPJ."""
    if tipo_cliente is None:
        from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

        tipo_cliente = tipo_cliente_comissao(venda)
    sufixo = _sufixo_tipo_cliente(tipo_cliente)
    plano = getattr(venda, 'plano', None)
    nome = (getattr(plano, 'nome', None) or '').strip() or 'SEM PLANO'
    return f'{nome} {sufixo}'


def get_valor_from_faixa(regra_faixa, chave):
    """Retorna o valor decimal da regra de faixa para a chave (500MB_PAP, etc.)."""
    if not regra_faixa or not chave:
        return None
    chave_lookup = chave_legado_lookup(chave)
    m = {
        '500MB_PAP': regra_faixa.valor_500mb_pap,
        '700MB_PAP': regra_faixa.valor_700mb_pap,
        '1GB_PAP': regra_faixa.valor_1gb_pap,
        '500MB_CNPJ': regra_faixa.valor_500mb_cnpj,
        '700MB_CNPJ': regra_faixa.valor_700mb_cnpj,
        '1GB_CNPJ': regra_faixa.valor_1gb_cnpj,
    }
    v = m.get(chave_lookup)
    return float(v) if v is not None else None


def _normalizar_perfil_comissao_folha(valor: str | None) -> str | None:
    v = (valor or '').strip().upper()
    if not v:
        return None
    if v == 'SUPERVISOR':
        return 'Supervisor'
    if v == 'VENDEDOR':
        return 'Vendedor'
    return None


def resolver_perfil_comissao_consultor(consultor, config=None) -> str:
    """Perfil de comissão do consultor (usuário → config → padrão Vendedor)."""
    perfil_usuario = getattr(getattr(consultor, 'perfil', None), 'nome', None)
    perfil_resolvido = _normalizar_perfil_comissao_folha(perfil_usuario)
    if perfil_resolvido:
        return perfil_resolvido
    perfil_config = _normalizar_perfil_comissao_folha(getattr(config, 'perfil_comissao', None))
    if perfil_config:
        return perfil_config
    return 'Vendedor'


def carregar_faixa_adiantamento_regras_faixa(consultor=None, config=None, perfil: str | None = None):
    """
    Faixa de referência para adiantamento na esteira / exibição na folha.
    Usa o perfil do vendedor (Vendedor ou Supervisor), nunca a primeira faixa global.
    Prioridade: finalidade ADIANTAMENTO do perfil → menor faixa COMISSAO do perfil.
    """
    from crm_app.models import RegraComissaoFaixa

    if perfil is None and consultor is not None:
        perfil = resolver_perfil_comissao_consultor(consultor, config)

    if perfil:
        faixa_adiant = (
            RegraComissaoFaixa.objects.filter(
                finalidade='ADIANTAMENTO',
                perfil=perfil,
                vendedor__isnull=True,
            )
            .order_by('min_vendas', 'id')
            .first()
        )
        if faixa_adiant:
            return faixa_adiant
        faixa_comissao = (
            RegraComissaoFaixa.objects.filter(
                finalidade='COMISSAO',
                perfil=perfil,
                vendedor__isnull=True,
            )
            .order_by('min_vendas', 'id')
            .first()
        )
        if faixa_comissao:
            return faixa_comissao

    return RegraComissaoFaixa.objects.filter(finalidade='COMISSAO').order_by('id').first()


def get_valor_manual(config, chave, plano=None, matriz_cache=None, tipo_cliente: str | None = None):
    """Retorna valor manual do vendedor (por plano ou colunas legadas 500/700/1GB)."""
    if plano and config:
        from crm_app.services.comissao_matriz_service import get_valor_manual_vendedor_plano

        if tipo_cliente in ('CPF', 'CNPJ'):
            tipo = tipo_cliente
        elif chave:
            tipo = 'CPF' if str(chave).endswith('_PAP') else 'CNPJ'
        else:
            tipo = 'CPF'
        v_plano = get_valor_manual_vendedor_plano(config, plano, tipo, matriz_cache=matriz_cache)
        if v_plano is not None and v_plano > 0:
            return v_plano
    if not config or not chave:
        return None
    chave_lookup = chave_legado_lookup(chave) or chave
    m = {
        '500MB_PAP': getattr(config, 'valor_500mb_pap_manual', None),
        '700MB_PAP': getattr(config, 'valor_700mb_pap_manual', None),
        '1GB_PAP': getattr(config, 'valor_1gb_pap_manual', None),
        '500MB_CNPJ': getattr(config, 'valor_500mb_cnpj_manual', None),
        '700MB_CNPJ': getattr(config, 'valor_700mb_cnpj_manual', None),
        '1GB_CNPJ': getattr(config, 'valor_1gb_cnpj_manual', None),
    }
    v = m.get(chave_lookup)
    v_dec = _to_decimal(v)
    return _to_float_money(v_dec) if v is not None and v_dec > _ZERO else None


def resolver_valor_comissao_venda(
    plano,
    tipo_cliente: str,
    *,
    faixa_regra,
    config,
    usar_manual: bool,
    chave: str | None,
    matriz_cache=None,
    venda=None,
    cidades_especiais_cache=None,
) -> float | None:
    """Valor de comissão: cidade especial → célula do plano → coluna legada.

    Até 30/09/2026 a célula do plano vale quando está preenchida (1GB SEM MESH,
    por exemplo). Célula zerada ou vazia cai na coluna antiga: 600MB usa 500MB.
    """
    from crm_app.services.comissao_cidade_especial_service import resolver_valor_cidade_especial
    from crm_app.services.comissao_matriz_service import get_valor_faixa_plano

    valor_especial = resolver_valor_cidade_especial(
        plano,
        tipo_cliente,
        venda=venda,
        cache=cidades_especiais_cache,
    )
    if valor_especial is not None:
        return valor_especial

    if venda is not None and not comissao_aplica_planos_novos(venda):
        if usar_manual:
            valor_plano = get_valor_manual(
                config, chave, plano, matriz_cache=matriz_cache, tipo_cliente=tipo_cliente,
            )
            if valor_plano:
                return valor_plano
            chave_leg = chave_legado_lookup(chave) or chave
            return get_valor_manual(config, chave_leg, plano=None, matriz_cache=matriz_cache)
        if faixa_regra and plano:
            valor_plano = get_valor_faixa_plano(
                faixa_regra, plano, tipo_cliente, matriz_cache=matriz_cache,
            )
            if valor_plano:
                return valor_plano
        chave_leg = chave_legado_lookup(chave) or chave
        if faixa_regra and chave_leg:
            return get_valor_from_faixa(faixa_regra, chave_leg)
        return None

    if usar_manual:
        return get_valor_manual(
            config, chave, plano, matriz_cache=matriz_cache, tipo_cliente=tipo_cliente,
        )
    if faixa_regra and plano:
        v = get_valor_faixa_plano(faixa_regra, plano, tipo_cliente, matriz_cache=matriz_cache)
        if v is not None:
            return v
    if faixa_regra and chave:
        return get_valor_from_faixa(faixa_regra, chave)
    return None


def _safe_min_max_faixa(regra) -> tuple[int, int]:
    min_v = regra.min_vendas if getattr(regra, 'min_vendas', None) is not None else 0
    max_v = regra.max_vendas if getattr(regra, 'max_vendas', None) is not None else (10 ** 9)
    return int(min_v), int(max_v)


def encontrar_faixa_comissao(
    consultor,
    qtd_vendas: int,
    regras_faixa_perfil,
    regras_faixa_vendedor,
    config=None,
):
    """
    Resolve a faixa COMISSAO aplicável: regra individual do vendedor, depois perfil.
    Mesma prioridade usada na folha de pagamento.
    """
    vendedor_id = getattr(consultor, 'id', None)
    listas = []
    if vendedor_id is not None and regras_faixa_vendedor:
        listas = regras_faixa_vendedor.get(vendedor_id, []) or []
    qtd = int(qtd_vendas or 0)
    for regra in sorted(listas, key=lambda item: _safe_min_max_faixa(item)[0], reverse=True):
        min_v, max_v = _safe_min_max_faixa(regra)
        if min_v <= qtd <= max_v:
            return regra
    perfil = resolver_perfil_comissao_consultor(consultor, config)
    for regra in regras_faixa_perfil or []:
        if regra.perfil != perfil:
            continue
        min_v, max_v = _safe_min_max_faixa(regra)
        if min_v <= qtd <= max_v:
            return regra
    return None


def carregar_contexto_estimativa_comissao(ano: int | None = None, mes: int | None = None) -> dict:
    """Faixas COMISSAO, configs do mês e matriz faixa×plano para estimativa do dashboard."""
    from crm_app.performance_helpers import carregar_contexto_faixas_comissao
    from crm_app.services.comissao_matriz_service import MatrizComissaoCache

    ctx = carregar_contexto_faixas_comissao(ano, mes)
    config_ids = [c.id for c in (ctx.get('configs') or {}).values() if c]
    ctx['matriz_cache'] = MatrizComissaoCache.carregar(config_ids)
    return ctx


def estimar_comissao_instaladas_vendedor(
    vendedor,
    vendas_instaladas,
    *,
    ctx_faixas: dict,
    matriz_cache=None,
) -> float:
    """
    Estimativa de comissão do dashboard CRM, baseada nas instalações.

    Usa a mesma fonte da folha (faixa × plano / valores manuais), e não a
    tabela legado RegraComissao — que omitia planos novos e canais fora de PAP/TELAG.
    """
    from crm_app.performance_helpers import (
        _regras_aplicaveis_vendedor,
        encontrar_faixa_regra,
        perfil_comissao_do_consultor,
    )
    from crm_app.services.cnpj_mei_service import tipo_cliente_comissao
    from crm_app.services.comissao_cidade_especial_service import carregar_cidades_oferta_especial
    from crm_app.services.plano_comissao_service import get_valor_comissao_plano

    vendas = list(vendas_instaladas)
    config = (ctx_faixas.get('configs') or {}).get(getattr(vendedor, 'id', None))
    perfil = perfil_comissao_do_consultor(vendedor, config)
    regras = _regras_aplicaveis_vendedor(ctx_faixas, getattr(vendedor, 'id', None), perfil)
    faixa_regra = encontrar_faixa_regra(regras, len(vendas))
    usar_manual = bool(config and getattr(config, 'usar_valor_manual', False))
    cidades_cache = carregar_cidades_oferta_especial()

    total = _ZERO
    for venda in vendas:
        plano = getattr(venda, 'plano', None)
        if not plano:
            continue
        tipo_cliente = tipo_cliente_comissao(venda)
        chave = plano_tipo_to_chave(
            plano,
            tipo_cliente,
            venda=venda,
            cidades_especiais_cache=cidades_cache,
        )
        valor = resolver_valor_comissao_venda(
            plano,
            tipo_cliente,
            faixa_regra=faixa_regra,
            config=config,
            usar_manual=usar_manual,
            chave=chave,
            matriz_cache=matriz_cache,
            venda=venda,
            cidades_especiais_cache=cidades_cache,
        )
        if valor is None:
            valor = get_valor_comissao_plano(plano, tipo_cliente)
        total += _to_decimal(valor)
    return _to_float_money(total)


def estimar_comissao_instaladas(consultor, vendas, contexto: dict | None = None) -> float:
    """
    Soma a comissão configurada das vendas instaladas (faixas/matriz/cadastro do plano).

    Usado no card Comissão Estimada do dashboard de vendas. Não usa o modelo legado
    RegraComissao — a configuração vigente está em RegraComissaoFaixa.
    """
    from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

    vendas_list = list(vendas) if vendas is not None else []
    if not vendas_list:
        return 0.0
    if contexto is None:
        contexto = carregar_contexto_estimativa_comissao()

    config = (contexto.get('configs') or {}).get(getattr(consultor, 'id', None))
    faixa = encontrar_faixa_comissao(
        consultor,
        len(vendas_list),
        contexto.get('regras_perfil') or [],
        contexto.get('regras_vendedor') or {},
        config=config,
    )
    usar_manual = bool(config and getattr(config, 'usar_valor_manual', False))
    matriz_cache = contexto.get('matriz_cache')

    import crm_app.comissao_folha_service as _comissao_facade

    total = _ZERO
    for venda in vendas_list:
        tipo_cliente = tipo_cliente_comissao(venda)
        plano = getattr(venda, 'plano', None)
        chave = plano_tipo_to_chave(plano, tipo_cliente, venda=venda)
        valor = _comissao_facade.resolver_valor_comissao_venda(
            plano,
            tipo_cliente,
            faixa_regra=faixa,
            config=config,
            usar_manual=usar_manual,
            chave=chave,
            matriz_cache=matriz_cache,
            venda=venda,
        )
        total += _to_decimal(valor)
    return _to_float_money(total)

