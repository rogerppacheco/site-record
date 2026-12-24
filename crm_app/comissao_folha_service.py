# crm_app/comissao_folha_service.py
"""
Serviço de cálculo da folha de comissão no formato Excel (REGRAS_FAIXAS + REGRAS_VENDEDORES).
Mapeamento: plano.nome + tipo_cliente (+ cidade especial) -> chave de exibição na folha.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from collections import defaultdict
from datetime import date, datetime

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

# Chaves de exibição/agregação na Gestão de Comissionamento (ordem da tabela).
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

# Mapa chave de exibição -> coluna legada (matriz/manual 500/700/1GB).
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


MULTA_RECOMPRA = Decimal('500')


def venda_recompra_desconta(venda, ano_mes: int, os_recompra: set) -> bool:
    """
    Recompra só tira comissão e multa venda ainda em aberto.

    Venda já paga (status PAGO) ou já adiantada não entra.
    Se o mês foi fechado com o desconto, a folha desse mês continua mostrando.
    """
    from crm_app.services.adiantamento_sabado_service import comissao_ja_adiantada_venda

    if not os_recompra or not getattr(venda, 'ordem_servico', None):
        return False
    variantes = _variantes_os(getattr(venda, 'ordem_servico', None))
    if not (variantes & os_recompra):
        return False
    aplicado = getattr(venda, 'desconto_recompra_aplicado_em', None)
    if aplicado:
        return int(aplicado) == int(ano_mes)
    status = getattr(getattr(venda, 'status_comissionamento', None), 'nome', None) or ''
    if str(status).strip().upper() == 'PAGO':
        return False
    if comissao_ja_adiantada_venda(venda):
        return False
    return True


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


# Catálogo novo (600MB na própria linha, célula por plano) vale a partir desta data.
# Setembro/2026 e meses anteriores usam só as colunas 500/700/1GB.
INICIO_PLANOS_NOVOS_COMISSAO = date(2026, 10, 1)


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
    from .models import RegraComissaoFaixa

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


def carregar_valores_adiantamento_esteira_lancamentos(vendedor_id: int | None = None) -> dict[int, float]:
    """Mapa venda_id → valor pago no adiantamento da esteira (instaladas / agendados)."""
    from .models import LancamentoFinanceiro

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


def annotate_data_folha_comissao(queryset):
    """
    Anota data_folha_comissao com a mesma regra de data_instalacao_efetiva_folha (SQL).
    """
    from django.db.models import Case, When, F, Q, DateField

    data_folha = Case(
        When(
            Q(data_instalacao__isnull=False) & Q(data_instalacao_fisica__isnull=False),
            then=F('data_instalacao_fisica'),
        ),
        When(data_instalacao__isnull=False, then=F('data_instalacao')),
        default=F('data_instalacao_fisica'),
        output_field=DateField(),
    )
    return queryset.annotate(data_folha_comissao=data_folha)


def vendas_instaladas_folha_periodo(consultor, data_inicio, data_fim):
    """Vendas INSTALADAS cujo mês de referência na folha cai em [data_inicio, data_fim)."""
    from .models import Venda

    di = data_inicio.date() if hasattr(data_inicio, 'date') else data_inicio
    df = data_fim.date() if hasattr(data_fim, 'date') else data_fim
    base = Venda.objects.filter(
        vendedor=consultor,
        ativo=True,
        status_esteira__nome__iexact='INSTALADA',
    )
    return (
        annotate_data_folha_comissao(base)
        .filter(
            data_folha_comissao__isnull=False,
            data_folha_comissao__gte=di,
            data_folha_comissao__lt=df,
        )
        .select_related(
            'plano', 'plano__valores_comissao', 'cliente',
            'forma_pagamento', 'status_tratamento', 'status_esteira',
            'status_comissionamento',
        )
        .order_by('data_folha_comissao', 'id')
    )


def _agrupar_vendas_folha_bulk(
    vendedor_ids,
    data_inicio,
    data_fim,
    usuario_escopo=None,
):
    """Carrega vendas da folha de todos os vendedores em uma única query."""
    from collections import defaultdict
    from .models import Venda

    if not vendedor_ids:
        return {}
    di = data_inicio.date() if hasattr(data_inicio, 'date') else data_inicio
    df = data_fim.date() if hasattr(data_fim, 'date') else data_fim
    qs = (
        annotate_data_folha_comissao(
            Venda.objects.filter(
                vendedor_id__in=vendedor_ids,
                ativo=True,
                status_esteira__nome__iexact='INSTALADA',
            )
        )
        .filter(
            data_folha_comissao__isnull=False,
            data_folha_comissao__gte=di,
            data_folha_comissao__lt=df,
        )
        .select_related(
            'plano', 'cliente', 'forma_pagamento', 'status_tratamento',
            'status_esteira', 'status_comissionamento',
        )
        .order_by('vendedor_id', 'data_folha_comissao', 'id')
    )
    if usuario_escopo is not None:
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        qs = filtrar_vendas_por_operadora(qs, usuario_escopo)
    grupos = defaultdict(list)
    for venda in qs:
        grupos[venda.vendedor_id].append(venda)
    return dict(grupos)


def _agrupar_lancamentos_bulk(usuario_ids, data_inicio, data_fim):
    """Carrega lançamentos financeiros do período em uma única query."""
    from collections import defaultdict
    from .models import LancamentoFinanceiro

    if not usuario_ids:
        return {}
    di = data_inicio.date() if hasattr(data_inicio, 'date') else data_inicio
    df = data_fim.date() if hasattr(data_fim, 'date') else data_fim
    qs = (
        LancamentoFinanceiro.objects.filter(
            usuario_id__in=usuario_ids,
            data__gte=di,
            data__lt=df,
        )
        .order_by('usuario_id', 'data', 'id')
    )
    grupos = defaultdict(list)
    for lanc in qs:
        grupos[lanc.usuario_id].append(lanc)
    return dict(grupos)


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


def calcular_folha_mes(ano, mes, vendedor_id=None, use_effective_date_for_display=False):
    """
    Calcula a folha de comissão do mês no formato Excel.
    Mês de referência: data_instalacao_efetiva_folha (OSAB + física → usa física).
    use_effective_date_for_display: legado; o extrato usa sempre a data efetiva da folha em dt_inst.
    Retorna: {
      "periodo": "01/2026",
      "ano_mes": 202601,
      "vendedores": [
        {
          "vendedor_id", "vendedor_nome",
          "resumo": { "total_qtd_instalada_a_pagar", "por_plano": [...], "comissao_total_geral", "ajustes": {...}, "liquido" },
          "extrato": [ { "venda_id", "nome", "dacc", "cnpj", "plano", "dt_pedido", "dt_inst", "os", "situacao", "vendedor", "churn", "valor_comissao", "comissao_tipo" }, ... ]
        }
      ]
    }
    """
    from django.contrib.auth import get_user_model
    from .models import (
        Venda, RegraComissaoFaixa, ConfigComissaoVendedor,
        LancamentoFinanceiro, ImportacaoChurn, ImportacaoRecompra,
    )

    User = get_user_model()

    ano_mes = ano * 100 + mes
    mes_ant = (ano * 100 + mes - 1) if mes > 1 else ((ano - 1) * 100 + 12)
    # Aceitar anomes_gross em vários formatos (202512, 2025-12, 2025/12) para não falhar com imports antigos
    def _anomes_variantes(am):
        return [str(am), f"{am // 100}-{am % 100:02d}", f"{am // 100}/{am % 100:02d}"]
    variantes_m0 = _anomes_variantes(ano_mes)
    variantes_m1 = _anomes_variantes(mes_ant)
    churns_m0 = list(ImportacaoChurn.objects.filter(anomes_gross__in=variantes_m0).exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True))
    churns_m1 = list(ImportacaoChurn.objects.filter(anomes_gross__in=variantes_m1).exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True))
    set_os_churn_m0 = set()
    for os_val in churns_m0:
        if os_val is not None:
            set_os_churn_m0.update(_norm_os_variantes(str(os_val).strip()))
    set_os_churn_m1 = set()
    for os_val in churns_m1:
        if os_val is not None:
            set_os_churn_m1.update(_norm_os_variantes(str(os_val).strip()))
    set_os_churn_mes_extrato = set_os_churn_m0
    set_os_recompra = set()
    for os_val in ImportacaoRecompra.objects.exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True):
        set_os_recompra.update(_variantes_os(os_val))
    data_inicio = datetime(ano, mes, 1)
    if mes == 12:
        data_fim = datetime(ano + 1, 1, 1)
    else:
        data_fim = datetime(ano, mes + 1, 1)
    # Mês anterior (para M-1: churns instalados no mês anterior descontados na comissão deste mês)
    if mes == 1:
        data_inicio_ant = datetime(ano - 1, 12, 1)
        data_fim_ant = datetime(ano, 1, 1)
    else:
        data_inicio_ant = datetime(ano, mes - 1, 1)
        data_fim_ant = datetime(ano, mes, 1)

    consultores = User.objects.filter(is_active=True).select_related('perfil').order_by('username')
    if vendedor_id:
        consultores = consultores.filter(id=vendedor_id)
        if not consultores.exists():
            return {"periodo": f"{mes:02d}/{ano}", "ano_mes": ano * 100 + mes, "vendedores": []}

    # Regras por faixa: apenas finalidade COMISSAO (folha de pagamento). ADIANTAMENTO não entra aqui.
    from django.db.models import Q
    q_comissao = Q(finalidade='COMISSAO') | Q(finalidade__isnull=True)
    regras_faixa_perfil = list(
        RegraComissaoFaixa.objects.filter(q_comissao, vendedor__isnull=True).order_by('perfil', 'min_vendas')
    )
    regras_faixa_vendedor = defaultdict(list)
    for r in RegraComissaoFaixa.objects.filter(q_comissao, vendedor__isnull=False).select_related('vendedor'):
        regras_faixa_vendedor[r.vendedor_id].append(r)

    # Config do mês (ano, mes) com fallback para modelo padrão (ano/mes nulos)
    configs = {}
    for c in ConfigComissaoVendedor.objects.filter(ano=ano, mes=mes).select_related('usuario'):
        configs[c.usuario_id] = c
    for c in ConfigComissaoVendedor.objects.filter(ano__isnull=True, mes__isnull=True).select_related('usuario'):
        if c.usuario_id not in configs:
            configs[c.usuario_id] = c

    from crm_app.services.comissao_matriz_service import MatrizComissaoCache

    config_ids_matriz = [c.id for c in configs.values() if c]
    matriz_cache = MatrizComissaoCache.carregar(config_ids_matriz)
    from crm_app.services.comissao_cidade_especial_service import carregar_cidades_oferta_especial
    cidades_especiais_cache = carregar_cidades_oferta_especial()

    def _safe_min_max(r):
        """Evita comparação None > None no sorted e no intervalo."""
        min_v = r.min_vendas if r.min_vendas is not None else 0
        max_v = r.max_vendas if r.max_vendas is not None else (10 ** 9)
        return min_v, max_v

    def _normalizar_perfil_comissao(valor):
        v = (valor or '').strip().upper()
        if not v:
            return None
        if v == 'SUPERVISOR':
            return 'Supervisor'
        if v == 'VENDEDOR':
            return 'Vendedor'
        return None

    def _perfil_comissao_do_consultor(consultor, config):
        # Prioridade: perfil real do usuário -> regra do mês -> padrão Vendedor
        perfil_usuario = getattr(getattr(consultor, 'perfil', None), 'nome', None)
        perfil_resolvido = _normalizar_perfil_comissao(perfil_usuario)
        if perfil_resolvido:
            return perfil_resolvido
        perfil_config = _normalizar_perfil_comissao(getattr(config, 'perfil_comissao', None))
        if perfil_config:
            return perfil_config
        return 'Vendedor'

    def encontrar_faixa(consultor, qtd_vendas):
        # 1) Regra individual do vendedor
        listas = regras_faixa_vendedor.get(consultor.id, [])
        for r in sorted(listas, key=lambda x: _safe_min_max(x)[0], reverse=True):
            min_v, max_v = _safe_min_max(r)
            if min_v <= qtd_vendas <= max_v:
                return r
        # 2) Regra por perfil
        config = configs.get(consultor.id)
        perfil = _perfil_comissao_do_consultor(consultor, config)
        for r in regras_faixa_perfil:
            if r.perfil != perfil:
                continue
            min_v, max_v = _safe_min_max(r)
            if min_v <= qtd_vendas <= max_v:
                return r
        return None

    consultor_ids = list(consultores.values_list('id', flat=True))
    vendas_bulk_m0 = _agrupar_vendas_folha_bulk(consultor_ids, data_inicio, data_fim)
    vendas_bulk_m1 = _agrupar_vendas_folha_bulk(consultor_ids, data_inicio_ant, data_fim_ant)
    lancamentos_bulk = _agrupar_lancamentos_bulk(consultor_ids, data_inicio, data_fim)
    from crm_app.services.adiantamento_sabado_service import (
        carregar_valores_pago_sabado_lancamentos,
        comissao_ja_adiantada_venda,
        calcular_complemento_adiantamento_sabado_folha,
        valor_pago_adiantamento_sabado_venda,
        venda_entra_estorno_adiantamento_sabado_mes,
        venda_elegivel_estorno_adiantamento_sabado,
        motivo_estorno_adiantamento_sabado,
    )

    valores_pago_sabado_global = carregar_valores_pago_sabado_lancamentos()
    # Uma query para todos os vendedores (mapa venda_id → valor).
    valores_esteira_global = carregar_valores_adiantamento_esteira_lancamentos()

    # Faixas de adiantamento por perfil (2–3 queries no total, não por consultor).
    faixas_adiant_por_perfil: dict[str, object] = {}
    for perfil_nome in ('Vendedor', 'Supervisor'):
        faixas_adiant_por_perfil[perfil_nome] = carregar_faixa_adiantamento_regras_faixa(
            perfil=perfil_nome,
        )
    faixa_adiant_fallback = RegraComissaoFaixa.objects.filter(
        finalidade='COMISSAO',
    ).order_by('id').first()

    # Estornos/alertas de adiantamento sábado em bulk.
    descontos_sab_bulk: dict[int, list] = defaultdict(list)
    alertas_sab_bulk: dict[int, list] = defaultdict(list)
    di_sab = data_inicio.date() if hasattr(data_inicio, 'date') else data_inicio
    df_sab = data_fim.date() if hasattr(data_fim, 'date') else data_fim
    if di_sab and df_sab and consultor_ids:
        vendas_sab_qs = (
            Venda.objects.filter(
                vendedor_id__in=consultor_ids,
                ativo=True,
                adiantamento_sabado_marcado=True,
                flag_desc_adiantamento_sabado=False,
                adiantamento_sabado_quitado_em__isnull=True,
            )
            .exclude(adiantamento_sabado_valor__isnull=True)
            .exclude(adiantamento_sabado_valor=0)
            .select_related('status_esteira', 'cliente')
        )
        for v_sab in vendas_sab_qs:
            if venda_entra_estorno_adiantamento_sabado_mes(v_sab, di_sab, df_sab):
                val_sab = valor_pago_adiantamento_sabado_venda(v_sab, valores_pago_sabado_global)
                if val_sab > 0:
                    descontos_sab_bulk[v_sab.vendedor_id].append({
                        'venda_id': v_sab.id,
                        'valor': val_sab,
                        'motivo': motivo_estorno_adiantamento_sabado(v_sab),
                    })
            elif (
                getattr(v_sab, 'data_abertura', None) is None
                and venda_elegivel_estorno_adiantamento_sabado(v_sab)
            ):
                alertas_sab_bulk[v_sab.vendedor_id].append({
                    'tipo': 'adiantamento_sabado_sem_data_abertura',
                    'venda_id': v_sab.id,
                    'os': v_sab.ordem_servico or '',
                    'nome': (
                        (v_sab.cliente.nome_razao_social or '')[:80]
                        if getattr(v_sab, 'cliente', None)
                        else ''
                    ),
                    'situacao': (
                        (v_sab.status_esteira.nome or '')
                        if v_sab.status_esteira
                        else ''
                    ),
                    'mensagem': (
                        'Venda com adiantamento sábado sem data de abertura da O.S. '
                        '— corrija no cadastro para o estorno entrar na folha.'
                    ),
                })

    # Extrato: vendas do mês com status diferente de INSTALADA (1 query para todos).
    vendas_outros_bulk: dict[int, list] = defaultdict(list)
    if consultor_ids:
        for v_out in (
            Venda.objects.filter(
                vendedor_id__in=consultor_ids,
                ativo=True,
                data_criacao__gte=data_inicio,
                data_criacao__lt=data_fim,
            )
            .exclude(status_esteira__nome__iexact='INSTALADA')
            .select_related(
                'plano', 'plano__valores_comissao', 'cliente', 'forma_pagamento',
                'status_esteira', 'status_tratamento',
            )
            .order_by('vendedor_id', 'data_criacao', 'id')
        ):
            vendas_outros_bulk[v_out.vendedor_id].append(v_out)

    from crm_app.services.isencao_boleto_volume_service import (
        deve_isentar_desconto_boleto_por_volume,
        get_config_isencao_boleto_volume,
    )
    cfg_isencao_boleto = get_config_isencao_boleto_volume()

    resultado = []
    for consultor in consultores:
        vendas = vendas_bulk_m0.get(consultor.id, [])
        vendas_m1 = vendas_bulk_m1.get(consultor.id, [])

        config = configs.get(consultor.id)
        # Adiant. Comissão = Sim na esteira: não entra em QTD A PAGAR nem na comissão do mês (já adiantada).

        set_adiant_comissao_esteira = {v.id for v in vendas if comissao_ja_adiantada_venda(v)}
        vendas_para_pagar = [v for v in vendas if v.id not in set_adiant_comissao_esteira]
        qtd_instalada_a_pagar = len(vendas_para_pagar)
        qtd_total_instalada = len(vendas)
        # Faixa pela produção total instalada no mês (antecipadas + a pagar), conforme regra de negócio.
        faixa_regra = encontrar_faixa(consultor, qtd_total_instalada)
        usar_manual = config and config.usar_valor_manual
        perfil_consultor = _perfil_comissao_do_consultor(consultor, config)
        faixa_adiantamento = (
            faixas_adiant_por_perfil.get(perfil_consultor) or faixa_adiant_fallback
        )
        valores_esteira_lanc = valores_esteira_global

        valores_pago_sabado_lanc = valores_pago_sabado_global
        resumo_complemento_sab = calcular_complemento_adiantamento_sabado_folha(
            vendas,
            faixa_regra_total=faixa_regra,
            config=config,
            usar_manual=bool(usar_manual),
            valores_lancamento=valores_pago_sabado_lanc,
            matriz_cache=matriz_cache,
            cidades_especiais_cache=cidades_especiais_cache,
        )
        complemento_por_venda = resumo_complemento_sab.get('por_venda') or {}
        complemento_sabado_total = _quantize_money(resumo_complemento_sab.get('total_complemento'))

        # Por plano (chave): qtd a pagar, qtd antecipada (esteira), total já adiantado (pago sábado / esteira)
        por_plano = defaultdict(
            lambda: {
                'qtd': 0,
                'qtd_antecipada': 0,
                'valor_unit': None,
                'label': None,
                'chave_banda': None,
                'total': _ZERO,
                'total_antecipado': _ZERO,
                'total_complemento_sabado': _ZERO,
            }
        )
        comissao_total_geral = _ZERO
        qtd_adiant_sem_chave_excel = 0
        valor_adiant_sem_chave_excel = _ZERO
        info_adiantamento_origem = {
            'adiantamento_sabado': {'quantidade': 0, 'valor_total': _ZERO},
            'adiantamento_sabado_quitado_instalacao': {'quantidade': 0, 'valor_total': _ZERO},
            'adiantamento_esteira_instalados': {'quantidade': 0, 'valor_total': _ZERO},
            'adiantamento_nao_classificado': {'quantidade': 0, 'valor_total': _ZERO},
        }
        from crm_app.services.cnpj_mei_service import (
            CLASSIFICACAO_MEI,
            classificacao_mei_venda,
            tipo_cliente_comissao,
        )

        por_plano_cnpj_mei = defaultdict(int)
        qtd_cnpj_mei_total = 0
        qtd_cnpj_nmei_total = 0
        qtd_cpf_total = 0

        for v in vendas:
            tipo_cliente = tipo_cliente_comissao(v)
            chave_banda = plano_tipo_to_chave(
                v.plano,
                tipo_cliente,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            chave = chave_linha_folha(
                v,
                tipo_cliente,
                cidades_especiais_cache=cidades_especiais_cache,
                chave_banda=chave_banda,
            )
            if chave and not por_plano[chave].get('label'):
                por_plano[chave]['label'] = label_linha_folha(chave, v, tipo_cliente)
                por_plano[chave]['chave_banda'] = chave_banda or chave
            doc_limpo_v = ''.join(filter(str.isdigit, (v.cliente.cpf_cnpj or '') if v.cliente else ''))
            if len(doc_limpo_v) == 14:
                if classificacao_mei_venda(v) == CLASSIFICACAO_MEI:
                    qtd_cnpj_mei_total += 1
                    if chave:
                        por_plano_cnpj_mei[chave] += 1
                else:
                    qtd_cnpj_nmei_total += 1
            elif len(doc_limpo_v) == 11:
                qtd_cpf_total += 1
            if comissao_ja_adiantada_venda(v):
                o_ant = origem_adiantamento_comissao_venda(v) or 'esteira_comissao'
                comp_v = _to_decimal((complemento_por_venda.get(v.id) or {}).get('complemento'))
                va = valor_adiantamento_exibicao_folha(
                    v,
                    faixa_adiantamento,
                    chave_banda,
                    o_ant,
                    complemento_sabado=float(comp_v),
                    valores_esteira_lancamento=valores_esteira_lanc,
                    matriz_cache=matriz_cache,
                )
                va_dec = _to_decimal(va)
                if chave:
                    por_plano[chave]['qtd_antecipada'] += 1
                    if o_ant in ('sabado', 'sabado_quitado_instalacao'):
                        pago_v = _to_decimal(valor_pago_adiantamento_sabado_venda(v, valores_pago_sabado_lanc))
                        por_plano[chave]['total_antecipado'] += pago_v
                        por_plano[chave]['total_complemento_sabado'] += comp_v
                    else:
                        por_plano[chave]['total_antecipado'] += va_dec
                else:
                    qtd_adiant_sem_chave_excel += 1
                    valor_adiant_sem_chave_excel += va_dec
                if not chave:
                    chave_origem = 'adiantamento_nao_classificado'
                else:
                    _map_origem = {
                        'esteira_comissao': 'adiantamento_esteira_instalados',
                        'sabado': 'adiantamento_sabado',
                        'sabado_quitado_instalacao': 'adiantamento_sabado_quitado_instalacao',
                        'sabado_pendente': 'adiantamento_sabado',
                    }
                    o = origem_adiantamento_comissao_venda(v) or 'esteira_comissao'
                    chave_origem = _map_origem.get(o, 'adiantamento_nao_classificado')
                info_adiantamento_origem[chave_origem]['quantidade'] += 1
                ref_val_dec = va_dec
                if o_ant in ('sabado', 'sabado_quitado_instalacao', 'sabado_pendente'):
                    ref_val_dec = _to_decimal(valor_pago_adiantamento_sabado_venda(v, valores_pago_sabado_lanc))
                info_adiantamento_origem[chave_origem]['valor_total'] += ref_val_dec
                continue
            if not chave:
                continue
            valor_unit = resolver_valor_comissao_venda(
                v.plano,
                tipo_cliente,
                faixa_regra=faixa_regra,
                config=config,
                usar_manual=usar_manual,
                chave=chave_banda,
                matriz_cache=matriz_cache,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
                )
            valor_unit_dec = _to_decimal(valor_unit)
            por_plano[chave]['qtd'] += 1
            if por_plano[chave]['qtd'] == 1:
                por_plano[chave]['valor_unit'] = valor_unit_dec
            elif por_plano[chave]['valor_unit'] != valor_unit_dec:
                por_plano[chave]['valor_unit'] = None
            por_plano[chave]['total'] += valor_unit_dec
            comissao_total_geral += valor_unit_dec

        # Grade fixa a partir de outubro. Antes disso, uma linha por plano cadastrado.
        labels = LABELS_CHAVE_PLANO
        por_plano_lista = []
        if any(str(chave).startswith('plano_') for chave in por_plano):
            def _ordem_linha(chave):
                banda = por_plano[chave].get('chave_banda') or ''
                pos = CHAVES_PLANO.index(banda) if banda in CHAVES_PLANO else len(CHAVES_PLANO)
                return (pos, por_plano[chave].get('label') or chave)

            chaves_tabela = sorted(por_plano.keys(), key=_ordem_linha)
        else:
            chaves_tabela = CHAVES_PLANO
        for chave in chaves_tabela:
            d = por_plano.get(
                chave,
                {
                    'qtd': 0,
                    'qtd_antecipada': 0,
                    'valor_unit': None,
                    'label': None,
                    'chave_banda': None,
                    'total': _ZERO,
                    'total_antecipado': _ZERO,
                    'total_complemento_sabado': _ZERO,
                },
            )
            comp_plano_d = _quantize_money(d.get('total_complemento_sabado'))
            pago_plano_d = _quantize_money(d.get('total_antecipado'))
            total_plano_d = _quantize_money(d.get('total'))
            venda_sabado_d = _quantize_money(pago_plano_d + comp_plano_d)
            valor_unit_out = _to_float_money(d['valor_unit']) if d['valor_unit'] is not None else None
            por_plano_lista.append({
                'plano': d.get('label') or labels.get(chave, chave),
                'qtd_instalada_a_pagar': d['qtd'],
                'qtd_cnpj_mei': por_plano_cnpj_mei.get(chave, 0),
                'qtd_antecipada': d.get('qtd_antecipada', 0),
                'valor_total_antecipado': float(pago_plano_d),
                'valor_total_complemento_sabado': float(comp_plano_d),
                'valor_total_venda_sabado': float(venda_sabado_d),
                'qtd_ja_pago': 0,
                'qtd_churn_30': 0,
                'valor_unitario_instalados': valor_unit_out,
                'valor_unitario_churn': None,
                'valor_total_instalados': float(total_plano_d),
                'valor_total_churn': 0,
                'comissao_total': float(total_plano_d),
            })

        # Ajustes: descontos vêm dos lançamentos confirmados (Adiantamentos e Descontos / Confirmar Descontos) + config (INSS, etc.)
        # Não somar por venda da config: boleto/inclusão/instalação/adiant.CNPJ só entram após confirmação (LancamentoFinanceiro).
        lancamentos = lancamentos_bulk.get(consultor.id, [])
        total_descontos = Decimal('0')
        detalhes_descontos = []
        detalhes_bonus_lancamentos = []
        for l in lancamentos:
            if getattr(l, 'tipo', None) == 'BONUS_PREMIACAO':
                motivo_bp = (l.descricao or '').strip() or 'Bônus/Premiação'
                detalhes_bonus_lancamentos.append(
                    {'motivo': motivo_bp, 'valor': _to_float_money(l.valor), '_valor_dec': _to_decimal(l.valor)}
                )
                continue
            if getattr(l, 'tipo', None) == 'ADIANTAMENTO_COMISSAO':
                # Folha usa apenas a marcação na esteira + primeira faixa COMISSAO; não é desconto.
                continue
            qtd = getattr(l, 'quantidade_vendas', None) or 1
            if getattr(l, 'tipo', None) == 'ADIANTAMENTO_CNPJ':
                venda_ids_cnpj = (l.metadados or {}).get('venda_ids') or []
                if venda_ids_cnpj:
                    qtd = len(venda_ids_cnpj)
            desc = (l.descricao or l.get_tipo_display() or 'Desconto')
            # Exibir desconto direto (sem "Processamento Auto:") e classificar para separar boleto / adiant. CNPJ / adiant. comissão
            if getattr(l, 'tipo', None) == 'ADIANTAMENTO_CNPJ':
                motivo_limpo = 'Adiant. CNPJ'
            elif desc.startswith('Processamento Auto:'):
                resto = desc.replace('Processamento Auto:', '').strip()
                mapa = {
                    'BOLETO': 'Desconto Boleto',
                    'CNPJ': 'Adiant. CNPJ',
                    'VIABILIDADE': 'Desconto Inclusão',
                    'ANTECIPACAO': 'Desconto Antecipação',
                    'ADIANT_SABADO': 'Desconto adiantamento sábado',
                }
                partes = [mapa.get(p.strip(), p.strip()) for p in resto.split(',') if p.strip()]
                motivo_limpo = ', '.join(partes) if partes else resto
            else:
                motivo_limpo = desc
            # tipo_exibicao: boleto | adiant_cnpj | adiant_comissao | outros (para agrupar na UI)
            lt = getattr(l, 'tipo', None)
            if lt == 'ADIANTAMENTO_CNPJ':
                tipo_exibicao = 'adiant_cnpj'
            else:
                tipo_exibicao = 'outros'
            if tipo_exibicao == 'outros' and desc.startswith('Processamento Auto:'):
                ru = desc.upper()
                has_boleto = 'BOLETO' in ru
                has_cnpj = 'CNPJ' in ru
                has_ant = 'ANTECIPACAO' in ru
                if has_cnpj:
                    tipo_exibicao = 'adiant_cnpj'
                elif has_boleto and has_ant:
                    tipo_exibicao = 'processamento_auto_misto'
                elif has_boleto:
                    tipo_exibicao = 'boleto'
                elif has_ant:
                    tipo_exibicao = 'antecipacao_instalacao'
            # Boleto/antecipação/misto entram só pelo cálculo do mês (abaixo), não pelo lançamento automático
            if tipo_exibicao in ('boleto', 'antecipacao_instalacao', 'processamento_auto_misto'):
                continue
            val_lanc_dec = _to_decimal(l.valor)
            total_descontos += val_lanc_dec
            detalhes_descontos.append(
                {
                    'motivo': motivo_limpo,
                    'valor': _to_float_money(val_lanc_dec),
                    'tipo_exibicao': tipo_exibicao,
                    'quantidade': qtd,
                }
            )
        if config:
            inss_dec = _to_decimal(config.inss_valor)
            if inss_dec > _ZERO:
                total_descontos += inss_dec
                detalhes_descontos.append({'motivo': 'INSS / Encargos', 'valor': _to_float_money(inss_dec), 'tipo_exibicao': 'outros', 'quantidade': 1})
            adiant_dec = _to_decimal(config.adiantamento)
            if adiant_dec > _ZERO:
                total_descontos += adiant_dec
                detalhes_descontos.append({'motivo': 'Adiantamento', 'valor': _to_float_money(adiant_dec), 'tipo_exibicao': 'outros', 'quantidade': 1})
            ct_dec = _to_decimal(config.cartao_trafego)
            if ct_dec > _ZERO:
                total_descontos += ct_dec
                detalhes_descontos.append({'motivo': 'Cartão Tráfego', 'valor': _to_float_money(ct_dec), 'tipo_exibicao': 'outros', 'quantidade': 1})
            gt_dec = _to_decimal(config.gestor_trafego)
            if gt_dec > _ZERO:
                total_descontos += gt_dec
                detalhes_descontos.append({'motivo': 'Gestor Tráfego', 'valor': _to_float_money(gt_dec), 'tipo_exibicao': 'outros', 'quantidade': 1})

        # Desconto Churn M0 e M-1: cruza base churn (ANOMES_GROSS) com Venda por O.S.; só Vendas ainda não marcadas com desconto_churn_aplicado_em
        # M0 = churns do mês da comissão (ex.: jan/26) -> vendas instaladas no mês da comissão
        # M-1 = churns do mês anterior (ex.: dez/25) -> descontado na comissão do mês atual (jan/26); vendas instaladas no mês anterior
        valor_churn_m0 = Decimal('0')
        valor_churn_m1 = Decimal('0')
        qtd_churn_m0 = 0
        qtd_churn_m1 = 0
        for v in vendas:
            if not v.ordem_servico or getattr(v, 'desconto_churn_aplicado_em', None) is not None:
                continue
            variantes = _norm_os_variantes(v.ordem_servico)
            from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

            tipo_cliente = tipo_cliente_comissao(v)
            chave = plano_tipo_to_chave(
                v.plano,
                tipo_cliente,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            if not chave:
                continue
            valor_unit = resolver_valor_comissao_venda(
                v.plano,
                tipo_cliente,
                faixa_regra=faixa_regra,
                config=config,
                usar_manual=usar_manual,
                chave=chave,
                matriz_cache=matriz_cache,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
                )
            valor_unit = Decimal(str(valor_unit)) if valor_unit is not None else Decimal('0')
            if variantes & set_os_churn_m0:
                valor_churn_m0 += valor_unit
                qtd_churn_m0 += 1
        for v in vendas_m1:
            if not v.ordem_servico or getattr(v, 'desconto_churn_aplicado_em', None) is not None:
                continue
            variantes = _norm_os_variantes(v.ordem_servico)
            if not (variantes & set_os_churn_m1):
                continue
            from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

            tipo_cliente = tipo_cliente_comissao(v)
            chave = plano_tipo_to_chave(
                v.plano,
                tipo_cliente,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            if not chave:
                continue
            valor_unit = resolver_valor_comissao_venda(
                v.plano,
                tipo_cliente,
                faixa_regra=faixa_regra,
                config=config,
                usar_manual=usar_manual,
                chave=chave,
                matriz_cache=matriz_cache,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
                )
            valor_unit = Decimal(str(valor_unit)) if valor_unit is not None else Decimal('0')
            valor_churn_m1 += valor_unit
            qtd_churn_m1 += 1
        valor_recompra = Decimal('0')
        qtd_recompra = 0
        for v in vendas:
            if not venda_recompra_desconta(v, ano_mes, set_os_recompra):
                continue
            from crm_app.services.cnpj_mei_service import tipo_cliente_comissao

            tipo_cliente = tipo_cliente_comissao(v)
            chave = plano_tipo_to_chave(
                v.plano,
                tipo_cliente,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            valor_unit = resolver_valor_comissao_venda(
                v.plano,
                tipo_cliente,
                faixa_regra=faixa_regra,
                config=config,
                usar_manual=usar_manual,
                chave=chave,
                matriz_cache=matriz_cache,
                venda=v,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            valor_recompra += Decimal(str(valor_unit)) if valor_unit is not None else Decimal('0')
            qtd_recompra += 1
        if qtd_churn_m0 > 0 or valor_churn_m0 > 0:
            valor_churn_m0 = _quantize_money(valor_churn_m0)
            total_descontos += valor_churn_m0
            detalhes_descontos.append({'motivo': 'Desconto Churn M0', 'valor': float(valor_churn_m0), 'tipo_exibicao': 'churn_m0', 'quantidade': qtd_churn_m0})
        if qtd_churn_m1 > 0 or valor_churn_m1 > 0:
            valor_churn_m1 = _quantize_money(valor_churn_m1)
            total_descontos += valor_churn_m1
            detalhes_descontos.append({'motivo': 'Desconto Churn M-1', 'valor': float(valor_churn_m1), 'tipo_exibicao': 'churn_m1', 'quantidade': qtd_churn_m1})
        if qtd_recompra > 0:
            valor_recompra = _quantize_money(valor_recompra)
            total_descontos += valor_recompra
            detalhes_descontos.append({
                'motivo': 'Estorno Recompra',
                'valor': float(valor_recompra),
                'tipo_exibicao': 'recompra_estorno',
                'quantidade': qtd_recompra,
            })
            multa_recompra = _quantize_money(MULTA_RECOMPRA * qtd_recompra)
            total_descontos += multa_recompra
            detalhes_descontos.append({
                'motivo': 'Multa Recompra',
                'valor': float(multa_recompra),
                'tipo_exibicao': 'recompra_multa',
                'quantidade': qtd_recompra,
            })

        # Boleto: CPF e CNPJ MEI instalados no mês (inclui sábado quitado; exclui comissão antecipada na esteira). NMEI isento.
        # "Desconta Boleto PAP?" vem da Config. Comissão do mês em Regras por vendedor (vale também com comissão manual).
        # Isenção global por volume (≥ N instaladas) zera o desconto no líquido (Governança).
        from crm_app.services.cnpj_mei_service import elegivel_desconto_boleto_folha

        desconta_boleto_pap = bool(getattr(config, 'desconta_boleto_pap', True)) if config else True
        isencao_boleto_por_volume = deve_isentar_desconto_boleto_por_volume(
            qtd_total_instalada, config=cfg_isencao_boleto
        )
        if isencao_boleto_por_volume:
            desconta_boleto_pap = False
        qtd_vendas_boleto_mes = sum(1 for v in vendas if elegivel_desconto_boleto_folha(v))
        qtd_vendas_antecip_mes = sum(1 for v in vendas if getattr(v, 'antecipou_instalacao', False))
        unit_bo = _to_decimal(getattr(consultor, 'desconto_boleto', None))
        unit_ant = _to_decimal(getattr(consultor, 'desconto_instalacao_antecipada', None))
        valor_boleto_cheio = _quantize_money(unit_bo * qtd_vendas_boleto_mes)
        valor_ant_cheio = _quantize_money(unit_ant * qtd_vendas_antecip_mes)
        valor_boleto_efetivo = valor_boleto_cheio if desconta_boleto_pap else _ZERO
        if qtd_vendas_boleto_mes > 0:
            total_descontos += valor_boleto_efetivo
            detalhes_descontos.append(
                {
                    'motivo': 'Descontos vendas no boleto',
                    'valor': float(valor_boleto_cheio),
                    'tipo_exibicao': 'folha_boleto_vendas',
                    'quantidade': qtd_vendas_boleto_mes,
                }
            )
        if qtd_vendas_antecip_mes > 0:
            total_descontos += valor_ant_cheio
            detalhes_descontos.append(
                {
                    'motivo': 'Desconto antecipação de instalação',
                    'valor': float(valor_ant_cheio),
                    'tipo_exibicao': 'folha_antecipacao_instalacao',
                    'quantidade': qtd_vendas_antecip_mes,
                }
            )

        # Adiantamento sábado: estorno na folha do mês da abertura da O.S. (safra).
        descontos_sab = descontos_sab_bulk.get(consultor.id, [])
        alertas_folha = alertas_sab_bulk.get(consultor.id, [])
        valor_sab_cancel = Decimal('0')
        qtd_sab_cancel = 0
        motivos_sab = {}
        for item in descontos_sab:
            val_sab = Decimal(str(item['valor']))
            if val_sab <= 0:
                continue
            valor_sab_cancel += val_sab
            qtd_sab_cancel += 1
            motivos_sab[item['motivo']] = motivos_sab.get(item['motivo'], 0) + 1
        if qtd_sab_cancel > 0:
            total_descontos += valor_sab_cancel
            for motivo, qtd in motivos_sab.items():
                val_motivo = sum(
                    Decimal(str(x['valor']))
                    for x in descontos_sab
                    if x['motivo'] == motivo
                )
                detalhes_descontos.append(
                    {
                        'motivo': motivo,
                        'valor': float(val_motivo),
                        'tipo_exibicao': 'folha_adiant_sabado_cancel',
                        'quantidade': qtd,
                    }
                )

        total_bonus = _ZERO
        detalhes_bonus = []
        if config:
            prem_dec = _to_decimal(getattr(config, 'premiação', None))
            if prem_dec > _ZERO:
                detalhes_bonus.append(
                    {
                        'motivo': 'Premiação (Regras por vendedor)',
                        'valor': _to_float_money(prem_dec),
                    }
                )
                total_bonus += prem_dec
            bcc_dec = _to_decimal(config.bonus_cartao_credito)
            if bcc_dec > _ZERO:
                detalhes_bonus.append(
                    {
                        'motivo': 'Bônus cartão crédito (Regras por vendedor)',
                        'valor': _to_float_money(bcc_dec),
                    }
                )
                total_bonus += bcc_dec
        for item in detalhes_bonus_lancamentos:
            val_b_dec = item.get('_valor_dec')
            if val_b_dec is None:
                val_b_dec = _to_decimal(item['valor'])
            total_bonus += val_b_dec
            detalhes_bonus.append({'motivo': item['motivo'], 'valor': _to_float_money(val_b_dec)})

        comissao_total_geral = _quantize_money(comissao_total_geral)
        complemento_sabado_total = _quantize_money(complemento_sabado_total)
        total_bonus = _quantize_money(total_bonus)
        total_descontos = _quantize_money(total_descontos)
        liquido = _quantize_money(comissao_total_geral + complemento_sabado_total + total_bonus - total_descontos)
        # Badge/origem: com valor manual ativo a grade da folha NÃO usa a tabela de faixas.
        faixa_referencia = (faixa_regra.faixa_nome if faixa_regra else None) or ''
        if usar_manual:
            faixa_aplicada = 'Regras por vendedor'
        else:
            faixa_aplicada = faixa_referencia
        faixa_complemento_sabado = faixa_referencia or faixa_aplicada
        origem_valores = 'manual' if usar_manual else 'faixa'

        ajustes = {
            'premiacao': float(getattr(config, 'premiação', None) or 0) if config else 0,
            'instalacao': 0,
            'adiantar_cnpj': 0,
            'desconto_boleto': 0,
            'gestor_trafego': float(config.gestor_trafego) if config and config.gestor_trafego else 0,
            'cartao_trafego': float(config.cartao_trafego) if config and config.cartao_trafego else 0,
            'adiantar_mes': 0,
            'churn_ate_30_dias': 0,
            'churn_acima_30_dias': 0,
        }
        if config:
            ajustes['desconto_boleto'] = float(config.desconto_boleto or 0)
            ajustes['adiantar_cnpj'] = float(config.adiantar_cnpj or 0)
            ajustes['instalacao'] = float(config.desconto_instalacao or 0)

        from crm_app.services.cnpj_mei_service import classificacao_mei_venda, tipo_cliente_comissao

        def _campos_extrato_mei(venda):
            doc = (venda.cliente.cpf_cnpj or '') if venda.cliente else ''
            doc_limpo = ''.join(filter(str.isdigit, doc))
            eh_cnpj = len(doc_limpo) == 14
            plano_nome = venda.plano.nome if venda.plano else ''
            tipo_extrato = tipo_cliente_comissao(venda)
            chave_banda = plano_tipo_to_chave(
                venda.plano,
                tipo_extrato,
                venda=venda,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            chave = chave_linha_folha(
                venda,
                tipo_extrato,
                cidades_especiais_cache=cidades_especiais_cache,
                chave_banda=chave_banda,
            )
            mei = classificacao_mei_venda(venda) if eh_cnpj else None
            return {
                'plano_label': label_linha_folha(chave or chave_banda, venda, tipo_extrato) or plano_nome or '-',
                'cnpj': 'SIM' if eh_cnpj else 'NÃO',
                'classificacao_mei': mei if mei else '-',
            }

        extrato = []
        for v in vendas:
            campos = _campos_extrato_mei(v)
            dacc = 'SIM' if (v.forma_pagamento and 'DÉBITO' in (v.forma_pagamento.nome or '').upper()) else 'NÃO'
            churn_status = 'SIM' if _norm_os_variantes(v.ordem_servico) & set_os_churn_mes_extrato else 'NÃO'
            dt_inst = getattr(v, 'data_folha_comissao', None) or data_instalacao_efetiva_folha(v)
            val_com, tipo_com_label, tipo_com_cod = valor_comissao_linha_extrato(
                v,
                faixa_regra=faixa_regra,
                faixa_adiantamento=faixa_adiantamento,
                config=config,
                usar_manual=usar_manual,
                instalada_na_folha=True,
                complemento_sabado=float((complemento_por_venda.get(v.id) or {}).get('complemento') or 0),
                valores_esteira_lancamento=valores_esteira_lanc,
                matriz_cache=matriz_cache,
                cidades_especiais_cache=cidades_especiais_cache,
            )
            extrato.append({
                'venda_id': v.id,
                'nome': (v.cliente.nome_razao_social or '')[:80] if v.cliente else '',
                'dacc': dacc,
                'cnpj': campos['cnpj'],
                'classificacao_mei': campos['classificacao_mei'],
                'plano': campos['plano_label'],
                'dt_pedido': v.data_criacao.strftime('%d/%m/%Y') if v.data_criacao else '',
                'dt_inst': dt_inst.strftime('%d/%m/%Y') if dt_inst else '',
                'os': v.ordem_servico or '',
                'situacao': (
                    v.status_esteira.nome
                    if v.status_esteira
                    else (v.status_tratamento.nome if getattr(v, 'status_tratamento', None) else 'INSTALADA')
                ),
                'vendedor': consultor.username,
                'churn': churn_status,
                'adiantada': 'SIM' if comissao_ja_adiantada_venda(v) else 'NÃO',
                'valor_comissao': _to_float_money(val_com) if val_com is not None else None,
                'comissao_tipo': tipo_com_label,
                'comissao_tipo_codigo': tipo_com_cod,
            })
        # Incluir no extrato as vendas churn M-1 (mês anterior), para aparecerem na lista com CHURN=SIM
        for v in vendas_m1:
            if not v.ordem_servico or getattr(v, 'desconto_churn_aplicado_em', None) is not None:
                continue
            variantes = _norm_os_variantes(v.ordem_servico)
            if not (variantes & set_os_churn_m1):
                continue
            campos = _campos_extrato_mei(v)
            dacc = 'SIM' if (v.forma_pagamento and 'DÉBITO' in (v.forma_pagamento.nome or '').upper()) else 'NÃO'
            dt_inst_m1 = getattr(v, 'data_folha_comissao', None) or data_instalacao_efetiva_folha(v)
            val_com, tipo_com_label, tipo_com_cod = valor_comissao_linha_extrato(
                v,
                faixa_regra=faixa_regra,
                faixa_adiantamento=faixa_adiantamento,
                config=config,
                usar_manual=usar_manual,
                churn_m1=True,
                matriz_cache=matriz_cache,
                cidades_especiais_cache=cidades_especiais_cache,
                )
            extrato.append({
                'venda_id': v.id,
                'nome': (v.cliente.nome_razao_social or '')[:80] if v.cliente else '',
                'dacc': dacc,
                'cnpj': campos['cnpj'],
                'classificacao_mei': campos['classificacao_mei'],
                'plano': campos['plano_label'],
                'dt_pedido': v.data_criacao.strftime('%d/%m/%Y') if v.data_criacao else '',
                'dt_inst': dt_inst_m1.strftime('%d/%m/%Y') if dt_inst_m1 else '',
                'os': v.ordem_servico or '',
                'situacao': 'INSTALADA (Churn M-1)',
                'vendedor': consultor.username,
                'churn': 'SIM',
                'adiantada': 'NÃO',
                'valor_comissao': _to_float_money(val_com) if val_com is not None else None,
                'comissao_tipo': tipo_com_label,
                'comissao_tipo_codigo': tipo_com_cod,
            })
        # Após a listagem de instaladas (como já existe hoje), incluir também as vendas
        # criadas no mês com status diferente de INSTALADA.
        for v in vendas_outros_bulk.get(consultor.id, []):
            campos = _campos_extrato_mei(v)
            dacc = 'SIM' if (v.forma_pagamento and 'DÉBITO' in (v.forma_pagamento.nome or '').upper()) else 'NÃO'
            status_nome = (
                v.status_esteira.nome
                if v.status_esteira
                else (v.status_tratamento.nome if getattr(v, 'status_tratamento', None) else '-')
            )
            val_com, tipo_com_label, tipo_com_cod = valor_comissao_linha_extrato(
                v,
                faixa_regra=faixa_regra,
                faixa_adiantamento=faixa_adiantamento,
                config=config,
                usar_manual=usar_manual,
                instalada_na_folha=False,
                matriz_cache=matriz_cache,
                cidades_especiais_cache=cidades_especiais_cache,
                )
            extrato.append({
                'venda_id': v.id,
                'nome': (v.cliente.nome_razao_social or '')[:80] if v.cliente else '',
                'dacc': dacc,
                'cnpj': campos['cnpj'],
                'classificacao_mei': campos['classificacao_mei'],
                'plano': campos['plano_label'],
                'dt_pedido': v.data_criacao.strftime('%d/%m/%Y') if v.data_criacao else '',
                'dt_inst': '',
                'os': v.ordem_servico or '',
                'situacao': status_nome,
                'vendedor': consultor.username,
                'churn': 'NÃO',
                'adiantada': 'NÃO',
                'valor_comissao': _to_float_money(val_com) if val_com is not None else None,
                'comissao_tipo': tipo_com_label,
                'comissao_tipo_codigo': tipo_com_cod,
            })

        qtd_a_descontar_boleto = sum(
            d.get('quantidade', 1)
            for d in detalhes_descontos
            if (d.get('tipo_exibicao') or '').lower() == 'folha_boleto_vendas'
        )
        qtd_a_descontar_antecip = sum(
            d.get('quantidade', 1)
            for d in detalhes_descontos
            if (d.get('tipo_exibicao') or '').lower() == 'folha_antecipacao_instalacao'
        )
        qtd_a_descontar_sab_cancel = sum(
            d.get('quantidade', 1)
            for d in detalhes_descontos
            if (d.get('tipo_exibicao') or '').lower() == 'folha_adiant_sabado_cancel'
        )
        qtd_a_descontar_cnpj = sum(d.get('quantidade', 1) for d in detalhes_descontos if (d.get('tipo_exibicao') or '').lower() == 'adiant_cnpj')
        qtd_a_descontar = (
            qtd_a_descontar_boleto
            + qtd_a_descontar_antecip
            + qtd_a_descontar_sab_cancel
            + qtd_a_descontar_cnpj
            + qtd_churn_m0
            + qtd_churn_m1
            + qtd_recompra
        )

        tot_q_adiant = sum(int(x.get('qtd_antecipada', 0) or 0) for x in por_plano_lista) + qtd_adiant_sem_chave_excel
        tot_q_pagar_antecip = int(qtd_instalada_a_pagar) + int(tot_q_adiant)
        tot_v_adiant = (
            sum((_to_decimal(x.get('valor_total_antecipado')) for x in por_plano_lista), _ZERO)
            + valor_adiant_sem_chave_excel
        )
        info_por_plano_adiant = [
            {
                'plano': x['plano'],
                'qtd': int(x.get('qtd_antecipada', 0) or 0),
                'valor_total': _to_float_money(x.get('valor_total_antecipado')),
            }
            for x in por_plano_lista
            if (x.get('qtd_antecipada', 0) or 0) > 0
        ]
        if qtd_adiant_sem_chave_excel > 0:
            info_por_plano_adiant.append(
                {
                    'plano': 'Plano fora da grade (fallback)',
                    'qtd': qtd_adiant_sem_chave_excel,
                    'valor_total': _to_float_money(valor_adiant_sem_chave_excel),
                }
            )
        info_comissao_adiantada = {
            'quantidade_total': int(tot_q_adiant),
            'valor_total': _to_float_money(tot_v_adiant),
            'por_plano': info_por_plano_adiant,
            'por_origem': {
                k: {
                    'quantidade': int(v['quantidade']),
                    'valor_total': _to_float_money(v['valor_total']),
                }
                for k, v in info_adiantamento_origem.items()
            },
            'complemento_sabado': {
                'quantidade': int(resumo_complemento_sab.get('quantidade_complemento') or 0),
                'valor_complemento': _to_float_money(resumo_complemento_sab.get('total_complemento')),
                'valor_pago': _to_float_money(resumo_complemento_sab.get('total_pago')),
                'valor_alvo': _to_float_money(resumo_complemento_sab.get('total_alvo')),
                'faixa_nome': resumo_complemento_sab.get('faixa_nome'),
                'detalhes_vendas': resumo_complemento_sab.get('detalhes') or [],
            },
        }
        detalhes_complemento_sabado = list(resumo_complemento_sab.get('detalhes') or [])
        if complemento_sabado_total != _ZERO and not detalhes_complemento_sabado:
            qtd_comp = int(resumo_complemento_sab.get('quantidade_complemento') or 0)
            detalhes_complemento_sabado.append(
                {
                    'motivo': 'Complemento adiantamento sábado (faixa alcançada)',
                    'valor': float(complemento_sabado_total),
                    'quantidade': qtd_comp,
                }
            )

        resultado.append({
            'vendedor_id': consultor.id,
            'vendedor_nome': consultor.username,
            'resumo': {
                'total_qtd_instalada_a_pagar': qtd_instalada_a_pagar,
                'total_qtd_instalada_antecipada': int(tot_q_adiant),
                'total_qtd_vendas_folha': tot_q_pagar_antecip,
                'total_qtd_ja_pago': 0,
                'total_qtd_churn_30': 0,
                'faixa_aplicada': faixa_aplicada,
                'faixa_referencia': faixa_referencia,
                'origem_valores': origem_valores,
                'faixa_complemento_sabado': faixa_complemento_sabado,
                'qtd_instalada_faixa_complemento': qtd_total_instalada,
                'por_plano': por_plano_lista,
                'comissao_total_geral': float(comissao_total_geral),
                'complemento_sabado_total': float(complemento_sabado_total),
                'detalhes_complemento_sabado': detalhes_complemento_sabado,
                'ajustes': ajustes,
                'total_descontos': float(total_descontos),
                'total_bonus': float(total_bonus),
                'liquido': float(liquido),
                'detalhes_bonus': detalhes_bonus,
                'detalhes_descontos': detalhes_descontos,
                'desconta_boleto_pap': desconta_boleto_pap,
                'isencao_boleto_por_volume': isencao_boleto_por_volume,
                'isencao_boleto_min_vendas': int(
                    getattr(cfg_isencao_boleto, 'min_vendas_instaladas', 30) or 30
                ),
                'qtd_a_descontar': qtd_a_descontar,
                'qtd_a_descontar_boleto': qtd_a_descontar_boleto,
                'qtd_a_descontar_antecip': qtd_a_descontar_antecip,
                'qtd_a_descontar_cnpj': qtd_a_descontar_cnpj,
                'info_comissao_adiantada': info_comissao_adiantada,
                'cnpj_comissao_visual': {
                    'qtd_cpf': qtd_cpf_total,
                    'qtd_cnpj_mei': qtd_cnpj_mei_total,
                    'qtd_cnpj_nmei': qtd_cnpj_nmei_total,
                },
                'alertas_folha': alertas_folha,
            },
            'extrato': extrato,
        })

    return {
        'periodo': f"{mes:02d}/{ano}",
        'ano_mes': ano * 100 + mes,
        'vendedores': resultado,
    }


def get_vendas_ids_desconto_churn_mes(ano, mes):
    """
    Retorna os IDs das Vendas que entram no desconto churn (M0 + M-1) para o mês de comissão (ano, mes).
    M0: vendas instaladas no mês da comissão que batem com churn do mês. M-1: vendas instaladas no mês anterior que batem com churn M-1.
    Usado ao fechar o mês para marcar desconto_churn_aplicado_em e não descontar duas vezes.
    """
    from .models import Venda, ImportacaoChurn

    ano_mes = ano * 100 + mes
    mes_ant = (ano * 100 + mes - 1) if mes > 1 else ((ano - 1) * 100 + 12)
    variantes_m0 = [str(ano_mes), f"{ano_mes // 100}-{ano_mes % 100:02d}", f"{ano_mes // 100}/{ano_mes % 100:02d}"]
    variantes_m1 = [str(mes_ant), f"{mes_ant // 100}-{mes_ant % 100:02d}", f"{mes_ant // 100}/{mes_ant % 100:02d}"]
    churns_m0 = list(ImportacaoChurn.objects.filter(anomes_gross__in=variantes_m0).exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True))
    churns_m1 = list(ImportacaoChurn.objects.filter(anomes_gross__in=variantes_m1).exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True))
    set_os_m0 = set()
    for os_val in churns_m0:
        set_os_m0.update(_norm_os_variantes(os_val))
    set_os_m1 = set()
    for os_val in churns_m1:
        set_os_m1.update(_norm_os_variantes(os_val))

    data_inicio = datetime(ano, mes, 1)
    data_fim = datetime(ano, mes + 1, 1) if mes < 12 else datetime(ano + 1, 1, 1)
    data_inicio_ant = datetime(ano, mes - 1, 1) if mes > 1 else datetime(ano - 1, 12, 1)
    data_fim_ant = datetime(ano, mes, 1) if mes > 1 else datetime(ano, 1, 1)

    from django.contrib.auth import get_user_model
    User = get_user_model()
    consultores = list(User.objects.filter(is_active=True).values_list('id', flat=True))

    ids_marcar = []
    di = data_inicio.date() if hasattr(data_inicio, 'date') else data_inicio
    df = data_fim.date() if hasattr(data_fim, 'date') else data_fim
    dia = data_inicio_ant.date() if hasattr(data_inicio_ant, 'date') else data_inicio_ant
    dfa = data_fim_ant.date() if hasattr(data_fim_ant, 'date') else data_fim_ant
    # M0: vendas instaladas no mês da comissão que batem com churn do mês
    base_m0 = Venda.objects.filter(
        vendedor_id__in=consultores,
        ativo=True,
        status_esteira__nome__iexact='INSTALADA',
        desconto_churn_aplicado_em__isnull=True,
    ).exclude(ordem_servico__isnull=True).exclude(ordem_servico='')
    vendas_m0 = annotate_data_folha_comissao(base_m0).filter(
        data_folha_comissao__isnull=False,
        data_folha_comissao__gte=di,
        data_folha_comissao__lt=df,
    ).only('id', 'ordem_servico', 'data_instalacao', 'data_instalacao_fisica')
    for v in vendas_m0:
        if _norm_os_variantes(v.ordem_servico) & set_os_m0:
            ids_marcar.append(v.id)
    # M-1: vendas instaladas no mês anterior que batem com churn M-1 (ex.: dez/25 descontado em jan/26)
    base_m1 = Venda.objects.filter(
        vendedor_id__in=consultores,
        ativo=True,
        status_esteira__nome__iexact='INSTALADA',
        desconto_churn_aplicado_em__isnull=True,
    ).exclude(ordem_servico__isnull=True).exclude(ordem_servico='')
    vendas_m1 = annotate_data_folha_comissao(base_m1).filter(
        data_folha_comissao__isnull=False,
        data_folha_comissao__gte=dia,
        data_folha_comissao__lt=dfa,
    ).only('id', 'ordem_servico', 'data_instalacao', 'data_instalacao_fisica')
    for v in vendas_m1:
        if _norm_os_variantes(v.ordem_servico) & set_os_m1:
            ids_marcar.append(v.id)
    return ids_marcar


def get_vendas_ids_desconto_recompra_mes(ano, mes):
    """Vendas do mês ainda em aberto cuja O.S. está na base de recompra."""
    from .models import Venda, ImportacaoRecompra

    ano_mes = ano * 100 + mes
    set_os = set()
    for os_val in ImportacaoRecompra.objects.exclude(nr_ordem__isnull=True).exclude(nr_ordem='').values_list('nr_ordem', flat=True):
        set_os.update(_variantes_os(os_val))
    if not set_os:
        return []

    data_inicio = datetime(ano, mes, 1)
    data_fim = datetime(ano, mes + 1, 1) if mes < 12 else datetime(ano + 1, 1, 1)
    di = data_inicio.date()
    df = data_fim.date()
    base = Venda.objects.filter(
        ativo=True,
        status_esteira__nome__iexact='INSTALADA',
        desconto_recompra_aplicado_em__isnull=True,
    ).exclude(ordem_servico__isnull=True).exclude(ordem_servico='').exclude(
        status_comissionamento__nome__iexact='PAGO',
    ).select_related('status_comissionamento', 'status_esteira')
    vendas = annotate_data_folha_comissao(base).filter(
        data_folha_comissao__isnull=False,
        data_folha_comissao__gte=di,
        data_folha_comissao__lt=df,
    )
    return [v.id for v in vendas if venda_recompra_desconta(v, ano_mes, set_os)]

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

    total = _ZERO
    for venda in vendas_list:
        tipo_cliente = tipo_cliente_comissao(venda)
        plano = getattr(venda, 'plano', None)
        chave = plano_tipo_to_chave(plano, tipo_cliente, venda=venda)
        valor = resolver_valor_comissao_venda(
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
