"""Views do domínio PAP / Viabilidade / CNPJ / Agendamento (extraídas de crm_app/views.py na Onda 3D.2)."""
import logging
from django.shortcuts import render
from rest_framework.decorators import api_view, permission_classes
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.views import APIView
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from .models import Venda
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
import logging
import pandas as pd
from datetime import datetime, timedelta, date
from io import BytesIO
import os
import re
import threading
from django.db.models import Count, Q, Sum, F, Func, Value, CharField
from django.utils import timezone
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render  # <--- Adicionado para renderizar HTML
from django.conf import settings
from django.core.exceptions import ValidationError
from rest_framework import generics, viewsets, status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.decorators import api_view, permission_classes, action
from core.validators import validar_cpf, validar_cnpj, validar_cpf_ou_cnpj
from usuarios.permissions import CheckAPIPermission, VendaPermission
import openpyxl 
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from .nio_api import consultar_dividas_nio
from crm_app.utils import (
    is_member,
    verificar_viabilidade_por_cep,
    verificar_viabilidade_por_coordenadas,
    verificar_viabilidade_exata,
    montar_resumo_plano_para_whatsapp,
    validar_venda_para_resumo_auditoria,
    buscar_venda_os_ja_cadastrada,
    mensagem_os_ja_cadastrada,
    vendedor_ou_supervisor_restrito_mes,
    mes_completo_vendedor_supervisor_valido,
    q_venda_acesso_retrieve_vendedor_supervisor,
)
from .models import (
    Operadora, Plano, FormaPagamento, StatusCRM, MotivoPendencia, StatusAgendamento,
    RegraComissao, Cliente, Venda, ImportacaoOsab, ImportacaoChurn,
    CicloPagamento, HistoricoAlteracaoVenda, PagamentoComissao, PagamentoComissaoItem,
    Campanha, ComissaoOperadora, Comunicado, AreaVenda,
    SessaoWhatsapp, DFV, GrupoDisparo, LancamentoFinanceiro,
    AgendamentoDisparo, LogEnvioPerformance, ImportacaoAgendamento, ImportacaoRecompra,
    LogImportacaoAgendamento, LogImportacaoLegado, LogImportacaoRecompra, EstatisticaBotWhatsApp,
    RegraComissaoFaixa, ConfigComissaoVendedor, CidadeOfertaEspecial,
    AnteciparInstalacaoConfig, AnteciparInstalacaoSolicitacao, EsteiraVendasConfig,
    PapConfirmacaoCliente, LembreteInstalacaoEnviado, PossoAnteciparVendedorEnviado,
    ControleTTDiaTratado,
    BoasVindasEnviado, MensagemClienteBoasVindas, StatusBoasVindas, FilaEnvioBoasVindas,
)
from .serializers import (
    OperadoraSerializer, PlanoSerializer, FormaPagamentoSerializer,
    StatusCRMSerializer, MotivoPendenciaSerializer, StatusAgendamentoSerializer, RegraComissaoSerializer,
    RegraComissaoFaixaSerializer, ConfigComissaoVendedorSerializer,
    VendaSerializer, VendaListSerializer, VendaResumoAuditoriaSerializer, VendaCreateSerializer, ClienteSerializer,
    VendaUpdateSerializer, ImportacaoOsabSerializer, ImportacaoChurnSerializer,
    CicloPagamentoSerializer, VendaDetailSerializer,
    CampanhaSerializer, ComissaoOperadoraSerializer, ComunicadoSerializer,
    FaturaM10Serializer, CidadeOfertaEspecialSerializer,
)
import threading
from django.db.models import Q, Count, Sum, Avg
from django.http import HttpResponse
import pandas as pd
from datetime import datetime
import os
from datetime import datetime

logger = logging.getLogger(__name__)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def liberar_pap_bo_view(request):
    """
    Libera todos os logins PAP (remove locks PapBoEmUso).
    Use quando os logins ficaram travados sem uso (ex.: sessão caiu).
    Requer usuário autenticado.
    """
    from crm_app.pool_bo_pap import liberar_todos_bos
    qtd, msg = liberar_todos_bos()
    return Response({"success": True, "liberados": qtd, "message": msg})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def historico_consultas_pap_bo_view(request):
    """
    Lista histórico de consultas das automações ao pool de login PAP.
    """
    from crm_app.models import HistoricoConsultaAutomacaoPAP

    limite_raw = request.GET.get("limite", "200")
    try:
        limite = max(1, min(int(limite_raw), 1000))
    except (TypeError, ValueError):
        limite = 200

    queryset = (
        HistoricoConsultaAutomacaoPAP.objects.select_related(
            "solicitado_por",
            "login_pap_utilizado",
        )
        .order_by("-criado_em")[:limite]
    )

    data = []
    for item in queryset:
        data.append(
            {
                "id": item.id,
                "data_hora": item.criado_em,
                "automacao": item.get_tipo_automacao_display() if item.tipo_automacao else "Não informado",
                "automacao_cod": item.tipo_automacao or "",
                "usuario_solicitante": (
                    item.solicitado_por.username if item.solicitado_por else None
                ),
                "telefone_solicitante": item.telefone_solicitante or "",
                "login_pap_usuario": (
                    item.login_pap_utilizado.username if item.login_pap_utilizado else None
                ),
                "matricula_pap": item.matricula_pap_utilizada or "",
                "status_execucao": item.status_execucao or "",
                "status_execucao_label": item.get_status_execucao_display() if item.status_execucao else "",
                "mensagem_resultado": item.mensagem_resultado or "",
            }
        )

    return Response({"count": len(data), "results": data})


class StatusAgendamentoListCreateView(generics.ListCreateAPIView):
    queryset = StatusAgendamento.objects.all().order_by('ordem', 'nome')
    serializer_class = StatusAgendamentoSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        qs = super().get_queryset()
        ativo = self.request.query_params.get('ativo')
        if ativo is not None:
            ativo_norm = str(ativo).strip().lower()
            if ativo_norm in ('1', 'true', 'sim', 'yes'):
                qs = qs.filter(ativo=True)
            elif ativo_norm in ('0', 'false', 'nao', 'não', 'no'):
                qs = qs.filter(ativo=False)
        return qs


class StatusAgendamentoDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = StatusAgendamento.objects.all().order_by('ordem', 'nome')
    serializer_class = StatusAgendamentoSerializer
    permission_classes = [permissions.IsAuthenticated]


class ImportarCNPJView(APIView):
    """
    Importa arquivos ESTABELE da Receita Federal (30 colunas, separador ;, sem cabeçalho).
    Processamento em streaming para suportar arquivos grandes.
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        import threading
        import tempfile

        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'error': 'Arquivo não enviado.'}, status=400)

        nome = file_obj.name.upper()
        if 'ESTABELE' not in nome and not nome.endswith('.CSV'):
            return Response({
                'error': 'Arquivo deve ser do tipo ESTABELE (Receita Federal) ou CSV. '
                         'Ex: K3241.K03200Y0.D60214.ESTABELE'
            }, status=400)

        try:
            from .models import LogImportacaoEstabelecimentoCNPJ
            from .services.cnpj_estabele_import_service import processar_arquivo_estabele

            log_em_andamento = LogImportacaoEstabelecimentoCNPJ.objects.filter(
                status='PROCESSANDO'
            ).first()
            if log_em_andamento:
                return Response({
                    'error': 'Já existe uma importação CNPJ em andamento. Aguarde finalizar.',
                    'log_id': log_em_andamento.id,
                }, status=409)

            log = LogImportacaoEstabelecimentoCNPJ.objects.create(
                nome_arquivo=file_obj.name,
                usuario=request.user,
                status='PROCESSANDO',
                tamanho_arquivo=0,
            )

            temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.ESTABELE')
            temp_path = temp_file.name
            total_bytes = 0
            for chunk in file_obj.chunks(chunk_size=1024 * 1024):
                temp_file.write(chunk)
                total_bytes += len(chunk)
            temp_file.close()

            LogImportacaoEstabelecimentoCNPJ.objects.filter(id=log.id).update(
                tamanho_arquivo=total_bytes
            )

            aplicar_filtros = request.data.get('aplicar_filtros') in (True, 'true', '1')
            cnae = request.data.get('cnae_fiscal') or None
            municipio = request.data.get('codigo_municipio') or None
            situacao = request.data.get('situacao_cadastral') or None

            def processar_async():
                try:
                    processar_arquivo_estabele(
                        log_id=log.id,
                        arquivo_path=temp_path,
                        aplicar_filtros=aplicar_filtros,
                        cnae_fiscal=cnae,
                        codigo_municipio=municipio,
                        situacao_cadastral=situacao,
                    )
                finally:
                    try:
                        if os.path.exists(temp_path):
                            os.remove(temp_path)
                    except Exception:
                        pass

            threading.Thread(target=processar_async, daemon=True).start()

            return Response({
                'success': True,
                'log_id': log.id,
                'message': 'Importação CNPJ iniciada! O processamento continuará em segundo plano.',
                'status': 'PROCESSANDO',
                'background': True,
            })
        except Exception as e:
            logger.exception("[CNPJ] Erro ao iniciar importação")
            return Response({'error': str(e)}, status=500)


class LogsImportacaoCNPJView(APIView):
    """Lista logs de importação CNPJ Receita Federal"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import LogImportacaoEstabelecimentoCNPJ
        limit = int(request.query_params.get('limit', 20))
        logs = LogImportacaoEstabelecimentoCNPJ.objects.all().order_by('-iniciado_em')[:limit]
        data = []
        for log in logs:
            data.append({
                'id': log.id,
                'nome_arquivo': log.nome_arquivo,
                'status': log.status,
                'tamanho_arquivo': log.tamanho_arquivo,
                'iniciado_em': log.iniciado_em.isoformat() if log.iniciado_em else None,
                'finalizado_em': log.finalizado_em.isoformat() if log.finalizado_em else None,
                'duracao_segundos': log.duracao_segundos,
                'total_linhas': log.total_linhas,
                'total_importadas': log.total_importadas,
                'total_erros': log.total_erros,
                'mensagem': log.mensagem,
                'mensagem_erro': log.mensagem_erro,
                'usuario_nome': log.usuario.username if log.usuario else None,
            })
        return Response({'success': True, 'logs': data})


class ViaCepProxyView(APIView):
    """Proxy para consulta de CEP evitando CORS no frontend (ViaCEP + fallback OpenCEP)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, cep):
        from crm_app.services.cep_endereco import consultar_endereco_cep, normalizar_cep

        cep_limpo = normalizar_cep(cep)
        if len(cep_limpo) != 8:
            return Response({
                'code': 'invalid',
                'error': 'CEP inválido. Informe 8 dígitos.',
            }, status=400)

        resultado = consultar_endereco_cep(cep_limpo)
        status = resultado.get('status')

        if status == 'ok':
            data = dict(resultado['data'])
            fonte = resultado.get('fonte', 'viacep')
            logger.info('[CEP] %s encontrado via %s (usuário %s)', cep_limpo, fonte, request.user)
            data.pop('_fonte', None)
            return Response(data)

        if status == 'not_found':
            logger.info('[CEP] %s não encontrado em ViaCEP nem OpenCEP', cep_limpo)
            return Response({
                'erro': True,
                'code': 'not_found',
                'message': 'CEP não encontrado na base dos Correios.',
            }, status=404)

        detail = resultado.get('detail', '')
        logger.warning('[CEP] %s indisponível: %s', cep_limpo, detail)
        return Response({
            'code': 'unavailable',
            'message': 'Serviço de consulta de CEP temporariamente indisponível. Tente novamente ou preencha manualmente.',
            'detail': detail,
        }, status=502)


class CnpjEstabelecimentosCdoiView(APIView):
    """Lista estabelecimentos CNPJ (base Receita Federal) com filtros múltiplos por CNAE, município e bairro."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import ImportacaoEstabelecimentoCNPJ, DFV

        codigos_municipio = request.query_params.getlist('codigo_municipio') or []
        codigos_municipio = [c.strip() for c in codigos_municipio if c and c.strip()]
        ufs = request.query_params.getlist('uf') or []
        ufs = [u.strip().upper()[:2] for u in ufs if u and u.strip()]
        bairros = request.query_params.getlist('bairro') or []
        bairros = [b.strip() for b in bairros if b and b.strip()]
        cnaes = request.query_params.getlist('cnae') or []
        cnaes = [c.strip().zfill(7) for c in cnaes if c and c.strip()]
        if not cnaes:
            cnaes = ['8112500']
        page = int(request.query_params.get('page', 1))
        limit = min(int(request.query_params.get('limit', 50)), 500)
        format_type = request.query_params.get('format', 'json')

        qs = ImportacaoEstabelecimentoCNPJ.objects.filter(situacao_cadastral='02')
        if cnaes:
            qs = qs.filter(cnae_fiscal__in=cnaes)
        if codigos_municipio:
            qs = qs.filter(codigo_municipio__in=codigos_municipio)
        if ufs:
            qs = qs.filter(uf__in=ufs)
        if bairros:
            qs = qs.filter(bairro__in=bairros)

        total = qs.count()
        # Usar 'export' em vez de 'format' para evitar 404 da content negotiation do DRF
        format_type = (request.query_params.get('export') or request.query_params.get('format') or 'json').strip().lower()

        def _normalize_numero(num):
            """Normaliza número/fachada: parte antes de '(' apenas dígitos (ex: '391 (BL 2)' -> '391')."""
            if num is None:
                return None
            s = str(num).strip().split("(")[0].strip()
            digits = ''.join(c for c in s if c.isdigit())
            return digits if digits else None

        def _build_dfv_map_cep_fachada(pares_cep_num):
            """
            Monta mapa (cep_limpo, num_limpo) -> tipo_viabilidade a partir da base DFV.
            pares_cep_num: set de (cep_limpo, num_limpo) com cep 8 dígitos e num normalizado.
            Também retorna dfv_map_cep_only para fallback quando não acha por CEP+fachada.
            """
            if not pares_cep_num:
                return {}, {}
            ceps_norm = {p[0] for p in pares_cep_num if p[0]}
            dfv_map_cep_num = {}
            dfv_map_cep_only = {}
            try:
                from django.db.models.functions import Replace
                from django.db.models import Value
                qs_dfv = DFV.objects.annotate(
                    cep_limpo=Replace(Replace('cep', Value('-'), Value('')), Value(' '), Value(''))
                ).filter(cep_limpo__in=ceps_norm)
                for dfv_row in qs_dfv.values_list('cep_limpo', 'num_fachada', 'tipo_viabilidade'):
                    cl = (dfv_row[0] or '').strip()
                    num_f = _normalize_numero(dfv_row[1])
                    tv = (dfv_row[2] or '').strip()
                    if not cl:
                        continue
                    key = (cl, num_f)
                    if key not in dfv_map_cep_num or ('VIAVEL' in tv.upper() or 'VIÁVEL' in tv.upper()):
                        dfv_map_cep_num[key] = tv or '-'
                    if cl not in dfv_map_cep_only or ('VIAVEL' in tv.upper() or 'VIÁVEL' in tv.upper()):
                        dfv_map_cep_only[cl] = tv or '-'
            except Exception:
                for row in DFV.objects.filter(cep__in=ceps_norm).values_list('cep', 'num_fachada', 'tipo_viabilidade'):
                    cl = ''.join(c for c in (row[0] or '') if c.isdigit())[:8]
                    num_f = _normalize_numero(row[1])
                    tv = (row[2] or '').strip()
                    if not cl:
                        continue
                    key = (cl, num_f)
                    if key not in dfv_map_cep_num or ('VIAVEL' in tv.upper() or 'VIÁVEL' in tv.upper()):
                        dfv_map_cep_num[key] = tv or '-'
                    if cl not in dfv_map_cep_only or ('VIAVEL' in tv.upper() or 'VIÁVEL' in tv.upper()):
                        dfv_map_cep_only[cl] = tv or '-'
            return dfv_map_cep_num, dfv_map_cep_only

        def _get_retorno_viab(cep_limpo, numero, dfv_map_cep_num, dfv_map_cep_only):
            num_limpo = _normalize_numero(numero)
            if cep_limpo:
                key = (cep_limpo, num_limpo)
                if key in dfv_map_cep_num:
                    return dfv_map_cep_num[key]
                return dfv_map_cep_only.get(cep_limpo, '-')
            return '-'

        if format_type in ('csv', 'xlsx', 'excel'):
            import logging
            _log = logging.getLogger(__name__)
            _log.info('Exportação CNPJ iniciada: %s registros (formato=%s)', total, format_type)
            try:
                rows_list = list(qs.order_by('bairro', 'nome_fantasia').values_list(
                    'cnpj_completo', 'nome_fantasia', 'logradouro', 'numero', 'bairro', 'cep', 'uf', 'codigo_municipio',
                    'ddd_telefone_1', 'telefone_1', 'email', 'cnae_fiscal', 'situacao_cadastral'
                )[:50000])
                pares_cep_num = set()
                for row in rows_list:
                    c = ''.join(x for x in (row[5] or '') if x.isdigit())[:8]
                    n = _normalize_numero(row[3])
                    if c:
                        pares_cep_num.add((c, n))
                dfv_map_cep_num, dfv_map_cep_only = _build_dfv_map_cep_fachada(pares_cep_num)
                from .ibge_municipios import get_nome_municipio_por_codigo
                from .services.cep_lookup import get_municipio_por_cep

                if format_type == 'xlsx' or format_type == 'excel':
                    import io
                    import openpyxl
                    from django.http import HttpResponse
                    wb = openpyxl.Workbook()
                    ws = wb.active
                    ws.title = 'Estabelecimentos'
                    headers = [
                        'CNPJ', 'Nome Fantasia', 'Logradouro', 'Numero', 'Bairro', 'CEP', 'UF', 'Cod.Municipio', 'Município',
                        'Telefone', 'Email', 'CNAE', 'Situacao', 'Retorno Viabilidade (DFV)'
                    ]
                    ws.append(headers)
                    cache_cep_municipio = {}
                    viacep_limit = 500  # evita milhares de chamadas API em exportações grandes
                    for row in rows_list:
                        cep_limpo = ''.join(x for x in (row[5] or '') if x.isdigit())[:8]
                        retorno_viab = _get_retorno_viab(cep_limpo, row[3], dfv_map_cep_num, dfv_map_cep_only)
                        nome_mun = get_nome_municipio_por_codigo(row[7], uf=row[6]) or ''
                        if not nome_mun and cep_limpo and len(cache_cep_municipio) < viacep_limit:
                            nome_mun = get_municipio_por_cep(cep_limpo, cache=cache_cep_municipio) or ''
                        ddd, tel = row[8], row[9]
                        telefone = f"{ddd or ''}{tel or ''}".strip()
                        ws.append(list(row[:8]) + [nome_mun] + [telefone] + list(row[10:13]) + [retorno_viab])
                    buffer = io.BytesIO()
                    wb.save(buffer)
                    buffer.seek(0)
                    _log.info('Exportação CNPJ Excel concluída: %s linhas', len(rows_list))
                    response = HttpResponse(buffer.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                    response['Content-Disposition'] = 'attachment; filename="cnpj_estabelecimentos_cidade_bairro.xlsx"'
                    return response
                else:
                    import csv
                    from django.http import HttpResponse
                    response = HttpResponse(content_type='text/csv; charset=utf-8')
                    response['Content-Disposition'] = 'attachment; filename="cnpj_estabelecimentos_cidade_bairro.csv"'
                    response.write('\ufeff')
                    writer = csv.writer(response, delimiter=';')
                    writer.writerow([
                        'CNPJ', 'Nome Fantasia', 'Logradouro', 'Numero', 'Bairro', 'CEP', 'UF', 'Cod.Municipio', 'Município',
                        'Telefone', 'Email', 'CNAE', 'Situacao', 'Retorno Viabilidade (DFV)'
                    ])
                    cache_cep_municipio = {}
                    viacep_limit = 500
                    for row in rows_list:
                        cep_limpo = ''.join(x for x in (row[5] or '') if x.isdigit())[:8]
                        retorno_viab = _get_retorno_viab(cep_limpo, row[3], dfv_map_cep_num, dfv_map_cep_only)
                        nome_mun = get_nome_municipio_por_codigo(row[7], uf=row[6]) or ''
                        if not nome_mun and cep_limpo and len(cache_cep_municipio) < viacep_limit:
                            nome_mun = get_municipio_por_cep(cep_limpo, cache=cache_cep_municipio) or ''
                        ddd, tel = row[8], row[9]
                        out = list(row[:8]) + [nome_mun] + [f"{ddd or ''}{tel or ''}".strip()] + list(row[10:13]) + [retorno_viab]
                        writer.writerow([(c or '') for c in out])
                    return response
            except Exception as e:
                import logging
                logging.getLogger(__name__).exception('Erro ao exportar CNPJ estabelecimentos')
                return Response({'error': str(e), 'detail': 'Erro ao gerar arquivo. Tente novamente.'}, status=500)

        start = (page - 1) * limit
        rows = qs.order_by('bairro', 'nome_fantasia')[start:start + limit]
        pares_cep_num = set()
        for r in rows:
            c = ''.join(x for x in (r.cep or '') if x.isdigit())[:8]
            n = _normalize_numero(r.numero)
            if c:
                pares_cep_num.add((c, n))
        dfv_map_cep_num, dfv_map_cep_only = _build_dfv_map_cep_fachada(pares_cep_num)
        from .ibge_municipios import get_nome_municipio_por_codigo
        from .services.cep_lookup import get_municipio_por_cep
        cache_cep_municipio = {}
        data = []
        for r in rows:
            cep_limpo = ''.join(x for x in (r.cep or '') if x.isdigit())[:8]
            retorno_viab = _get_retorno_viab(cep_limpo, r.numero, dfv_map_cep_num, dfv_map_cep_only)
            nome_mun = get_nome_municipio_por_codigo(r.codigo_municipio, uf=r.uf) or ''
            if not nome_mun and cep_limpo:
                nome_mun = get_municipio_por_cep(cep_limpo, cache=cache_cep_municipio) or ''
            data.append({
                'cnpj': r.cnpj_completo or '',
                'nome_fantasia': r.nome_fantasia or '',
                'logradouro': r.logradouro or '',
                'numero': r.numero or '',
                'bairro': r.bairro or '',
                'cep': r.cep or '',
                'uf': r.uf or '',
                'codigo_municipio': r.codigo_municipio or '',
                'nome_municipio': nome_mun,
                'telefone': (r.ddd_telefone_1 or '') + (r.telefone_1 or ''),
                'email': r.email or '',
                'cnae': r.cnae_fiscal or '',
                'retorno_viabilidade': retorno_viab,
            })
        return Response({'results': data, 'total': total, 'page': page, 'limit': limit})


class CnpjCnaesCdoiView(APIView):
    """Lista CNAEs distintos da base CNPJ para multi-select (CDOI)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import ImportacaoEstabelecimentoCNPJ
        from django.db.models import Count
        qs = (
            ImportacaoEstabelecimentoCNPJ.objects.filter(cnae_fiscal__isnull=False)
            .exclude(cnae_fiscal='')
            .filter(situacao_cadastral='02')
            .values('cnae_fiscal')
            .annotate(qtd=Count('id'))
            .order_by('cnae_fiscal')
        )
        lista = [{'cnae': x['cnae_fiscal'], 'qtd': x['qtd']} for x in qs[:200]]
        return Response({'cnaes': lista})


class CnpjBairrosCdoiView(APIView):
    """Lista bairros distintos da base CNPJ para multi-select (CDOI). Opcional: filtrar por codigo_municipio/uf."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import ImportacaoEstabelecimentoCNPJ
        from django.db.models import Count
        qs = (
            ImportacaoEstabelecimentoCNPJ.objects.filter(situacao_cadastral='02')
            .exclude(bairro__isnull=True)
            .exclude(bairro='')
        )
        codigos = request.query_params.getlist('codigo_municipio')
        codigos = [c.strip() for c in codigos if c and c.strip()]
        ufs_param = request.query_params.getlist('uf')
        ufs_param = [u.strip().upper()[:2] for u in ufs_param if u and u.strip()]
        if codigos:
            qs = qs.filter(codigo_municipio__in=codigos)
        if ufs_param:
            qs = qs.filter(uf__in=ufs_param)
        qs = qs.values('bairro').annotate(qtd=Count('id')).order_by('bairro')[:1000]
        lista = [{'bairro': x['bairro'], 'qtd': x['qtd']} for x in qs]
        return Response({'bairros': lista})


class CnpjMunicipiosCdoiView(APIView):
    """Lista códigos de município distintos da base CNPJ para dropdown (CDOI). Inclui nome do município via IBGE."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import ImportacaoEstabelecimentoCNPJ
        from django.db.models import Count
        from .ibge_municipios import get_nome_municipio_por_codigo
        qs = (
            ImportacaoEstabelecimentoCNPJ.objects.filter(codigo_municipio__isnull=False)
            .exclude(codigo_municipio='')
            .values('codigo_municipio', 'uf')
            .annotate(qtd=Count('id'))
            .order_by('uf', 'codigo_municipio')
        )
        lista = []
        for x in qs[:500]:
            cod = x['codigo_municipio']
            nome = get_nome_municipio_por_codigo(cod, uf=x['uf'])
            lista.append({
                'codigo_municipio': cod,
                'uf': x['uf'],
                'qtd': x['qtd'],
                'nome_municipio': nome or '',
            })
        return Response({'municipios': lista})


class CnpjUfsCdoiView(APIView):
    """Lista UFs distintas da base CNPJ para multi-select com pesquisa (CDOI)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .models import ImportacaoEstabelecimentoCNPJ
        from django.db.models import Count
        qs = (
            ImportacaoEstabelecimentoCNPJ.objects.filter(situacao_cadastral='02')
            .exclude(uf__isnull=True)
            .exclude(uf='')
            .values('uf')
            .annotate(qtd=Count('id'))
            .order_by('uf')
        )
        lista = [{'uf': x['uf'], 'qtd': x['qtd']} for x in qs]
        return Response({'ufs': lista})


class ImportacaoAgendamentoView(APIView):
    permission_classes = [CheckAPIPermission]
    resource_name = 'importacao_agendamento'
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, *args, **kwargs):
        """
        Recebe arquivo Excel/XLSB e inicia processamento assíncrono.
        Retorna imediatamente com log_id para acompanhamento.
        """
        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'error': 'Nenhum arquivo enviado.'}, status=400)

        # 1. Criar log inicial
        log = LogImportacaoAgendamento.objects.create(
            usuario=request.user,
            nome_arquivo=file_obj.name,
            status='PROCESSANDO'
        )

        # 2. Ler arquivo para memória
        try:
            file_content = file_obj.read()
            file_name = file_obj.name
        except Exception as e:
            log.status = 'ERRO'
            log.mensagem_erro = f'Erro ao ler arquivo: {str(e)}'
            log.finalizado_em = timezone.now()
            log.save()
            return Response({'error': f'Erro ao ler arquivo: {str(e)}'}, status=400)

        # 3. Iniciar thread de processamento
        thread = threading.Thread(
            target=self._processar_agendamento_interno,
            args=(log.id, file_content, file_name)
        )
        thread.daemon = True
        thread.start()

        # 4. Retornar imediatamente
        return Response({
            'success': True,
            'status': 'PROCESSANDO',
            'background': True,
            'log_id': log.id,
            'message': 'Processamento iniciado! Acompanhe o progresso na aba Histórico.'
        }, status=200)

    def _processar_agendamento_interno(self, log_id, file_content, file_name):
        """Processa importação em background"""
        try:
            log = LogImportacaoAgendamento.objects.get(id=log_id)
            
            # Verificar se foi cancelado antes de começar
            log.refresh_from_db()
            if log.status == 'CANCELADO':
                return
            
            # Ler Excel/XLSB em memória (preservando zeros à esquerda em nr_ordem_venda)
            try:
                file_buffer = BytesIO(file_content)
                if file_name.endswith('.xlsb'):
                    # Para .xlsb, tentar usar dtype/converters para forçar nr_ordem_venda como string
                    file_buffer.seek(0)
                    df_sample = pd.read_excel(file_buffer, engine='pyxlsb', nrows=1)
                    file_buffer.seek(0)
                    # Encontrar coluna que parece ser NR_ORDEM_VENDA (case-insensitive, antes da normalização)
                    nr_ordem_venda_col = None
                    for col in df_sample.columns:
                        col_normalizado = str(col).strip().upper().replace(' ', '_')
                        if col_normalizado == 'NR_ORDEM_VENDA':
                            nr_ordem_venda_col = col
                            break
                    # Tentar usar dtype primeiro (se suportado), senão converters
                    if nr_ordem_venda_col:
                        try:
                            df = pd.read_excel(file_buffer, engine='pyxlsb', dtype={nr_ordem_venda_col: str})
                        except (TypeError, ValueError):
                            try:
                                df = pd.read_excel(file_buffer, engine='pyxlsb', converters={nr_ordem_venda_col: lambda x: str(x) if pd.notna(x) else ''})
                            except:
                                df = pd.read_excel(file_buffer, engine='pyxlsb')
                    else:
                        df = pd.read_excel(file_buffer, engine='pyxlsb')
                elif file_name.endswith('.xlsx'):
                    # Para .xlsx, usar openpyxl para forçar nr_ordem_venda como texto
                    try:
                        from openpyxl import load_workbook
                        file_buffer.seek(0)
                        wb = load_workbook(file_buffer, data_only=False, read_only=True)
                        ws = wb.active
                        
                        # Ler cabeçalhos
                        headers = [cell.value for cell in ws[1]]
                        # Encontrar índice da coluna NR_ORDEM_VENDA
                        nr_ordem_venda_idx = None
                        for idx, header in enumerate(headers):
                            if header and str(header).strip().upper().replace(' ', '_') == 'NR_ORDEM_VENDA':
                                nr_ordem_venda_idx = idx
                                break
                        
                        # Ler dados: para NR_ORDEM_VENDA, forçar como string (preserva zeros)
                        data = []
                        for row in ws.iter_rows(min_row=2, values_only=False):
                            row_data = []
                            for idx, cell in enumerate(row):
                                if idx == nr_ordem_venda_idx and cell.value is not None:
                                    # Para NR_ORDEM_VENDA: sempre converter para string (preserva zeros à esquerda)
                                    # Se célula tem formato texto (@) ou se é string, usar direto
                                    if cell.data_type == 's':
                                        row_data.append(str(cell.value))
                                    else:
                                        # Se for número, converter para string formatando sem perder zeros
                                        val = cell.value
                                        # Formatar como string inteiro (sem decimais)
                                        if isinstance(val, (int, float)):
                                            # Para números, converter para int primeiro para evitar .0
                                            if isinstance(val, float) and val.is_integer():
                                                val = int(val)
                                            row_data.append(str(val))
                                        else:
                                            row_data.append(str(val) if val is not None else '')
                                else:
                                    row_data.append(cell.value)
                            data.append(row_data)
                        
                        wb.close()
                        df = pd.DataFrame(data, columns=headers)
                    except Exception as e_openpyxl:
                        # Se openpyxl falhar, ler normalmente
                        file_buffer.seek(0)
                        df = pd.read_excel(file_buffer)
                elif file_name.endswith('.xls'):
                    df = pd.read_excel(file_buffer)
                else:
                    log.status = 'ERRO'
                    log.mensagem_erro = 'Formato inválido. Envie .xlsx, .xls ou .xlsb'
                    log.finalizado_em = timezone.now()
                    log.save()
                    return
            except Exception as e:
                log.status = 'ERRO'
                log.mensagem_erro = f'Erro ao ler arquivo: {str(e)}'
                log.finalizado_em = timezone.now()
                log.save()
                return

            # Normaliza nomes das colunas
            df.columns = [str(col).strip().lower() for col in df.columns]

            log.total_linhas = len(df)
            log.save()

            # Converte datas
            campos_data = ['dt_abertura_ba', 'dt_execucao_particao', 'dt_agendamento']
            campos_datetime = ['dt_inicio_agendamento', 'dt_fim_agendamento', 'dt_inicio_execucao_real', 'dt_fim_execucao_real']

            for campo in campos_data:
                if campo in df.columns:
                    df[campo] = pd.to_datetime(df[campo], errors='coerce')

            for campo in campos_datetime:
                if campo in df.columns:
                    df[campo] = pd.to_datetime(df[campo], errors='coerce')

            # Processa linhas
            registros_criados = 0
            registros_atualizados = 0
            nao_encontrados = 0
            erros = []

            for idx, row in df.iterrows():
                # Verificar se foi cancelado (a cada 100 linhas para não sobrecarregar)
                if idx % 100 == 0:
                    log.refresh_from_db()
                    if log.status == 'CANCELADO':
                        # Marcar como cancelado e sair
                        log.finalizado_em = timezone.now()
                        log.calcular_duracao()
                        log.mensagem_erro = 'Processo cancelado pelo usuário durante o processamento.'
                        log.mensagem = f'Importação cancelada. {registros_criados} registros foram processados antes do cancelamento.'
                        log.save()
                        return
                try:
                    # Construir dicionário de dados, mas evitando campos que contenham 'id' no nome
                    dados = {}
                    campos_permitidos = [
                        'sg_uf', 'nm_municipio', 'indicador', 'cd_nrba', 'st_ba', 'cd_encerramento',
                        'desc_observacao', 'desc_macro_atividade', 'ds_atividade', 'nr_ordem', 
                        'nr_ordem_venda', 'anomes', 'cd_sap_original', 'cd_rede', 'nm_pdv_rel',
                        'rede', 'gp_canal', 'sg_gerencia', 'nm_gc'
                    ]
                    for campo in campos_permitidos:
                        if campo in df.columns:
                            valor = row.get(campo)
                            dados[campo] = str(valor) if pd.notna(valor) else None

                    # Campos de data - conversão melhorada para evitar datas inválidas
                    for campo in campos_data:
                        if campo in df.columns:
                            valor = row[campo]
                            # Verifica se é um Timestamp válido (não NaT)
                            if isinstance(valor, pd.Timestamp) and pd.notna(valor):
                                dados[campo] = valor.date()
                            else:
                                dados[campo] = None

                    # Campos de datetime - conversão melhorada para evitar datas inválidas (1970-01-01)
                    for campo in campos_datetime:
                        if campo in df.columns:
                            valor = row[campo]
                            # Verifica se é um Timestamp válido (não NaT) antes de converter
                            if isinstance(valor, pd.Timestamp) and pd.notna(valor):
                                dt_obj = valor.to_pydatetime()
                                # Validação adicional: não permitir datas muito antigas (antes de 1900)
                                if dt_obj.year >= 1900:
                                    dados[campo] = dt_obj
                                else:
                                    dados[campo] = None
                            else:
                                dados[campo] = None

                    # Garantir que campos de ID/chave primária não sejam passados (proteção contra coluna 'id' na planilha)
                    # Remove qualquer campo relacionado a ID que possa existir na planilha (case-insensitive)
                    campos_para_remover = ['id', 'pk', 'ID', 'PK', 'Id', 'Pk', 'iD', 'pK']
                    for campo in campos_para_remover:
                        if campo in dados:
                            del dados[campo]
                    
                    # Remover também campos que são auto-gerados pelo Django
                    campos_auto = {'id', 'criado_em', 'atualizado_em'}
                    for campo_auto in campos_auto:
                        if campo_auto in dados:
                            del dados[campo_auto]
                    
                    # Normalizar nr_ordem_venda (remover espaços e garantir que não seja vazio)
                    nr_ordem_venda_val = dados.get('nr_ordem_venda')
                    if nr_ordem_venda_val:
                        nr_ordem_venda_val = str(nr_ordem_venda_val).strip()
                        if not nr_ordem_venda_val:
                            nr_ordem_venda_val = None
                        else:
                            # Atualizar o valor normalizado no dicionário para garantir consistência
                            dados['nr_ordem_venda'] = nr_ordem_venda_val
                    
                    # Lógica: Se nr_ordem_venda existir, SEMPRE atualizar (sem depender de comparação de datas)
                    if nr_ordem_venda_val:
                        try:
                            # Buscar registro existente por nr_ordem_venda
                            registro_existente = ImportacaoAgendamento.objects.filter(nr_ordem_venda=nr_ordem_venda_val).first()
                            
                            if registro_existente:
                                # Sempre atualizar quando o registro existe
                                for key, value in dados.items():
                                    setattr(registro_existente, key, value)
                                registro_existente.save()
                                registros_atualizados += 1
                            else:
                                # Não existe, cria novo registro
                                ImportacaoAgendamento.objects.create(**dados)
                                registros_criados += 1
                        except Exception as e_inner:
                            # Se houver erro na busca/atualização, tenta criar normalmente
                            try:
                                ImportacaoAgendamento.objects.create(**dados)
                                registros_criados += 1
                            except:
                                raise e_inner
                    else:
                        # Se não tem nr_ordem_venda, cria normalmente
                        ImportacaoAgendamento.objects.create(**dados)
                        registros_criados += 1

                except Exception as e:
                    erros.append(f"Linha {idx + 2}: {str(e)}")

            # Atualizar log
            log.total_processadas = registros_criados
            log.agendamentos_criados = registros_criados
            log.agendamentos_atualizados = registros_atualizados
            log.nao_encontrados = nao_encontrados
            log.erros_count = len(erros)
            log.finalizado_em = timezone.now()
            
            if erros:
                log.status = 'PARCIAL' if registros_criados > 0 else 'ERRO'
                log.mensagem_erro = '\n'.join(erros[:50])
                log.mensagem = f'{registros_criados} registros importados, {len(erros)} erros'
            else:
                log.status = 'SUCESSO'
                log.mensagem = f'{registros_criados} agendamentos importados com sucesso!'
            
            log.detalhes_json = {
                'registros_criados': registros_criados,
                'erros': erros[:100]
            }
            log.save()

        except Exception as e:
            try:
                log = LogImportacaoAgendamento.objects.get(id=log_id)
                log.status = 'ERRO'
                log.mensagem_erro = str(e)
                log.finalizado_em = timezone.now()
                log.save()
            except:
                pass


def page_validacao_agendamento(request):
    """View para renderizar a página de validação de importações Agendamento"""
    return render(request, 'validacao-agendamento.html')


class LimparBaseCNPJView(APIView):
    """
    Consulta e remove a base local de estabelecimentos CNPJ (Receita Federal).

    Consultas pontuais de CNPJ já usam API externa (ex.: BrasilAPI);
    esta tabela ESTABELE importada só consome armazenamento.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.models import (
            ImportacaoEstabelecimentoCNPJ,
            LogImportacaoEstabelecimentoCNPJ,
        )

        if not request.user.is_staff and not is_member(request.user, ['Admin', 'Diretoria']):
            return Response(
                {'error': 'Apenas administradores podem consultar o tamanho da base CNPJ.'},
                status=403,
            )

        em_andamento = LogImportacaoEstabelecimentoCNPJ.objects.filter(
            status='PROCESSANDO'
        ).exists()
        return Response({
            'success': True,
            'total_registros': ImportacaoEstabelecimentoCNPJ.objects.count(),
            'total_logs': LogImportacaoEstabelecimentoCNPJ.objects.count(),
            'importacao_em_andamento': em_andamento,
        })

    def post(self, request):
        from django.db import connection
        from crm_app.models import (
            ImportacaoEstabelecimentoCNPJ,
            LogImportacaoEstabelecimentoCNPJ,
        )

        if not request.user.is_staff and not is_member(request.user, ['Admin', 'Diretoria']):
            return Response(
                {'error': 'Apenas administradores podem excluir a base CNPJ.'},
                status=403,
            )

        confirmacao = str(request.data.get('confirmacao', '')).strip().upper()
        if confirmacao != 'EXCLUIR CNPJ':
            return Response(
                {
                    'error': 'Confirmação inválida. Envie confirmacao="EXCLUIR CNPJ" para prosseguir.',
                },
                status=400,
            )

        if LogImportacaoEstabelecimentoCNPJ.objects.filter(status='PROCESSANDO').exists():
            return Response(
                {
                    'error': (
                        'Há uma importação CNPJ em andamento. '
                        'Aguarde concluir antes de excluir a base.'
                    ),
                },
                status=409,
            )

        incluir_logs = bool(request.data.get('incluir_logs', True))
        total_cnpj = ImportacaoEstabelecimentoCNPJ.objects.count()
        total_logs = LogImportacaoEstabelecimentoCNPJ.objects.count() if incluir_logs else 0

        if total_cnpj == 0 and (not incluir_logs or total_logs == 0):
            return Response({
                'success': True,
                'mensagem': 'A base CNPJ já está vazia.',
                'registros_removidos': 0,
                'logs_removidos': 0,
            })

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    'TRUNCATE TABLE {} RESTART IDENTITY'.format(
                        connection.ops.quote_name(ImportacaoEstabelecimentoCNPJ._meta.db_table)
                    )
                )
                if incluir_logs:
                    cursor.execute(
                        'TRUNCATE TABLE {} RESTART IDENTITY'.format(
                            connection.ops.quote_name(LogImportacaoEstabelecimentoCNPJ._meta.db_table)
                        )
                    )

            return Response({
                'success': True,
                'mensagem': (
                    f'Base CNPJ excluída com sucesso. '
                    f'{total_cnpj:,} registros removidos'
                    + (f' e {total_logs:,} logs' if incluir_logs else '')
                    + '. Para reduzir o armazenamento faturado no provedor, '
                    'pode ser necessário um VACUUM FULL na tabela (operação de DBA).'
                ),
                'registros_removidos': total_cnpj,
                'logs_removidos': total_logs if incluir_logs else 0,
            })
        except Exception as e:
            return Response({'error': f'Erro ao excluir base CNPJ: {str(e)}'}, status=500)


class CancelarImportacaoAgendamentoView(APIView):
    """Cancela uma importação de Agendamento em andamento"""
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request, log_id):
        try:
            log = LogImportacaoAgendamento.objects.get(id=log_id)
            
            # Verificar se pode cancelar (apenas PROCESSANDO)
            if log.status != 'PROCESSANDO':
                return Response({
                    'success': False,
                    'error': f'Esta importação não pode ser cancelada. Status atual: {log.get_status_display()}'
                }, status=400)
            
            # Marcar como cancelado
            log.status = 'CANCELADO'
            log.finalizado_em = timezone.now()
            log.calcular_duracao()
            log.mensagem_erro = 'Processo cancelado pelo usuário.'
            log.mensagem = 'Importação cancelada pelo usuário antes da conclusão.'
            log.save()
            
            # Mensagem informativa sobre o que pode ter acontecido
            mensagem_info = (
                "Importação cancelada. Possíveis motivos para processos travados:\n"
                "- Arquivo muito grande pode demorar para processar\n"
                "- Problemas de conexão com o banco de dados\n"
                "- Erro não capturado no código de processamento\n"
                "- Thread foi interrompida pelo servidor\n"
                "- Processo lento devido a muitas operações no banco"
            )
            
            return Response({
                'success': True,
                'message': 'Importação cancelada com sucesso.',
                'info': mensagem_info
            })
            
        except LogImportacaoAgendamento.DoesNotExist:
            return Response({
                'success': False,
                'error': 'Log de importação não encontrado.'
            }, status=404)
        except Exception as e:
            return Response({
                'success': False,
                'error': f'Erro ao cancelar importação: {str(e)}'
            }, status=500)


class LogsImportacaoAgendamentoView(APIView):
    """Lista logs de importações Agendamento"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request):
        from .models import LogImportacaoAgendamento
        
        # Buscar últimos 20 logs
        if is_member(request.user, ['Admin', 'Diretoria']):
            logs = LogImportacaoAgendamento.objects.all().order_by('-iniciado_em')[:20]
        else:
            logs = LogImportacaoAgendamento.objects.filter(usuario=request.user).order_by('-iniciado_em')[:20]
        
        logs_data = []
        for log in logs:
            logs_data.append({
                'id': log.id,
                'nome_arquivo': log.nome_arquivo,
                'status': log.status,
                'status_display': log.get_status_display(),
                'iniciado_em': log.iniciado_em.isoformat() if log.iniciado_em else None,
                'finalizado_em': log.finalizado_em.isoformat() if log.finalizado_em else None,
                'duracao_segundos': log.duracao_segundos,
                'total_linhas': log.total_linhas,
                'total_processadas': log.total_processadas,
                'agendamentos_criados': log.agendamentos_criados,
                'agendamentos_atualizados': log.agendamentos_atualizados,
                'nao_encontrados': log.nao_encontrados,
                'erros_count': log.erros_count,
                'mensagem': log.mensagem,
                'mensagem_erro': log.mensagem_erro,
                'usuario': log.usuario.username if log.usuario else 'Sistema',
                'usuario_nome': log.usuario.get_full_name() if log.usuario else 'Sistema',
            })
        
        return Response({
            'success': True,
            'logs': logs_data
        })


class ExportarAgendamentosDiaView(APIView):
    """Exporta agendamentos do dia para envio à operadora"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        from django.utils import timezone
        from datetime import date
        
        # Data para filtrar (padrão: hoje)
        data_str = request.query_params.get('data')
        if data_str:
            try:
                data_filtro = datetime.strptime(data_str, '%Y-%m-%d').date()
            except ValueError:
                data_filtro = timezone.localdate()
        else:
            data_filtro = timezone.localdate()
        
        # Busca vendas agendadas para a data
        vendas = Venda.objects.filter(
            data_agendamento=data_filtro,
            status_esteira__nome__icontains='AGENDADO'
        ).select_related('cliente', 'vendedor', 'plano')
        vendas = filtrar_vendas_por_operadora(vendas, request.user)
        
        # Cria workbook
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Agendamentos"

        # Cabeçalhos conforme modelo
        headers = [
            'Parceiro',
            'Pedido',
            'UF',
            'Cidade',
            'Data/Período de agendamento',
            'Contato parceiro',
            'Contato cliente 1',
            'Contato cliente 2',
            'Contato cliente 3'
        ]
        ws.append(headers)

        # Estilo cabeçalho
        header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF")
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # Dados
        for v in vendas:
            # Formata data e período
            if v.data_agendamento:
                data_fmt = v.data_agendamento.strftime('%d/%m/%Y')
                periodo = v.periodo_agendamento or ''
                data_periodo = f"{data_fmt} - {periodo}" if periodo else data_fmt
            else:
                data_periodo = ''
            
            # Formata telefones (remove formatação, mantém apenas números)
            tel1 = re.sub(r'\D', '', v.telefone1 or '') if v.telefone1 else ''
            tel2 = re.sub(r'\D', '', v.telefone2 or '') if v.telefone2 else ''
            
            ws.append([
                settings.SITE_BRAND,                          # Parceiro (fixo)
                v.ordem_servico or '',             # Pedido (O.S)
                (v.estado or '').upper()[:2],      # UF
                (v.cidade or '').upper(),          # Cidade
                data_periodo,                      # Data/Período de agendamento
                '3198224-3410',                    # Contato parceiro (fixo)
                tel1,                              # Contato cliente 1
                tel2,                              # Contato cliente 2
                ''                                 # Contato cliente 3 (vazio)
            ])

        # Ajusta largura das colunas
        column_widths = [12, 15, 6, 25, 25, 15, 15, 15, 15]
        for i, width in enumerate(column_widths, 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = width

        # Borda fina para todas as células com dados
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )
        for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=len(headers)):
            for cell in row:
                cell.border = thin_border
                if cell.row > 1:  # Dados (não cabeçalho)
                    cell.alignment = Alignment(horizontal="left", vertical="center")

        # Retorna arquivo
        data_arquivo = data_filtro.strftime("%Y%m%d")
        response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename=agendamentos_operadora_{data_arquivo}.xlsx'
        wb.save(response)
        return response


class NioDividasView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        cpf = (request.query_params.get("cpf") or "").strip()
        offset = int(request.query_params.get("offset", 0))
        limit = int(request.query_params.get("limit", 10))

        if not cpf:
            return Response({"detail": "CPF/CNPJ não informado"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Valida CPF/CNPJ mas trata exceção de validação
        try:
            validar_cpf_ou_cnpj(cpf)
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            result = consultar_dividas_nio(
                cpf=cpf,
                offset=offset,
                limit=limit,
                storage_state=getattr(settings, "NIO_STORAGE_STATE", None),
                headless=True,
            )
        except Exception as exc:
            logger.exception("Erro ao consultar dívidas Nio")
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        return Response({
            "invoices": result.get("invoices", []),
            "meta": {
                "api_base": result.get("api_base"),
                "session_id": result.get("session_id"),
                "count": len(result.get("invoices", [])),
            },
        })


