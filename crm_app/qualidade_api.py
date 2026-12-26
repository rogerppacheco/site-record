"""APIs do módulo Qualidade (lentes vencimento/instalação, sync, cobrança)."""
from __future__ import annotations

import logging

from typing import Optional

from rest_framework import permissions, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from django.db.utils import OperationalError, ProgrammingError
from django.http import HttpResponse
from rest_framework.views import APIView

from crm_app.services import qualidade_service as qs
from crm_app.utils import is_member

logger = logging.getLogger(__name__)


def _exige_acesso(user) -> Optional[Response]:
    if not qs.pode_acessar_qualidade(user):
        return Response({'error': 'Sem permissão para o módulo Qualidade'}, status=403)
    return None


def _exige_acesso_fpd(user) -> Optional[Response]:
    if not qs.pode_acessar_fpd_dashboard(user):
        return Response({'error': 'Sem permissão para o Dashboard FPD'}, status=403)
    return None


class PageQualidadeMixin:
    """Helper para checagem de grupo nas pages HTML (JWT no front; reforço no back nas APIs)."""


class QualidadePeriodosView(APIView):
    """GET /api/qualidade/periodos/?lente=vencimento|instalacao"""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        lente = request.GET.get('lente', qs.LENTE_VENCIMENTO)
        indicador = request.GET.get('indicador')
        nm_seg = request.GET.get('nm_seg')
        if request.GET.get('segmento') and nm_seg is None:
            nm_seg = request.GET.get('segmento')
        if not indicador and (lente or qs.LENTE_VENCIMENTO).strip().lower() != qs.LENTE_INSTALACAO:
            foco = qs.obter_foco_tratamento(request.user)
            indicador = foco['indicador']
            if nm_seg is None:
                nm_seg = foco['segmento']
        try:
            return Response(qs.payload_periodos_qualidade(lente, indicador, nm_seg))
        except Exception as e:
            logger.exception('Erro ao listar períodos Qualidade')
            return Response({'error': str(e)}, status=500)


def _filtros_dashboard(request) -> dict:
    return {
        'q': request.GET.get('q'),
        'status': request.GET.get('status'),
        'elegivel': request.GET.get('elegivel'),
        'vendedor': request.GET.get('vendedor'),
        'page': request.GET.get('page', 1),
        'page_size': request.GET.get('page_size', 100),
        'orfao': request.GET.get('orfao'),
        'status_fatura1': request.GET.get('status_fatura1'),
        'fila': request.GET.get('fila', 'todos'),
        'status_tratamento_id': request.GET.get('status_tratamento_id') or request.GET.get('status_tratamento'),
        'conferencia_fpd': request.GET.get('conferencia_fpd'),
        'faixa_atraso': request.GET.get('faixa_atraso') or request.GET.get('faixa'),
        'faturas_pagas': request.GET.get('faturas_pagas') or request.GET.get('faturas_pagas_n'),
        'promessa': request.GET.get('promessa'),
        'indicador': request.GET.get('indicador'),
        'nm_seg': request.GET.get('nm_seg') or request.GET.get('segmento'),
    }


class QualidadeDashboardView(APIView):
    """GET /api/qualidade/dashboard/?lente=&mes=YYYY-MM&q=&status=&elegivel=&page="""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        lente = request.GET.get('lente', qs.LENTE_VENCIMENTO)
        mes = request.GET.get('mes')
        if not mes:
            return Response({'error': 'Parâmetro mes é obrigatório (YYYY-MM)'}, status=400)
        try:
            data = qs.dashboard_qualidade(lente, mes, request.user, _filtros_dashboard(request))
            return Response(data)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro no dashboard Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeExportarBaseView(APIView):
    """GET /api/qualidade/exportar/ — mesma base filtrada da tela, em Excel."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        lente = request.GET.get('lente', qs.LENTE_VENCIMENTO)
        mes = (request.GET.get('mes') or '').strip()
        if not mes:
            return Response({'error': 'Parâmetro mes é obrigatório (YYYY-MM)'}, status=400)
        try:
            conteudo, nome = qs.gerar_excel_base_qualidade(
                lente, mes, request.user, _filtros_dashboard(request),
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao exportar base Qualidade')
            return Response({'error': str(e)}, status=500)
        response = HttpResponse(
            conteudo,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{nome}"'
        return response


class QualidadeFocoTratamentoView(APIView):
    """GET/PUT /api/qualidade/foco-tratamento/ — carteira salva do usuário."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        return Response(qs.obter_foco_tratamento(request.user))

    def put(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            data = qs.salvar_foco_tratamento(
                request.user,
                request.data.get('indicador'),
                request.data.get('segmento') if 'segmento' in request.data else request.data.get('nm_seg'),
            )
        except (OperationalError, ProgrammingError):
            return Response(
                {'error': 'Foco do tratamento ainda não está disponível. Rode as migrações.'},
                status=503,
            )
        return Response(data)


class QualidadeSincronizarFaltantesView(APIView):
    """POST /api/qualidade/sincronizar-faltantes/  body: { mes: YYYY-MM }"""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria', 'Qualidade']):
            return Response({'error': 'Sem permissão'}, status=403)
        mes = request.data.get('mes') or request.data.get('mes_referencia')
        if not mes:
            return Response({'error': 'mes é obrigatório (YYYY-MM)'}, status=400)
        try:
            resultado = qs.sincronizar_faltantes(mes, request.user)
            return Response(resultado)
        except PermissionError as e:
            return Response({'error': str(e)}, status=403)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao sincronizar faltantes')
            return Response({'error': str(e)}, status=500)


class QualidadeAtualizarContatoView(APIView):
    """POST /api/qualidade/contratos/<id>/contato/  body: { telefone?, email? }"""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            resultado = qs.atualizar_contato(
                pk,
                telefone=request.data.get('telefone'),
                email=request.data.get('email'),
            )
            return Response(resultado)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao atualizar contato Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeHistoricoContatoView(APIView):
    """GET /api/qualidade/contratos/<id>/historico-contato/"""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            data = qs.listar_historico_contato_contrato(pk)
            return Response(data)
        except ValueError as e:
            return Response({'error': str(e)}, status=404)
        except Exception as e:
            logger.exception('Erro ao listar histórico contato Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeRegistrarLigacaoView(APIView):
    """POST /api/qualidade/contratos/<id>/registrar-ligacao/
    body: { destino?, sucesso?, detalhe? }
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            sucesso_raw = request.data.get('sucesso', True)
            sucesso = str(sucesso_raw).lower() not in ('0', 'false', 'no', 'nao', 'não')
            resultado = qs.registrar_ligacao_qualidade(
                pk,
                request.user,
                destino=request.data.get('destino') or '',
                sucesso=sucesso,
                detalhe=request.data.get('detalhe') or '',
            )
            return Response(resultado)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao registrar ligação Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeEnviarCobrancaView(APIView):
    """POST /api/qualidade/contratos/<id>/enviar/
    body: { canal: whatsapp|email, fatura_id?, telefone?, email? }

    WhatsApp da tela Qualidade dispara nio_fatura_reducao_sinal_v1.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        canal = (request.data.get('canal') or '').strip().lower()
        fatura_id = request.data.get('fatura_id')
        if fatura_id in (None, '', 0, '0'):
            from crm_app.models import ContratoM10, FaturaM10

            try:
                contrato = ContratoM10.objects.get(pk=pk)
            except ContratoM10.DoesNotExist:
                return Response({'error': 'Contrato não encontrado'}, status=404)
            fatura = (
                FaturaM10.objects.filter(contrato=contrato)
                .exclude(status='PAGO')
                .order_by('numero_fatura')
                .first()
            )
            if not fatura:
                fatura = FaturaM10.objects.filter(contrato=contrato, numero_fatura=1).first()
            if not fatura:
                return Response({'error': 'Nenhuma fatura para envio'}, status=400)
            fatura_id = fatura.id
        try:
            fatura_id = int(fatura_id)
        except (TypeError, ValueError):
            return Response({'error': 'fatura_id inválido'}, status=400)

        try:
            if canal in ('whatsapp', 'wpp', 'zap'):
                confirmar = str(request.data.get('confirmar_reenvio') or '').lower() in (
                    '1', 'true', 'sim',
                )
                resultado = qs.enviar_cobranca_whatsapp(
                    pk,
                    fatura_id,
                    request.user,
                    telefone_override=request.data.get('telefone'),
                    modo='reducao_sinal',
                    confirmar_reenvio=confirmar,
                )
            elif canal in ('email', 'e-mail', 'mail'):
                resultado = qs.enviar_cobranca_email(
                    pk,
                    fatura_id,
                    request.user,
                    email_override=request.data.get('email'),
                )
            else:
                return Response({'error': 'canal deve ser whatsapp ou email'}, status=400)
            if resultado.get('codigo') == 'duplicado_dia':
                return Response(resultado, status=status.HTTP_409_CONFLICT)
            code = status.HTTP_200_OK if resultado.get('ok') else status.HTTP_400_BAD_REQUEST
            return Response(resultado, status=code)
        except Exception as e:
            logger.exception('Erro ao enviar cobrança Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeOrfaosView(APIView):
    """GET /api/qualidade/orfaos/ — contratos órfãos aguardando CPF/vínculo."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        from crm_app.models import ContratoM10

        qs_orf = ContratoM10.objects.filter(orfao=True).order_by('-atualizado_em')[:200]
        data = [
            {
                'id': c.id,
                'ordem_servico': c.ordem_servico or '-',
                'numero_contrato': c.numero_contrato,
                'cliente_nome': c.cliente_nome,
                'cpf_cliente': c.cpf_cliente or '',
                'status_contrato': c.status_contrato,
                'observacao': c.observacao or '',
            }
            for c in qs_orf
        ]
        return Response({'total': len(data), 'contratos': data})


class QualidadeFaltamNoCrmView(APIView):
    """GET /api/qualidade/faltam-no-crm/ — linhas FPD/SPD/TPD sem match no CRM."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        apenas = (request.GET.get('apenas_abertas') or '').strip().lower() in (
            '1', 'true', 'sim', 'yes',
        )
        try:
            data = qs.listar_faltam_no_crm(
                indicador=request.GET.get('indicador'),
                mes=request.GET.get('mes'),
                q=request.GET.get('q'),
                apenas_abertas=apenas,
                page=request.GET.get('page', 1),
                page_size=request.GET.get('page_size', 100),
            )
            return Response(data)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao listar faltam no CRM')
            return Response({'error': str(e)}, status=500)


class QualidadeDashboardFpdNioView(APIView):
    """GET /api/qualidade/dashboard-fpd-nio/?indicador=FPD&meses=6&vendedor_id=&nm_seg=

    Tabela no formato do dashboard Nio (pagas / total / % aberto / faixas).
    Com ``vendedor_id`` filtra pelo vendedor do CRM e usa visão resumida.
    Com ``nm_seg`` filtra Varejo / Empresarial (coluna da planilha FPD).
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso_fpd(request.user)
        if bloqueio:
            return bloqueio
        try:
            data = qs.dashboard_fpd_estilo_nio(
                indicador=request.GET.get('indicador', 'FPD'),
                meses=request.GET.get('meses', 6),
                vendedor_id=request.GET.get('vendedor_id') or request.GET.get('vendedor'),
                nm_seg=request.GET.get('nm_seg') or request.GET.get('segmento'),
                modo=request.GET.get('modo', 'geral'),
            )
            return Response(data)
        except Exception as e:
            logger.exception('Erro no dashboard FPD estilo Nio')
            return Response({'error': str(e)}, status=500)


class QualidadeContratoFaturasView(APIView):
    """GET/POST /api/qualidade/contratos/<id>/faturas/ — painel das 10 faturas."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            return Response(qs.detalhe_contrato_faturas(pk))
        except ValueError as e:
            return Response({'error': str(e)}, status=404)
        except Exception as e:
            logger.exception('Erro ao carregar faturas Qualidade')
            return Response({'error': str(e)}, status=500)

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        faturas = request.data.get('faturas') or []
        try:
            resultado = qs.salvar_faturas_contrato(pk, faturas, request.user)
            return Response(resultado)
        except PermissionError as e:
            return Response({'error': str(e)}, status=403)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao salvar faturas Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeFaturaPdfView(APIView):
    """GET /api/qualidade/faturas/<id>/pdf/ — download ou redirect do PDF."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        from django.http import FileResponse, HttpResponseRedirect
        from crm_app.models import FaturaM10

        try:
            fatura = FaturaM10.objects.get(pk=pk)
        except FaturaM10.DoesNotExist:
            return Response({'error': 'Fatura não encontrada'}, status=404)

        if fatura.arquivo_pdf:
            try:
                return FileResponse(
                    fatura.arquivo_pdf.open('rb'),
                    as_attachment=True,
                    filename=f'fatura_{fatura.numero_fatura}_{fatura.contrato_id}.pdf',
                )
            except Exception as e:
                logger.exception('Erro ao abrir PDF fatura=%s', pk)
                return Response({'error': str(e)}, status=500)

        if fatura.pdf_url:
            return HttpResponseRedirect(fatura.pdf_url)

        return Response({'error': 'PDF não disponível nesta fatura'}, status=404)


class QualidadeFaturaUploadPdfView(APIView):
    """POST /api/qualidade/faturas/<id>/upload-pdf/ — anexa PDF à fatura."""

    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        from crm_app.models import FaturaM10

        arquivo = request.FILES.get('file') or request.FILES.get('pdf')
        if not arquivo:
            return Response({'error': 'Arquivo PDF não enviado'}, status=400)
        try:
            fatura = FaturaM10.objects.get(pk=pk)
        except FaturaM10.DoesNotExist:
            return Response({'error': 'Fatura não encontrada'}, status=404)

        fatura.arquivo_pdf = arquivo
        fatura.save(update_fields=['arquivo_pdf', 'atualizado_em'])
        return Response({
            'ok': True,
            'fatura_id': fatura.id,
            'download_url': f'/api/qualidade/faturas/{fatura.id}/pdf/',
        })


class QualidadeFaturaLimparConferenciaView(APIView):
    """POST /api/qualidade/faturas/<id>/limpar-conferencia-fpd/ — remove Aguard. FPD etc."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            resultado = qs.limpar_conferencia_fpd_fatura(pk, request.user)
            return Response(resultado)
        except PermissionError as e:
            return Response({'error': str(e)}, status=403)
        except ValueError as e:
            return Response({'error': str(e)}, status=404)
        except Exception as e:
            logger.exception('Erro ao limpar conferência FPD fatura=%s', pk)
            return Response({'error': str(e)}, status=500)


class QualidadeBuscarNioOpcoesView(APIView):
    """POST /api/qualidade/contratos/<id>/buscar-nio/
    body: { numero_fatura: 1 }
    Lista opções da Nio para o BO aceitar/recusar.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        numero = request.data.get('numero_fatura')
        try:
            numero = int(numero)
        except (TypeError, ValueError):
            return Response({'error': 'numero_fatura inválido'}, status=400)
        try:
            data = qs.buscar_opcoes_nio_fatura(pk, numero, request.user)
            return Response(data)
        except PermissionError as e:
            return Response({'error': str(e)}, status=403)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro busca Nio opções Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeAplicarNioOpcaoView(APIView):
    """POST /api/qualidade/contratos/<id>/aplicar-nio/
    body: { fatura_id, opcao, token?, api_base?, session_id?, cpf? }
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        fatura_id = request.data.get('fatura_id')
        opcao = request.data.get('opcao') or {}
        try:
            fatura_id = int(fatura_id)
        except (TypeError, ValueError):
            return Response({'error': 'fatura_id inválido'}, status=400)
        if not isinstance(opcao, dict) or not opcao:
            return Response({'error': 'opcao é obrigatória'}, status=400)
        try:
            resultado = qs.aplicar_opcao_nio_fatura(
                pk,
                fatura_id,
                opcao,
                request.user,
                token=request.data.get('token') or '',
                api_base=request.data.get('api_base') or '',
                session_id=request.data.get('session_id') or '',
                cpf=request.data.get('cpf') or '',
            )
            return Response(resultado)
        except PermissionError as e:
            return Response({'error': str(e)}, status=403)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao aplicar opção Nio Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeStatusTratamentoView(APIView):
    """GET lista opções | PATCH/POST atualiza status do contrato.

    GET  /api/qualidade/status-tratamento/
    POST /api/qualidade/contratos/<id>/status-tratamento/  body: { status_id }
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        return Response({'status': qs.listar_status_tratamento_qualidade()})


class QualidadeAtualizarStatusTratamentoView(APIView):
    """POST/PATCH /api/qualidade/contratos/<id>/status-tratamento/  body: { status_id|null }"""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk: int):
        return self._atualizar(request, pk)

    def patch(self, request, pk: int):
        return self._atualizar(request, pk)

    def _atualizar(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria', 'Qualidade']):
            return Response({'error': 'Sem permissão para alterar status de tratamento'}, status=403)
        status_id = request.data.get('status_id', request.data.get('status_tratamento_id'))
        try:
            resultado = qs.atualizar_status_tratamento_contrato(pk, status_id)
            return Response(resultado)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao atualizar status tratamento Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeBuscaNioStatusView(APIView):
    """GET /api/qualidade/busca-nio/<id>/ — progresso da busca bulk Nio."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk: int):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            return Response(qs.status_busca_nio(pk))
        except ValueError as e:
            return Response({'error': str(e)}, status=404)
        except Exception as e:
            logger.exception('Erro status busca Nio Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeMatchNioUltimoView(APIView):
    """GET /api/qualidade/match-nio/ultimo/ — último relatório do job 22h–7h."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        try:
            from crm_app.services.nio_match_service import ultimo_relatorio_match_noturno

            return Response(ultimo_relatorio_match_noturno())
        except Exception as e:
            logger.exception('Erro relatório match Nio')
            return Response({'error': str(e)}, status=500)


class QualidadeCobrancaPreviewView(APIView):
    """GET /api/qualidade/cobranca/preview/?data=YYYY-MM-DD — contadores do dia."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        data_str = (request.GET.get('data') or '').strip()
        data_ref = None
        if data_str:
            try:
                from datetime import date as date_cls
                data_ref = date_cls.fromisoformat(data_str)
            except ValueError:
                return Response({'error': 'data inválida (use YYYY-MM-DD)'}, status=400)
        try:
            limite_raw = request.GET.get('limite')
            limite = None if limite_raw in (None, '') else int(limite_raw)
        except (TypeError, ValueError):
            limite = None
        try:
            return Response(qs.preview_cobranca_templates_dia(data_ref=data_ref, limite_job=limite))
        except Exception as e:
            logger.exception('Erro preview cobrança Qualidade')
            return Response({'error': str(e)}, status=500)


class QualidadeGestaoEnviosView(APIView):
    """GET /api/qualidade/cobranca/envios/ — painel de logs + preview do dia."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        data_str = (request.GET.get('data') or '').strip()
        data_ref = None
        if data_str:
            try:
                from datetime import date as date_cls
                data_ref = date_cls.fromisoformat(data_str)
            except ValueError:
                return Response({'error': 'data inválida (use YYYY-MM-DD)'}, status=400)

        sucesso_param = (request.GET.get('sucesso') or '').strip().lower()
        sucesso: Optional[bool] = None
        if sucesso_param in ('1', 'true', 'sim'):
            sucesso = True
        elif sucesso_param in ('0', 'false', 'nao', 'não'):
            sucesso = False

        try:
            page = int(request.GET.get('page') or 1)
            page_size = int(request.GET.get('page_size') or 50)
        except (TypeError, ValueError):
            page, page_size = 1, 50

        try:
            data = qs.listar_gestao_envios_qualidade(
                data_ref=data_ref,
                origem=(request.GET.get('origem') or '').strip(),
                sucesso=sucesso,
                canal=(request.GET.get('canal') or 'WHATSAPP').strip(),
                q=(request.GET.get('q') or '').strip(),
                page=page,
                page_size=page_size,
            )
            return Response(data)
        except Exception as e:
            logger.exception('Erro gestão envios Qualidade')
            return Response({'error': str(e)}, status=500)

    def post(self, request):
        from crm_app.models import WhatsAppIntegracaoConfig
        from crm_app.services.whatsapp_config_service import update_whatsapp_config
        from crm_app.views_whatsapp_admin import _usuario_pode_gerenciar_whatsapp

        if not _usuario_pode_gerenciar_whatsapp(request.user):
            return Response(
                {'error': 'Sem permissão para alterar envios a clientes'},
                status=status.HTTP_403_FORBIDDEN,
            )

        acao = request.data.get('acao')
        if acao == 'toggle_envios_cliente_ativos':
            try:
                atual = WhatsAppIntegracaoConfig.objects.filter(pk=1).values_list(
                    'envios_cliente_ativos', flat=True
                ).first()
                cfg = update_whatsapp_config(
                    user=request.user,
                    envios_cliente_ativos=not bool(atual),
                )
                return Response({'status': 'ok', 'envios_cliente_ativos': cfg.envios_cliente_ativos})
            except ValueError as e:
                return Response({'error': str(e)}, status=400)
            except Exception as e:
                return Response({'error': str(e)}, status=500)
                
        return Response({'error': 'Ação inválida'}, status=400)


class QualidadeEnviarAtrasadosView(APIView):
    """GET preview | POST dispara nio_fatura_reducao_sinal_v1 aos atrasados da aba Tratamento.

    GET  /api/qualidade/cobranca/enviar-atrasados/?mes=YYYY-MM&lente=&fila=
    POST /api/qualidade/cobranca/enviar-atrasados/  body: { mes, lente, fila, forcar? }
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        mes = (request.GET.get('mes') or '').strip()
        if not mes:
            return Response({'error': 'mes é obrigatório (YYYY-MM)'}, status=400)
        try:
            return Response(
                qs.preview_envio_atrasados(
                    lente=request.GET.get('lente') or qs.LENTE_VENCIMENTO,
                    mes=mes,
                    fila=request.GET.get('fila') or qs.FILA_ATRASADOS,
                )
            )
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro preview reenvio atrasados Qualidade')
            return Response({'error': str(e)}, status=500)

    def post(self, request):
        bloqueio = _exige_acesso(request.user)
        if bloqueio:
            return bloqueio
        mes = (request.data.get('mes') or '').strip()
        if not mes:
            return Response({'error': 'mes é obrigatório (YYYY-MM)'}, status=400)
        fila = request.data.get('fila') or qs.FILA_ATRASADOS
        lente = request.data.get('lente') or qs.LENTE_VENCIMENTO
        forcar = str(request.data.get('forcar') or '').lower() in ('1', 'true', 'sim')
        try:
            data = qs.iniciar_envio_atrasados_async(
                lente=lente,
                mes=mes,
                user=request.user,
                fila=fila,
                forcar=forcar,
            )
            code = (
                status.HTTP_202_ACCEPTED
                if data.get('iniciado')
                else status.HTTP_200_OK
            )
            return Response(data, status=code)
        except ValueError as e:
            return Response({'error': str(e)}, status=400)
        except Exception as e:
            logger.exception('Erro ao iniciar reenvio atrasados Qualidade')
            return Response({'error': str(e)}, status=500)
