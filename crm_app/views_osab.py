"""Views e helpers do domínio OSAB (extraídos de crm_app/views.py na Onda 3D.2)."""
import logging
from django.shortcuts import render
from rest_framework.decorators import api_view, permission_classes
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from .models import Venda
from rest_framework.decorators import api_view, permission_classes
import logging
import pandas as pd
import numpy as np
from datetime import datetime, timedelta, date
from io import BytesIO
import re
import unicodedata
import threading
from django.db import transaction, IntegrityError
from django.db.models import Count, Q, Sum, F, Func, Value, CharField
from django.utils import timezone
from django.contrib.auth import get_user_model, authenticate
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render  # <--- Adicionado para renderizar HTML
from rest_framework import generics, viewsets, status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.decorators import api_view, permission_classes, action
from .whatsapp_service import WhatsAppService
from usuarios.permissions import CheckAPIPermission, VendaPermission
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
from datetime import datetime

logger = logging.getLogger(__name__)

def get_osab_bot_user():
    User = get_user_model()
    bot, created = User.objects.get_or_create(
        username='OSAB_IMPORT',
        defaults={
            'first_name': 'OSAB',
            'last_name': 'Automático',
            'email': 'osab_import@sistema.local',
            'is_active': True,
            'password': 'senha_temporaria_validacao_sistema'
        }
    )
    if created:
        bot.set_unusable_password()
        bot.save()
    return bot


class ImportacaoOsabView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    # Deve coincidir com ImportacaoOsab._meta.model_name → permissão crm_app.add_importacaoosab
    resource_name = 'importacaoosab'
    parser_classes = [MultiPartParser, FormParser]

    def _clean_key(self, key):
        if pd.isna(key) or key is None: return None
        return str(key).replace('.0', '').strip()
    
    def _normalize_pedido(self, pedido):
        """Normaliza pedido: mantém valor exato da planilha, apenas remove espaços e .0 se for número float"""
        if pd.isna(pedido) or pedido is None: return None
        pedido_str = str(pedido).strip()
        # Se terminar com .0 (conversão de float), remove apenas o .0, mas mantém zeros à esquerda
        if pedido_str.endswith('.0'):
            pedido_str = pedido_str[:-2]
        return pedido_str

    def _variantes_pedido_osab(self, pedido):
        """Variantes de PEDIDO/O.S. para cruzamento CRM × ImportacaoOsab (zeros à esquerda, etc.)."""
        from crm_app.churn_os_utils import os_variantes

        norm = self._normalize_pedido(pedido)
        if not norm:
            return set()
        return os_variantes(norm)

    def _build_osab_documento_set(self, documentos):
        """Conjunto de chaves para match incluindo variantes de cada documento OSAB."""
        osab_set = set()
        for doc in documentos:
            if doc is None:
                continue
            osab_set.update(self._variantes_pedido_osab(doc))
        return osab_set

    def _pedido_consta_no_osab_set(self, pedido, osab_set):
        if not osab_set:
            return False
        return bool(self._variantes_pedido_osab(pedido) & osab_set)

    def _normalize_text(self, text):
        if not text: return ""
        text = str(text).upper().strip()
        import unicodedata
        return ''.join(c for c in unicodedata.normalize('NFD', text) if unicodedata.category(c) != 'Mn')

    def _status_osab_permitido_com_bloqueio(self, status_osab_raw, target_status_esteira):
        """Retorna True quando status pode atualizar mesmo com bloqueio OSAB marcado."""
        status_norm = self._normalize_text(status_osab_raw)
        target_norm = self._normalize_text(target_status_esteira.nome) if target_status_esteira else ""

        permitidos = {
            "INSTALADA",
            "INSTALADO",
            "CANCELADA",
            "CANCELADO",
            "INSTALADA OUTRO PDV",
            "NAO CONSTA NA OSAB",
        }
        return status_norm in permitidos or target_norm in permitidos

    def _enviar_mensagens_background(self, lista_mensagens):
        svc = WhatsAppService()
        for telefone, texto in lista_mensagens:
            try:
                svc.enviar_mensagem_texto(telefone, texto)
            except Exception as e:
                print(f"Erro envio background thread: {e}")

    def _sincronizar_seq_historico(self):
        """Garante que a sequence do histórico não esteja atrasada (evita PK duplicada)."""
        self._sincronizar_sequence_pg(
            HistoricoAlteracaoVenda,
            'crm_historico_alteracao_venda',
            'histórico',
        )

    def _sincronizar_seq_osab(self):
        """Garante que a sequence da importação OSAB não esteja atrasada (evita PK duplicada)."""
        self._sincronizar_sequence_pg(
            ImportacaoOsab,
            'crm_importacao_osab',
            'OSAB',
        )

    def _sincronizar_sequence_pg(self, model, table_name: str, label: str) -> None:
        """Ajusta sequence Postgres sem abortar a transaction.atomic() pai.

        setval(0) é inválido (mínimo 1). Em tabela vazia usamos setval(1, false)
        para o próximo nextval retornar 1. Falhas ficam em savepoint isolado.
        """
        try:
            from django.db import connection, transaction
            from django.db.models import Max

            max_id = model.objects.aggregate(max_id=Max('id')).get('max_id') or 0
            with transaction.atomic():
                with connection.cursor() as cursor:
                    if max_id <= 0:
                        cursor.execute(
                            "SELECT setval(pg_get_serial_sequence(%s, 'id'), 1, false);",
                            [table_name],
                        )
                    else:
                        cursor.execute(
                            "SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, true);",
                            [table_name, max_id],
                        )
        except Exception as e:
            print(f"Aviso: não foi possível sincronizar sequence da {label}: {e}")

    def _salvar_snapshots_reversao_osab(self, log_id, snapshots_list):
        """Persiste snapshots (um por venda) para permitir reversão da importação."""
        if not snapshots_list:
            return 0
        from crm_app.models import LogImportacaoOSABSnapshotVenda

        by_venda = {}
        for item in snapshots_list:
            vid = item.get('venda_id')
            if vid:
                by_venda[vid] = item

        objs = [
            LogImportacaoOSABSnapshotVenda(
                log_id=log_id,
                venda_id=item['venda_id'],
                ordem_servico=(item.get('ordem_servico') or '')[:50],
                origem=item.get('origem', LogImportacaoOSABSnapshotVenda.ORIGEM_PLANILHA),
                valores_antes=item.get('valores_antes') or {},
            )
            for item in by_venda.values()
        ]
        LogImportacaoOSABSnapshotVenda.objects.bulk_create(objs, batch_size=2000, ignore_conflicts=True)
        return len(objs)

    @staticmethod
    def _janela_cobertura_osab(df):
        """
        Período de abertura de pedidos coberto pela planilha OSAB: (início, fim), ambos date.
        Início = menor DATA_ABERTURA; fim = DT_REF - 1 dia (a base reflete até o dia anterior
        à referência) ou, sem DT_REF, a maior DATA_ABERTURA. None se não der para determinar.
        """
        import datetime as _dt

        def _datas(col):
            if col not in df.columns:
                return []
            datas = []
            for v in df[col]:
                if v is None:
                    continue
                d = v.date() if isinstance(v, _dt.datetime) else v
                if isinstance(d, _dt.date):
                    datas.append(d)
            return datas

        aberturas = _datas('DATA_ABERTURA')
        if not aberturas:
            return None
        inicio = min(aberturas)
        refs = _datas('DT_REF')
        fim = (min(refs) - _dt.timedelta(days=1)) if refs else max(aberturas)
        if fim < inicio:
            return None
        return inicio, fim

    def _marcar_vendas_ausentes_na_osab(
        self, log_id, total_registros_import, osab_bot, snapshots_reversao=None, pedidos_validos_planilha=0,
        janela_cobertura=None,
    ):
        """
        Após gravar a importação: vendas ativas com O.S. que não existem em ImportacaoOsab.
        - Só considera pedidos com data de abertura (ou criação, se sem abertura) dentro do período
          coberto pela planilha (janela_cobertura) e antes do dia atual. Pedidos abertos depois do fim
          da cobertura (dia corrente, fim de semana) ou antes do início (importação de mês antigo)
          não são tocados.
        - Esteira INSTALADA: não altera (ausência na base espelho não prova outro PDV;
          ex.: PAP marcou INSTALADA antes da planilha refletir o pedido).
        - Demais status -> NÃO CONSTA NA OSAB.
        Não envia WhatsApp. Não executa se a planilha tiver 0 linhas ou 0 pedidos válidos
        (evita marcar o CRM inteiro quando o arquivo não trouxe PEDIDO utilizável).
        """
        from django.db import connection, transaction
        from django.db.models import Q
        from django.utils import timezone
        from crm_app.models import LogImportacaoOSAB, ImportacaoOsab, Venda, StatusCRM, HistoricoAlteracaoVenda

        from crm_app.osab_revert_utils import serializar_venda_snapshot_osab
        from crm_app.models import LogImportacaoOSABSnapshotVenda

        if snapshots_reversao is None:
            snapshots_reversao = []

        out = {
            'crm_sem_osab_nao_consta': 0,
            'crm_sem_osab_outro_pdv': 0,
            'crm_sem_osab_ignoradas_mesmo_dia': 0,
            'crm_sem_osab_ignoradas_apos_cobertura': 0,
            'crm_sem_osab_ignoradas_antes_cobertura': 0,
            'pos_processamento_ausentes_pulado': False,
            'pos_processamento_ausentes_motivo': '',
        }
        if not total_registros_import:
            out['pos_processamento_ausentes_pulado'] = True
            out['pos_processamento_ausentes_motivo'] = 'Planilha sem linhas de dados.'
            return out

        if not pedidos_validos_planilha:
            out['pos_processamento_ausentes_pulado'] = True
            out['pos_processamento_ausentes_motivo'] = (
                'Nenhum pedido válido na planilha; cruzamento CRM×OSAB '
                '(INSTALADA OUTRO PDV / NÃO CONSTA NA OSAB) não executado.'
            )
            return out

        if not janela_cobertura:
            out['pos_processamento_ausentes_pulado'] = True
            out['pos_processamento_ausentes_motivo'] = (
                'Período coberto pela planilha não identificado (DT_REF / DATA_ABERTURA); '
                'cruzamento CRM×OSAB não executado.'
            )
            return out
        cobertura_inicio, cobertura_fim = janela_cobertura
        out['cobertura_inicio'] = cobertura_inicio.isoformat()
        out['cobertura_fim'] = cobertura_fim.isoformat()

        LogImportacaoOSAB.objects.filter(id=log_id).update(
            mensagem='Verificando vendas no CRM ausentes da base OSAB...'
        )

        osab_set = self._build_osab_documento_set(
            ImportacaoOsab.objects.values_list('documento', flat=True).iterator(chunk_size=8000)
        )

        if not osab_set:
            return out

        st_nao = StatusCRM.objects.filter(tipo='Esteira', nome__iexact='NÃO CONSTA NA OSAB').first()
        if not st_nao:
            st_nao = StatusCRM.objects.filter(tipo='Esteira', nome__iexact='NAO CONSTA NA OSAB').first()
        st_outro = StatusCRM.objects.filter(tipo='Esteira', nome__iexact='INSTALADA OUTRO PDV').first()
        if not st_nao:
            print("Aviso OSAB: cadastre o status Esteira 'NÃO CONSTA NA OSAB' no CRM.")
            return out

        hoje = timezone.localdate()
        vendas_atualizar = []
        historicos_criar = []

        qs = Venda.objects.filter(ativo=True).exclude(
            Q(ordem_servico__isnull=True) | Q(ordem_servico='')
        ).select_related('status_esteira')

        for venda in qs.iterator(chunk_size=2000):
            os_str = (venda.ordem_servico or '').strip()
            if not os_str:
                continue
            if self._pedido_consta_no_osab_set(os_str, osab_set):
                continue

            if venda.data_abertura:
                da = venda.data_abertura
                ref_d = timezone.localtime(da).date() if timezone.is_aware(da) else da.date()
            else:
                dc = venda.data_criacao
                ref_d = timezone.localtime(dc).date() if timezone.is_aware(dc) else dc.date()
            if ref_d >= hoje:
                out['crm_sem_osab_ignoradas_mesmo_dia'] += 1
                continue
            if ref_d > cobertura_fim:
                out['crm_sem_osab_ignoradas_apos_cobertura'] += 1
                continue
            if ref_d < cobertura_inicio:
                out['crm_sem_osab_ignoradas_antes_cobertura'] += 1
                continue

            se = venda.status_esteira
            if se:
                if st_outro and se.id == st_outro.id:
                    continue
                if se.id == st_nao.id:
                    continue

            nome_se = (se.nome if se else '') or ''
            nome_u = nome_se.upper()
            # INSTALADA: não rebaixar só por ausência na base espelho (PAP/OSAB delta).
            if nome_u == 'INSTALADA' or (
                'INSTALADA' in nome_u and 'OUTRO PDV' not in nome_u and 'NAO CONSTA' not in nome_u
                and 'NÃO CONSTA' not in nome_u
            ):
                continue

            target = st_nao

            if se and se.id == target.id:
                continue

            old_nome = se.nome if se else '(vazio)'
            snapshots_reversao.append({
                'venda_id': venda.id,
                'ordem_servico': os_str,
                'origem': LogImportacaoOSABSnapshotVenda.ORIGEM_AUSENTE_OSAB,
                'valores_antes': serializar_venda_snapshot_osab(venda),
            })
            venda.status_esteira = target
            vendas_atualizar.append(venda)
            historicos_criar.append(
                HistoricoAlteracaoVenda(
                    venda=venda,
                    usuario=osab_bot,
                    alteracoes={
                        'status_esteira': (
                            f"De '{old_nome}' para '{target.nome}' "
                            f"(O.S. não consta na base OSAB após importação)"
                        )
                    },
                )
            )
            out['crm_sem_osab_nao_consta'] += 1

        if not vendas_atualizar:
            return out

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                Venda.objects.bulk_update(vendas_atualizar, ['status_esteira'], batch_size=2000)
            if historicos_criar:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                    self._sincronizar_seq_historico()
                    HistoricoAlteracaoVenda.objects.bulk_create(historicos_criar, batch_size=2000)
        except Exception as e:
            print(f"Erro ao marcar vendas sem OSAB: {e}")
            raise

        return out

    def post(self, request, *args, **kwargs):
        if not (
            request.user.has_perm('crm_app.add_importacaoosab')
            or is_member(request.user, ['Admin', 'Diretoria', 'BackOffice'])
        ):
            return Response(
                {'error': 'Sem permissão para importar base OSAB.'},
                status=403
            )

        file_obj = request.FILES.get('file')
        if not file_obj: return Response({'error': 'Nenhum arquivo enviado.'}, status=400)
        
        opcao_front = str(request.data.get('enviar_whatsapp', 'true')).lower() == 'true'
        usuario = request.user
        pode_decidir = is_member(usuario, ['Diretoria', 'Admin'])
        flag_enviar_whatsapp = opcao_front if pode_decidir else True
        
        if not flag_enviar_whatsapp:
            print(f"--- Importação OSAB SILENCIOSA iniciada por: {usuario.username} ---")

        # Criar log antes de processar
        from crm_app.models import LogImportacaoOSAB
        log = LogImportacaoOSAB.objects.create(
            usuario=usuario,
            nome_arquivo=file_obj.name,
            status='PROCESSANDO',
            tamanho_arquivo=file_obj.size,
            enviar_whatsapp=flag_enviar_whatsapp
        )

        # Ler arquivo para memória ANTES de spawnar thread
        try:
            file_content = file_obj.read()
            file_name = file_obj.name
        except Exception as e:
            log.status = 'ERRO'
            log.mensagem_erro = f'Erro ao ler arquivo: {str(e)}'
            log.finalizado_em = timezone.now()
            log.calcular_duracao()
            log.save()
            return Response({'error': f'Erro leitura arquivo: {str(e)}'}, status=400)

        # Processar em background
        import threading
        thread = threading.Thread(
            target=self._processar_osab_interno,
            args=(log.id, file_content, file_name, flag_enviar_whatsapp)
        )
        thread.daemon = True
        thread.start()

        return Response({
            'success': True,
            'message': 'Importação OSAB iniciada! Processamento em andamento...',
            'log_id': log.id,
            'detalhes': 'O processamento está sendo executado em background. Atualize a página em alguns minutos para ver o resultado.',
        }, status=200)

    def _serialize_date_for_json(self, value):
        """Converte objetos date/datetime para string ISO para serialização JSON"""
        from datetime import date, datetime
        if value is None:
            return None
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        return value

    def _processar_osab_interno(self, log_id, file_content, file_name, flag_enviar_whatsapp):
        """Processamento OSAB em background thread"""
        from io import BytesIO
        from django.utils import timezone
        from crm_app.models import LogImportacaoOSAB
        
        try:
            log = LogImportacaoOSAB.objects.get(id=log_id)
            LogImportacaoOSAB.objects.filter(id=log_id).update(
                mensagem='Lendo arquivo OSAB...'
            )
            
            # Ler DataFrame do conteúdo
            try:
                file_buffer = BytesIO(file_content)
                # Usar openpyxl para forçar leitura de PEDIDO como texto (preserva zeros mesmo se salvo como número)
                if file_name.endswith('.xlsb'): 
                    # Para .xlsb, tentar usar dtype/converters para forçar PEDIDO como string
                    # Primeiro ler uma amostra para descobrir nome da coluna
                    file_buffer.seek(0)
                    df_sample = pd.read_excel(file_buffer, engine='pyxlsb', nrows=1)
                    file_buffer.seek(0)
                    # Encontrar coluna que parece ser PEDIDO (case-insensitive, antes da normalização)
                    pedido_col = None
                    for col in df_sample.columns:
                        col_normalizado = str(col).strip().upper().replace(' ', '_')
                        if col_normalizado == 'PEDIDO':
                            pedido_col = col  # Manter nome original da coluna
                            break
                    # Tentar usar dtype primeiro (se suportado), senão converters
                    if pedido_col:
                        try:
                            # Tentar dtype primeiro (pyxlsb pode suportar em algumas versões)
                            df = pd.read_excel(file_buffer, engine='pyxlsb', dtype={pedido_col: str})
                        except (TypeError, ValueError):
                            # Se dtype não funcionar, usar converters
                            try:
                                df = pd.read_excel(file_buffer, engine='pyxlsb', converters={pedido_col: lambda x: str(x) if pd.notna(x) else ''})
                            except:
                                # Se converters também falhar, ler normalmente
                                df = pd.read_excel(file_buffer, engine='pyxlsb')
                    else:
                        df = pd.read_excel(file_buffer, engine='pyxlsb')
                elif file_name.endswith('.xlsx'): 
                    # Para .xlsx, usar openpyxl para forçar PEDIDO como texto
                    try:
                        from openpyxl import load_workbook
                        file_buffer.seek(0)
                        wb = load_workbook(file_buffer, data_only=False, read_only=True)
                        ws = wb.active
                        
                        # Ler cabeçalhos
                        headers = [cell.value for cell in ws[1]]
                        # Encontrar índice da coluna PEDIDO
                        pedido_idx = None
                        for idx, header in enumerate(headers):
                            if header and str(header).strip().upper().replace(' ', '_') == 'PEDIDO':
                                pedido_idx = idx
                                break
                        
                        # Ler dados: para PEDIDO, forçar como string (preserva zeros)
                        data = []
                        for row in ws.iter_rows(min_row=2, values_only=False):
                            row_data = []
                            for idx, cell in enumerate(row):
                                if idx == pedido_idx and cell.value is not None:
                                    # Para PEDIDO: sempre converter para string (preserva zeros à esquerda)
                                    # Se célula tem formato texto (@) ou se é string, usar direto
                                    if cell.data_type == 's':
                                        row_data.append(str(cell.value))
                                    else:
                                        # Se for número, converter para string formatando sem perder zeros
                                        # Usar internal_value se disponível, senão value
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
                    except Exception as e:
                        # Fallback para pandas normal se openpyxl falhar
                        file_buffer.seek(0)
                        df_sample = pd.read_excel(file_buffer, nrows=1)
                        file_buffer.seek(0)
                        pedido_col = None
                        for col in df_sample.columns:
                            if str(col).strip().upper().replace(' ', '_') == 'PEDIDO':
                                pedido_col = col
                                break
                        if pedido_col:
                            df = pd.read_excel(file_buffer, converters={pedido_col: lambda x: str(x) if pd.notna(x) else ''})
                        else:
                            df = pd.read_excel(file_buffer)
                elif file_name.endswith('.xls'): 
                    # Para .xls antigo, usar pandas normal com converters
                    file_buffer.seek(0)
                    df_sample = pd.read_excel(file_buffer, nrows=1)
                    file_buffer.seek(0)
                    pedido_col = None
                    for col in df_sample.columns:
                        if str(col).strip().upper().replace(' ', '_') == 'PEDIDO':
                            pedido_col = col
                            break
                    if pedido_col:
                        df = pd.read_excel(file_buffer, converters={pedido_col: lambda x: str(x) if pd.notna(x) else ''})
                    else:
                        df = pd.read_excel(file_buffer)
                else: 
                    raise ValueError('Formato inválido')
            except Exception as e:
                log.status = 'ERRO'
                log.mensagem_erro = f'Erro leitura arquivo: {str(e)}'
                log.finalizado_em = timezone.now()
                log.calcular_duracao()
                log.save()
                return

                # 1. Normalização dos nomes das colunas (inclui layout Portal Parceiros)
            from crm_app.portal_parceiros_import_utils import normalizar_colunas_osab

            df = normalizar_colunas_osab(df)

            def _coluna_tem_valores(col_nome):
                if col_nome not in df.columns:
                    return False
                serie = df[col_nome].astype(str).str.replace('nan', '').str.strip()
                return serie.ne('').any()

            if not _coluna_tem_valores('PEDIDO'):
                for alt_col in ('NR_ORDEM', 'NR_ORDEM_ORIGINAL', 'NUMERO_BA'):
                    if _coluna_tem_valores(alt_col):
                        df['PEDIDO'] = df[alt_col]
                        print(f"[OSAB] Coluna PEDIDO vazia/ausente; usando {alt_col} como PEDIDO.")
                        break
            
            # 1.1 Validação de tipos de colunas esperadas
            colunas_esperadas_tipo = {
                'PRODUTO': 'TEXTO',
                'UF': 'TEXTO',
                'DT_REF': 'DATA',
                'PEDIDO': 'TEXTO',
                'SEGMENTO': 'TEXTO',
                'LOCALIDADE': 'TEXTO',
                'CELULA': 'TEXTO',
                'ID_BUNDLE': 'TEXTO',
                'TELEFONE': 'NÚMERO',
                'VELOCIDADE': 'TEXTO',
                'MATRICULA_VENDEDOR': 'TEXTO',
                'CLASSE_PRODUTO': 'TEXTO',
                'NOME_CNAL': 'TEXTO',
                'PDV_SAP': 'NÚMERO',
                'DESCRICAO': 'TEXTO',
                'DATA_ABERTURA': 'DATA E HORA',
                'DATA_FECHAMENTO': 'DATA E HORA',
                'SITUACAO': 'TEXTO',
                'CLASSIFICACAO': 'TEXTO',
                'DATA_AGENDAMENTO': 'DATA E HORA',
                'COD_PENDENCIA': 'NÚMERO',
                'DESC_PENDENCIA': 'TEXTO',
                'NUMERO_BA': 'TEXTO',
                'FG_VENDA_VALIDA': 'NÚMERO',
                'DESC_MOTIVO_ORDEM': 'TEXTO',
                'DESC_SUB_MOTIVO_ORDEM': 'TEXTO',
                'MEIO_PAGAMENTO': 'TEXTO',
                'CAMPANHA': 'TEXTO',
                'FLG_MEI': 'TEXTO',
                'NM_DIRETORIA': 'TEXTO',
                'NM_REGIONAL': 'TEXTO',
                'CD_REDE': 'NÚMERO',
                'GP_CANAL': 'TEXTO',
                'NM_PDV_REL': 'TEXTO',
                'GERENCIA': 'TEXTO',
                'NM_GC': 'TEXTO',
                'NR_ORDEM_ORIGINAL': 'TEXTO',
                'MOTIVO_CANCELAMENTO': 'TEXTO',
                'SUBMOTIVO_CANCELAMENTO': 'TEXTO',
            }
            # Log de colunas faltantes (apenas informativo, não bloqueia importação)
            colunas_faltantes = set(colunas_esperadas_tipo.keys()) - set(df.columns)
            if colunas_faltantes:
                log.mensagem_erro = f'Colunas esperadas não encontradas: {", ".join(sorted(colunas_faltantes))}. A importação continuará com as colunas disponíveis.'
                log.save()
            
            # Garantir que PEDIDO seja tratado como string para preservar zeros à esquerda
            if 'PEDIDO' in df.columns:
                # Converter para string (já foi lido como texto via openpyxl se .xlsx)
                df['PEDIDO'] = df['PEDIDO'].astype(str)
                # Remover 'nan' string (valores nulos do pandas convertidos para string)
                df['PEDIDO'] = df['PEDIDO'].replace('nan', '')
            
            # ==============================================================================
            # 2. PARSER DE DATA "INTELIGENTE" (Versão Corrigida para Conflito de Imports)
            # ==============================================================================
            def smart_date_parser(val):
                # Importação local com alias para evitar conflito com 'from datetime import datetime'
                import datetime as dt_sys 
                import pandas as pd # Garantir pandas aqui também

                # Se for nulo ou vazio (nunca Series/DataFrame — evita "ambiguous")
                if val is None or val == '':
                    return None
                if isinstance(val, (pd.Series, pd.DataFrame)):
                    return None
                try:
                    if pd.isna(val):
                        return None
                except (ValueError, TypeError):
                    return None
                
                # Caso A: O Pandas/Engine já leu como objeto de data (datetime)
                # Verifica se é instância de datetime.datetime, datetime.date ou pd.Timestamp
                if isinstance(val, (dt_sys.datetime, dt_sys.date, pd.Timestamp)):
                    return val.date() if hasattr(val, 'date') else val

                # Caso B: É um número (Serial do Excel - ex: 45279.54)
                if isinstance(val, (float, int)):
                    try:
                        # Excel começa em 30/12/1899
                        return (dt_sys.datetime(1899, 12, 30) + dt_sys.timedelta(days=float(val))).date()
                    except:
                        return None

                # Caso C: É Texto (String) - Onde mora o perigo "04/12/2025  13:00:00"
                s_val = str(val).strip()
                
                # Tenta encontrar padrão DD/MM/AAAA via Regex (ignora o resto da string)
                # Usa 're' que deve estar importado no topo ou aqui
                import re 
                match_br = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', s_val)
                if match_br:
                    d, m, y = match_br.groups()
                    try:
                        return dt_sys.date(int(y), int(m), int(d))
                    except ValueError:
                        pass # Data inválida matematicamente (ex: 30/02)

                # Tenta encontrar padrão AAAA-MM-DD
                match_iso = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})', s_val)
                if match_iso:
                    y, m, d = match_iso.groups()
                    try:
                        return dt_sys.date(int(y), int(m), int(d))
                    except ValueError:
                        pass

                return None
            # ==============================================================================

            from crm_app.osab_datetime_utils import (
                format_osab_datetime_local,
                osab_datetimes_differ,
                osab_datetime_to_aware,
                parse_osab_datetime,
            )

            # Colunas só-data; DATA_ABERTURA preserva data+hora (datetime)
            cols_data = ['DT_REF', 'DATA_FECHAMENTO', 'DATA_AGENDAMENTO']
            for col in cols_data:
                if col not in df.columns:
                    continue
                alvo = df[col]
                if isinstance(alvo, pd.DataFrame):
                    # Coluna duplicada — mantém a primeira e descarta as demais
                    df = df.loc[:, ~df.columns.duplicated()].copy()
                    alvo = df[col]
                df[col] = alvo.apply(smart_date_parser)
            if 'DATA_ABERTURA' in df.columns:
                alvo_ab = df['DATA_ABERTURA']
                if isinstance(alvo_ab, pd.DataFrame):
                    df = df.loc[:, ~df.columns.duplicated()].copy()
                    alvo_ab = df['DATA_ABERTURA']
                df['DATA_ABERTURA'] = alvo_ab.apply(parse_osab_datetime)
            
            df = df.replace({np.nan: None, pd.NaT: None})
            janela_cobertura = self._janela_cobertura_osab(df)

            total_registros = len(df)
            LogImportacaoOSAB.objects.filter(id=log_id).update(
                total_registros=total_registros,
                total_processadas=0,
                mensagem=f'Preparando dados... 0/{total_registros}'
            )

            # --- PREPARAÇÃO DO BANCO DE DADOS ---
            status_esteira_map = {s.nome.upper(): s for s in StatusCRM.objects.filter(tipo='Esteira')}
            status_tratamento_map = {s.nome.upper(): s for s in StatusCRM.objects.filter(tipo='Tratamento')}
            
            mapa_pagamentos = {}
            for fp in FormaPagamento.objects.filter(ativo=True):
                mapa_pagamentos[self._normalize_text(fp.nome)] = fp
            
            motivo_pendencia_map = {}
            for m in MotivoPendencia.objects.all():
                match = re.match(r'^(\d+)', m.nome.strip())
                if match: motivo_pendencia_map[match.group(1)] = m
            
            motivo_padrao_osab, _ = MotivoPendencia.objects.get_or_create(nome="VALIDAR OSAB", defaults={'tipo_pendencia': 'Operacional'})
            motivo_sem_agenda, _ = MotivoPendencia.objects.get_or_create(nome="APROVISIONAMENTO S/ DATA", defaults={'tipo_pendencia': 'Sistêmica'})

            # Obter pedidos mantendo valor exato da planilha (já convertido para string na linha 2408)
            lista_pedidos_raw = df['PEDIDO'].dropna().tolist() if 'PEDIDO' in df.columns else []
            # Normalizar pedidos mantendo valor exato (apenas remover .0 se for float convertido)
            lista_pedidos_limpos = set()
            lista_pedidos_match = set()
            for p in lista_pedidos_raw:
                p_str = str(p).strip()
                if p_str and p_str != 'nan':
                    # Se terminar com .0 (conversão de float para string), remove apenas o .0
                    if p_str.endswith('.0'):
                        p_str = p_str[:-2]
                    if p_str:  # Garantir que não está vazio após processamento
                        lista_pedidos_limpos.add(p_str)
                        lista_pedidos_match.update(self._variantes_pedido_osab(p_str))

            vendas_filtradas = Venda.objects.filter(
                ativo=True,
                ordem_servico__in=lista_pedidos_match,
            ).select_related('vendedor', 'status_esteira', 'status_tratamento')
            
            # Mapa pedido (e variantes) -> venda CRM
            vendas_map = {}
            for v in vendas_filtradas:
                for key in self._variantes_pedido_osab(v.ordem_servico):
                    vendas_map.setdefault(key, v)
            osab_bot = get_osab_bot_user()

            # Buscar OSAB existentes (inclui variantes de PEDIDO para match)
            osab_existentes = {}
            for obj in ImportacaoOsab.objects.filter(documento__in=lista_pedidos_match):
                for key in self._variantes_pedido_osab(obj.documento):
                    osab_existentes.setdefault(key, obj)

            from crm_app.esteira_eventos_utils import (
                ORIGEM_OSAB,
                VendaEsteiraSnap,
                registrar_eventos_venda_esteira,
            )

            osab_criar, osab_atualizar, vendas_atualizar, historicos_criar, eventos_criar = [], [], [], [], []
            fila_mensagens_whatsapp = []
            from crm_app.osab_revert_utils import serializar_venda_snapshot_osab
            from crm_app.models import LogImportacaoOSABSnapshotVenda
            snapshots_reversao = []

            coluna_map = {
                'PRODUTO': 'produto', 'UF': 'uf', 'DT_REF': 'dt_ref', 'PEDIDO': 'documento',
                'SEGMENTO': 'segmento', 'LOCALIDADE': 'localidade', 'CELULA': 'celula',
                'ID_BUNDLE': 'id_bundle', 'TELEFONE': 'telefone', 'VELOCIDADE': 'velocidade',
                'MATRICULA_VENDEDOR': 'matricula_vendedor', 'CLASSE_PRODUTO': 'classe_produto',
                'NOME_CNAL': 'nome_canal', 'PDV_SAP': 'pdv_sap', 'DESCRICAO': 'descricao',
                'DATA_ABERTURA': 'data_abertura', 'DATA_FECHAMENTO': 'data_fechamento',
                'SITUACAO': 'situacao', 'CLASSIFICACAO': 'classificacao',
                'DATA_AGENDAMENTO': 'data_agendamento', 'COD_PENDENCIA': 'cod_pendencia',
                'DESC_PENDENCIA': 'desc_pendencia', 'NUMERO_BA': 'numero_ba',
                'FG_VENDA_VALIDA': 'fg_venda_valida', 'DESC_MOTIVO_ORDEM': 'desc_motivo_ordem',
                'DESC_SUB_MOTIVO_ORDEM': 'desc_sub_motivo_ordem', 'MEIO_PAGAMENTO': 'meio_pagamento',
                'CAMPANHA': 'campanha', 'FLG_MEI': 'flg_mei', 'NM_DIRETORIA': 'nm_diretoria',
                'NM_REGIONAL': 'nm_regional', 'CD_REDE': 'cd_rede', 'GP_CANAL': 'gp_canal',
                'GERENCIA': 'gerencia', 'NM_GC': 'gc', 'NR_ORDEM_ORIGINAL': 'nr_ordem_original',
            }

            STATUS_MAP = {
                'CONCLUÍDO': 'INSTALADA', 'CONCLUIDO': 'INSTALADA', 'EXECUTADO': 'INSTALADA',
                'PENDÊNCIA CLIENTE': 'PENDENCIADA', 'PENDENCIA CLIENTE': 'PENDENCIADA',
                'PENDÊNCIA TÉCNICA': 'PENDENCIADA', 'PENDENCIA TECNICA': 'PENDENCIADA',
                'CANCELADO': 'CANCELADA', 'EM CANCELAMENTO': 'CANCELADA',
                'AGENDADO': 'AGENDADO', 'DRAFT': 'DRAFT', 
                'AGUARDANDO PAGAMENTO': 'AGUARDANDO PAGAMENTO'
            }
            
            report = {
                "status": "sucesso", "total_registros": len(df), "criados": 0, "atualizados": 0,
                "vendas_encontradas": 0, "ja_corretos": 0, "erros": [], "logs_detalhados": [],
                "ignorados_dt_ref": 0, "bloqueados_flag_osab": 0, "arquivo_excel_b64": None,
                "pedidos_validos_planilha": 0,
                "pos_processamento_ausentes_pulado": False,
                "pos_processamento_ausentes_motivo": "",
            }

            def _normalize_dt_ref(val):
                import datetime as dt_sys
                if val is None:
                    return None
                if isinstance(val, dt_sys.datetime):
                    return val.date()
                if isinstance(val, dt_sys.date):
                    return val
                return None

            # --- LOOP PRINCIPAL ---
            records = df.to_dict('records')
            progress_step = 5000

            for index, row in enumerate(records):
                log_item = {
                    "linha": index + 2,
                    "pedido": str(row.get('PEDIDO')),
                    "status_osab": str(row.get('SITUACAO')),
                    "dt_ref_planilha": self._serialize_date_for_json(row.get('DT_REF')),
                    "dt_ref_crm": None,
                    "consta_osab": "NAO",
                    "consta_crm": "NAO",
                    "resultado_osab": "",
                    "resultado_crm": "",
                    "detalhe": ""
                }
                try:
                    # A. ImportacaoOsab
                    dados_model = {}
                    for col_planilha, campo_model in coluna_map.items():
                        val = row.get(col_planilha)
                        if col_planilha in ('PEDIDO', 'NR_ORDEM_ORIGINAL'):
                            # Manter valor exato da planilha (já está como string preservando zeros)
                            val = self._normalize_pedido(val)  # Apenas remove .0 se for float convertido
                        elif col_planilha == 'DATA_ABERTURA' and val:
                            val = osab_datetime_to_aware(val)
                        dados_model[campo_model] = val
                    
                    doc_chave = dados_model.get('documento')
                    if not doc_chave: 
                        log_item["resultado_osab"] = "IGNORADO"
                        log_item["resultado_crm"] = "IGNORADO"
                        log_item["detalhe"] = "PEDIDO vazio ou inválido"
                        report["logs_detalhados"].append(log_item)
                        continue

                    report["pedidos_validos_planilha"] += 1

                    if doc_chave in osab_existentes:
                        obj = osab_existentes[doc_chave]
                        dt_ref_nova = _normalize_dt_ref(dados_model.get('dt_ref'))
                        dt_ref_atual = _normalize_dt_ref(getattr(obj, 'dt_ref', None))
                        log_item["consta_osab"] = "SIM"
                        log_item["dt_ref_crm"] = self._serialize_date_for_json(dt_ref_atual)
                        # Se a DT_REF nova for mais antiga (menor que), não atualiza nem altera a venda
                        # Se for igual ou maior, atualiza (permite atualização quando é igual)
                        if dt_ref_atual and (dt_ref_nova is None or dt_ref_nova < dt_ref_atual):
                            log_item["resultado_osab"] = "IGNORADO_DT_REF_ANTIGA"
                            log_item["resultado_crm"] = "IGNORADO_DT_REF_ANTIGA"
                            log_item["detalhe"] = f"DT_REF planilha ({dt_ref_nova}) < DT_REF CRM ({dt_ref_atual})"
                            report["ignorados_dt_ref"] += 1
                            report["logs_detalhados"].append(log_item)
                            continue

                        mudou = False
                        for k, v in dados_model.items():
                            if getattr(obj, k) != v:
                                setattr(obj, k, v)
                                mudou = True
                        if mudou:
                            osab_atualizar.append(obj)
                            log_item["resultado_osab"] = "ATUALIZADO_OSAB"
                        else:
                            log_item["resultado_osab"] = "SEM_MUDANCA_OSAB"
                    else:
                        osab_criar.append(ImportacaoOsab(**dados_model))
                        log_item["resultado_osab"] = "CRIADO_OSAB"

                    # B. Venda CRM
                    venda = vendas_map.get(doc_chave)
                    if not venda:
                        log_item["resultado_crm"] = "NAO_ENCONTRADO_CRM"
                        log_item["consta_crm"] = "NAO"
                        report["logs_detalhados"].append(log_item)
                        continue
                    
                    log_item["consta_crm"] = "SIM"
                    report["vendas_encontradas"] += 1
                    valores_antes_reversao = serializar_venda_snapshot_osab(venda)
                    sit_osab_raw = str(row.get('SITUACAO', '')).strip().upper()
                    if sit_osab_raw in ["NONE", "NAN"]: sit_osab_raw = ""

                    target_status_esteira = None
                    target_status_tratamento = None
                    target_data_agenda = None
                    target_motivo_pendencia = None
                    
                    houve_alteracao = False
                    detalhes_hist = {}
                    msg_whatsapp_desta_venda = None
                    snap_venda_osab = VendaEsteiraSnap.from_venda(venda)

                    is_fraude = "PAYMENT_NOT_AUTHORIZED" in sit_osab_raw
                    if not sit_osab_raw or is_fraude:
                        pgto_raw = self._normalize_text(row.get('MEIO_PAGAMENTO'))
                        if "CARTAO" in pgto_raw:
                            st_reprovado = status_tratamento_map.get("REPROVADO CARTÃO DE CRÉDITO")
                            if st_reprovado: target_status_tratamento = st_reprovado
                    
                    elif sit_osab_raw == "EM APROVISIONAMENTO":
                        # Aqui usamos a data já limpa pelo parser inteligente
                        dt_ag = row.get('DATA_AGENDAMENTO') 
                        
                        # Validação simples: se existe, o parser já garantiu que é uma data válida
                        if dt_ag and dt_ag.year >= 2000:
                            target_status_esteira = status_esteira_map.get("AGENDADO")
                            target_data_agenda = dt_ag
                        else:
                            target_status_esteira = status_esteira_map.get("PENDENCIADA")
                            target_motivo_pendencia = motivo_sem_agenda
                    
                    else:
                        nome_est = STATUS_MAP.get(sit_osab_raw)
                        if not nome_est:
                            if sit_osab_raw.startswith("DRAFT"): nome_est = "DRAFT"
                            elif "AGUARDANDO PAGAMENTO" in sit_osab_raw: nome_est = "AGUARDANDO PAGAMENTO"
                            elif "REPROVADO" in sit_osab_raw: nome_est = "REPROVADO CARTÃO DE CRÉDITO"
                        if nome_est: target_status_esteira = status_esteira_map.get(nome_est)

                    if venda.bloquear_atualizacao_status_osab and not self._status_osab_permitido_com_bloqueio(
                        sit_osab_raw,
                        target_status_esteira,
                    ):
                        log_item["resultado_crm"] = "BLOQUEADO_FLAG_OSAB"
                        log_item["detalhe"] = (
                            "Atualizacao OSAB bloqueada por configuracao do pedido "
                            "(bloquear_atualizacao_status_osab=true)."
                        )
                        report["bloqueados_flag_osab"] = report.get("bloqueados_flag_osab", 0) + 1
                        historicos_criar.append(
                            HistoricoAlteracaoVenda(
                                venda=venda,
                                usuario=osab_bot,
                                alteracoes={
                                    "osab_bloqueado": (
                                        f"Tentativa bloqueada para status OSAB '{sit_osab_raw or '(vazio)'}'. "
                                        "Somente INSTALADA, CANCELADA, INSTALADA OUTRO PDV e NAO CONSTA NA OSAB "
                                        "podem atualizar quando o bloqueio estiver marcado."
                                    )
                                },
                            )
                        )
                        logger.info(
                            "[OSAB] Atualizacao bloqueada para venda=%s os=%s status_osab='%s'",
                            venda.id,
                            venda.ordem_servico,
                            sit_osab_raw or "",
                        )
                        report["logs_detalhados"].append(log_item)
                        continue

                    # --- 1. DATA DE ABERTURA (data + hora, alinhada à OSAB) ---
                    nova_data_abertura = row.get('DATA_ABERTURA')
                    if nova_data_abertura:
                        nova_dt_abertura = osab_datetime_to_aware(nova_data_abertura)
                        if nova_dt_abertura and osab_datetimes_differ(
                            venda.data_abertura, nova_dt_abertura
                        ):
                            antes_ab = format_osab_datetime_local(venda.data_abertura)
                            depois_ab = format_osab_datetime_local(nova_dt_abertura)
                            detalhes_hist['data_abertura'] = f"De '{antes_ab}' para '{depois_ab}'"
                            venda.data_abertura = nova_dt_abertura
                            houve_alteracao = True

                    # Aplica Alterações Status Tratamento
                    if target_status_tratamento and venda.status_tratamento != target_status_tratamento:
                        detalhes_hist['status_tratamento'] = f"De '{venda.status_tratamento}' para '{target_status_tratamento.nome}'"
                        venda.status_tratamento = target_status_tratamento
                        houve_alteracao = True

                    # Aplica Alterações Status Esteira
                    if target_status_esteira:
                        if venda.status_esteira != target_status_esteira:
                            detalhes_hist['status_esteira'] = f"De '{venda.status_esteira}' para '{target_status_esteira.nome}'"
                            venda.status_esteira = target_status_esteira
                            houve_alteracao = True
                            if 'PENDEN' not in target_status_esteira.nome.upper(): venda.motivo_pendencia = None
                        
                        nome_est_upper = target_status_esteira.nome.upper()

                        if 'INSTALADA' in nome_est_upper:
                            nova_dt = row.get('DATA_FECHAMENTO')
                            if nova_dt and nova_dt.year >= 2000:
                                data_inst_atual = venda.data_instalacao
                                if not data_inst_atual or data_inst_atual != nova_dt:
                                    detalhes_hist['data_instalacao'] = f"Nova: {nova_dt}"
                                    venda.data_instalacao = nova_dt
                                    houve_alteracao = True
                            
                            if houve_alteracao and venda.vendedor and venda.vendedor.tel_whatsapp:
                                dt_fmt = venda.data_instalacao.strftime('%d/%m') if venda.data_instalacao else "Hoje"
                                msg_whatsapp_desta_venda = (venda.vendedor.tel_whatsapp, f"✅ *VENDA INSTALADA (OSAB)*\n\n*Cliente:* {venda.cliente.nome_razao_social}\n*OS:* {venda.ordem_servico}\n*Data:* {dt_fmt}")

                        elif 'AGENDADO' in nome_est_upper:
                            nova_dt_ag = target_data_agenda or row.get('DATA_AGENDAMENTO')
                            if nova_dt_ag and nova_dt_ag.year >= 2000:
                                data_ag_atual = venda.data_agendamento
                                if not data_ag_atual or data_ag_atual != nova_dt_ag:
                                    detalhes_hist['data_agendamento'] = f"Nova: {nova_dt_ag}"
                                    venda.data_agendamento = nova_dt_ag
                                    houve_alteracao = True
                            
                            if houve_alteracao and venda.vendedor and venda.vendedor.tel_whatsapp:
                                dt_fmt = venda.data_agendamento.strftime('%d/%m') if venda.data_agendamento else "S/D"
                                msg_whatsapp_desta_venda = (venda.vendedor.tel_whatsapp, f"📅 *VENDA AGENDADA (OSAB)*\n\n*Cliente:* {venda.cliente.nome_razao_social}\n*OS:* {venda.ordem_servico}\n*Data:* {dt_fmt}")

                        elif 'PENDEN' in nome_est_upper:
                            novo_motivo = target_motivo_pendencia
                            cod_raw = row.get('COD_PENDENCIA', '')
                            cod_str = str(cod_raw).replace('.0', '').strip()
                            digits_only = re.sub(r'\D', '', cod_str)
                            if not novo_motivo:
                                # COD_PENDENCIA: match apenas pelo código numérico completo (ex.: 4 dígitos).
                                # Não usar prefixo de 2 dígitos — evita colidir 1234 vs 1256 (ambos "12").
                                novo_motivo = None
                                if digits_only:
                                    novo_motivo = motivo_pendencia_map.get(digits_only)
                                    # Lista oficial (ex.: pendencias_completas.csv) usa 4 dígitos com zeros à esquerda (0009-…).
                                    if not novo_motivo and len(digits_only) <= 4:
                                        novo_motivo = motivo_pendencia_map.get(
                                            digits_only.zfill(4)
                                        )
                                    if not novo_motivo and len(digits_only) >= 4:
                                        novo_motivo = motivo_pendencia_map.get(digits_only[:4])
                                # Código informado na OSAB mas sem cadastro no CRM → fallback histórico.
                                # COD em branco/nulo → não altera o motivo que o usuário definiu no CRM.
                                if not novo_motivo and digits_only:
                                    novo_motivo = motivo_padrao_osab

                            if novo_motivo is not None:
                                if venda.motivo_pendencia_id != novo_motivo.id:
                                    detalhes_hist['motivo_pendencia'] = f"Novo: {novo_motivo.nome}"
                                    venda.motivo_pendencia = novo_motivo
                                    houve_alteracao = True

                            if houve_alteracao and venda.vendedor and venda.vendedor.tel_whatsapp:
                                nome_motivo_zap = (
                                    novo_motivo.nome
                                    if novo_motivo
                                    else (
                                        venda.motivo_pendencia.nome
                                        if venda.motivo_pendencia
                                        else 'Não informado'
                                    )
                                )
                                msg_whatsapp_desta_venda = (venda.vendedor.tel_whatsapp, f"⚠️ *VENDA PENDENCIADA (OSAB)*\n\n*Cliente:* {venda.cliente.nome_razao_social}\n*OS:* {venda.ordem_servico}\n*Motivo:* {nome_motivo_zap}")

                    # Pagamento
                    pgto_osab_raw = row.get('MEIO_PAGAMENTO')
                    if pgto_osab_raw:
                        pgto_norm = self._normalize_text(pgto_osab_raw)
                        novo_fp = mapa_pagamentos.get(pgto_norm)
                        if not novo_fp:
                            for k, v in mapa_pagamentos.items():
                                if pgto_norm in k or k in pgto_norm: novo_fp = v; break
                        if novo_fp and (not venda.forma_pagamento or venda.forma_pagamento.id != novo_fp.id):
                            detalhes_hist['forma_pagamento'] = f"Novo: {novo_fp.nome}"
                            venda.forma_pagamento = novo_fp
                            houve_alteracao = True

                    # Conclusão
                    if houve_alteracao:
                        log_item["resultado_crm"] = "ATUALIZADO_CRM"
                        log_item["detalhe"] = "; ".join([f"{k}: {v}" for k, v in detalhes_hist.items()])
                        snapshots_reversao.append({
                            'venda_id': venda.id,
                            'ordem_servico': doc_chave or (venda.ordem_servico or ''),
                            'origem': LogImportacaoOSABSnapshotVenda.ORIGEM_PLANILHA,
                            'valores_antes': valores_antes_reversao,
                        })
                        vendas_atualizar.append(venda)
                        historicos_criar.append(HistoricoAlteracaoVenda(venda=venda, usuario=osab_bot, alteracoes=detalhes_hist))
                        eventos_criar.extend(
                            registrar_eventos_venda_esteira(snap_venda_osab, venda, ORIGEM_OSAB, osab_bot)
                        )
                        if msg_whatsapp_desta_venda and flag_enviar_whatsapp:
                            fila_mensagens_whatsapp.append(msg_whatsapp_desta_venda)
                    else:
                        log_item["resultado_crm"] = "SEM_MUDANCA_CRM"
                        report["ja_corretos"] += 1
                    
                    report["logs_detalhados"].append(log_item)

                except Exception as ex:
                    log_item["resultado_osab"] = log_item["resultado_osab"] or "ERRO"
                    log_item["resultado_crm"] = log_item["resultado_crm"] or "ERRO"
                    log_item["detalhe"] = str(ex)
                    report["erros"].append(f"L{index}: {ex}")
                    report["logs_detalhados"].append(log_item)

                # Atualizar progresso periodicamente
                if (index + 1) % progress_step == 0:
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        total_processadas=index + 1,
                        mensagem=f'Processando registros... {index + 1}/{total_registros}'
                    )

            # --- 3. PERSISTÊNCIA ---
            LogImportacaoOSAB.objects.filter(id=log_id).update(
                total_processadas=total_registros,
                mensagem='Salvando resultados no banco...'
            )

            # Salvar em etapas para facilitar debug e evitar travar tudo num único transaction
            try:
                from django.db import connection
                if osab_criar:
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        mensagem=f'Salvando OSAB: {len(osab_criar)} novos registros...'
                    )
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                        self._sincronizar_seq_osab()
                        ImportacaoOsab.objects.bulk_create(osab_criar, batch_size=2000)

                if osab_atualizar:
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        mensagem=f'Atualizando OSAB: {len(osab_atualizar)} registros...'
                    )
                    campos_osab = [f.name for f in ImportacaoOsab._meta.fields if f.name != 'id']
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                        # Cada lote vira um UPDATE com CASE por campo (~63 campos); lotes grandes estouram a memória do Postgres.
                        ImportacaoOsab.objects.bulk_update(osab_atualizar, campos_osab, batch_size=100)

                if vendas_atualizar:
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        mensagem=f'Atualizando vendas CRM: {len(vendas_atualizar)} registros...'
                    )
                    campos_venda = ['status_esteira', 'status_tratamento', 'data_instalacao', 'data_agendamento', 'forma_pagamento', 'motivo_pendencia', 'data_abertura']
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                        Venda.objects.bulk_update(vendas_atualizar, campos_venda, batch_size=500)
                        from crm_app.services.adiantamento_sabado_service import (
                            quitar_adiantamento_sabado_pos_bulk,
                        )
                        quitar_adiantamento_sabado_pos_bulk(vendas_atualizar)

                if historicos_criar:
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        mensagem=f'Salvando histórico: {len(historicos_criar)} registros...'
                    )
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                        self._sincronizar_seq_historico()
                        HistoricoAlteracaoVenda.objects.bulk_create(historicos_criar, batch_size=2000)

                if eventos_criar:
                    from crm_app.models import VendaEsteiraEvento
                    LogImportacaoOSAB.objects.filter(id=log_id).update(
                        mensagem=f'Salvando eventos esteira: {len(eventos_criar)} registros...'
                    )
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL statement_timeout = '120000ms'")
                        VendaEsteiraEvento.objects.bulk_create(eventos_criar, batch_size=2000)

                pedidos_validos = report.get('pedidos_validos_planilha', 0)
                try:
                    snap = self._marcar_vendas_ausentes_na_osab(
                        log_id,
                        total_registros,
                        osab_bot,
                        snapshots_reversao=snapshots_reversao,
                        pedidos_validos_planilha=pedidos_validos,
                        janela_cobertura=janela_cobertura,
                    )
                    report.update(snap)
                    if snap.get('pos_processamento_ausentes_pulado'):
                        print(f"[OSAB] Pós-processamento ausentes pulado: {snap.get('pos_processamento_ausentes_motivo')}")
                except Exception as e_snap:
                    print(f"Aviso: etapa CRM sem OSAB não concluída (importação OSAB segue válida): {e_snap}")

                self._salvar_snapshots_reversao_osab(log_id, snapshots_reversao)

            except Exception as e:
                log.status = 'ERRO'
                log.mensagem_erro = f'Erro ao salvar no banco: {str(e)}'
                log.finalizado_em = timezone.now()
                log.calcular_duracao()
                log.save()
                return

            atual_osab = len(vendas_atualizar)
            extra_nao = report.get('crm_sem_osab_nao_consta', 0)
            extra_outro = report.get('crm_sem_osab_outro_pdv', 0)
            report["atualizados"] = atual_osab + extra_nao + extra_outro
            report["atualizados_planilha_osab"] = atual_osab
            report["criados"] = len(osab_criar)

            # --- 4. ENVIO WHATSAPP ---
            if fila_mensagens_whatsapp and flag_enviar_whatsapp:
                import threading
                t = threading.Thread(target=self._enviar_mensagens_background, args=(fila_mensagens_whatsapp,))
                t.start()
                print(f"Iniciado envio de {len(fila_mensagens_whatsapp)} mensagens em background.")
            
            # Atualizar log com sucesso (usando update para garantir persistência)
            finalizado_agora = timezone.now()
            
            # Calcular duração
            log.refresh_from_db()
            if log.iniciado_em:
                duracao = int((finalizado_agora - log.iniciado_em).total_seconds())
            else:
                duracao = None
            
            pedidos_validos = report.get('pedidos_validos_planilha', 0)
            status_final = 'SUCESSO'
            if report['total_registros'] > 0 and pedidos_validos == 0:
                status_final = 'PARCIAL'

            msg_partes = [
                f"Processados {report['total_registros']} registros "
                f"({pedidos_validos} com PEDIDO válido).",
                f"{report['atualizados']} vendas atualizadas no CRM "
                f"({report.get('atualizados_planilha_osab', report['atualizados'])} pela planilha; "
                f"{report.get('crm_sem_osab_nao_consta', 0)} NÃO CONSTA OSAB; "
                f"{report.get('crm_sem_osab_outro_pdv', 0)} INSTALADA OUTRO PDV; "
                f"{report.get('bloqueados_flag_osab', 0)} bloqueadas pela flag OSAB).",
            ]
            if report.get('pos_processamento_ausentes_pulado'):
                msg_partes.append(report.get('pos_processamento_ausentes_motivo', ''))

            LogImportacaoOSAB.objects.filter(id=log_id).update(
                status=status_final,
                total_registros=report['total_registros'],
                total_processadas=report['total_registros'],  # Total processadas deve ser total_registros
                criados=report['criados'],
                atualizados=report['atualizados'],
                vendas_encontradas=report['vendas_encontradas'],
                ja_corretos=report['ja_corretos'],
                erros_count=len(report['erros']),
                mensagem=' '.join(p for p in msg_partes if p),
                detalhes_json=report,
                finalizado_em=finalizado_agora,
                duracao_segundos=duracao
            )
            
            print(f"✅ OSAB processado com sucesso - {report['atualizados']} vendas atualizadas")

        except Exception as e:
            # Atualizar log com erro
            print(f"❌ Erro no processamento OSAB: {str(e)}")
            import traceback
            traceback.print_exc()
            
            import time
            from django.db import connection as db_connection
            for tentativa in range(6):
                try:
                    db_connection.close()
                    log = LogImportacaoOSAB.objects.get(id=log_id)
                    log.status = 'ERRO'
                    log.mensagem_erro = str(e)
                    log.finalizado_em = timezone.now()
                    log.calcular_duracao()
                    log.save()
                    break
                except Exception:
                    print(f"Erro ao salvar log de erro (tentativa {tentativa + 1}/6)")
                    time.sleep(10)


class ImportacaoOsabDetailView(generics.RetrieveUpdateAPIView):
    queryset = ImportacaoOsab.objects.all()
    serializer_class = ImportacaoOsabSerializer
    permission_classes = [permissions.IsAuthenticated]


def page_validacao_osab(request):
    """View para renderizar a página de validação de importações OSAB"""
    return render(request, 'validacao-osab.html')


class LogsImportacaoOSABView(APIView):
    """Lista logs de importações OSAB"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request):
        from datetime import timedelta
        from .models import LogImportacaoOSAB

        # Thread de importação morre junto com o processo (deploy/restart/queda do banco) sem gravar o fim.
        LogImportacaoOSAB.objects.filter(
            status='PROCESSANDO',
            iniciado_em__lt=timezone.now() - timedelta(hours=2),
        ).update(
            status='ERRO',
            mensagem_erro='Importação interrompida (processo encerrado antes de concluir). Reimporte o arquivo.',
            finalizado_em=timezone.now(),
        )
        
        # Buscar últimos 20 logs (todos os usuários podem ver todos os logs OSAB)
        if is_member(request.user, ['Admin', 'Diretoria', 'BackOffice']):
            logs = LogImportacaoOSAB.objects.all().order_by('-iniciado_em')[:20]
        else:
            logs = LogImportacaoOSAB.objects.filter(usuario=request.user).order_by('-iniciado_em')[:20]
        
        from django.db.models import Count
        from crm_app.models import LogImportacaoOSABSnapshotVenda

        log_ids = [log.id for log in logs]
        counts_snap = {
            row['log_id']: row['c']
            for row in LogImportacaoOSABSnapshotVenda.objects.filter(log_id__in=log_ids)
            .values('log_id')
            .annotate(c=Count('id'))
        }

        logs_data = []
        for log in logs:
            snap_count = counts_snap.get(log.id, 0)
            pode_reverter = (
                log.status in ('SUCESSO', 'PARCIAL')
                and snap_count > 0
            )
            logs_data.append({
                'id': log.id,
                'nome_arquivo': log.nome_arquivo,
                'status': log.status,
                'status_display': log.get_status_display(),
                'iniciado_em': log.iniciado_em.strftime('%d/%m/%Y %H:%M:%S') if log.iniciado_em else None,
                'finalizado_em': log.finalizado_em.strftime('%d/%m/%Y %H:%M:%S') if log.finalizado_em else None,
                'revertido_em': log.revertido_em.strftime('%d/%m/%Y %H:%M:%S') if log.revertido_em else None,
                'duracao_segundos': log.duracao_segundos,
                'total_registros': log.total_registros,
                'total_processadas': log.total_processadas,
                'criados': log.criados,
                'atualizados': log.atualizados,
                'vendas_encontradas': log.vendas_encontradas,
                'ja_corretos': log.ja_corretos,
                'erros_count': log.erros_count,
                'mensagem': log.mensagem,
                'mensagem_erro': log.mensagem_erro,
                'usuario_nome': log.usuario.get_full_name() if log.usuario else 'Sistema',
                'usuario_username': log.usuario.username if log.usuario else '-',
                'enviar_whatsapp': log.enviar_whatsapp,
                'download_url': f"/api/crm/logs-osab/{log.id}/relatorio/",
                'snapshots_count': snap_count,
                'pode_reverter': pode_reverter,
            })
        
        return Response({
            'success': True,
            'logs': logs_data
        })


class DownloadRelatorioOSABView(APIView):
    """Gera relatório Excel da importação OSAB"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, log_id):
        from io import BytesIO
        from django.http import HttpResponse
        from crm_app.models import LogImportacaoOSAB, ImportacaoOsab
        import traceback

        try:
            log = LogImportacaoOSAB.objects.filter(id=log_id).first()
            if not log:
                return Response({'error': 'Log não encontrado.'}, status=404)

            if not is_member(request.user, ['Admin', 'Diretoria', 'BackOffice']) and log.usuario != request.user:
                return Response({'error': 'Sem permissão para acessar este relatório.'}, status=403)

            report = log.detalhes_json or {}
            logs = report.get('logs_detalhados') or []
            if not logs:
                return Response({'error': 'Relatório ainda não disponível. O relatório será gerado após a conclusão da importação.'}, status=404)

            df = pd.DataFrame(logs)
            
            # Criar campo 'resultado' simplificado baseado no resultado_crm (prioritário)
            if 'resultado_crm' in df.columns and 'resultado_osab' in df.columns:
                # Usar resultado_crm como base, se vazio usar resultado_osab
                df['resultado'] = df['resultado_crm'].fillna('')
                mask_vazio = df['resultado'] == ''
                df.loc[mask_vazio, 'resultado'] = df.loc[mask_vazio, 'resultado_osab'].fillna('')
                # Simplificar alguns valores
                df['resultado'] = df['resultado'].replace({
                    'SEM_MUDANCA_CRM': 'SEM_MUDANCA',
                    'ATUALIZADO_CRM': 'ATUALIZADO',
                    'IGNORADO_DT_REF_ANTIGA': 'IGNORADO_DT_REF',
                    'NAO_ENCONTRADO_CRM': 'NAO_ENCONTRADO_CRM',
                })
            elif 'resultado_crm' in df.columns:
                df['resultado'] = df['resultado_crm'].fillna('')
            elif 'resultado_osab' in df.columns:
                df['resultado'] = df['resultado_osab'].fillna('')
            else:
                df['resultado'] = ''
            
            # Colunas simplificadas para o relatório principal
            colunas_principais = [
                'linha', 'pedido', 'status_osab', 'resultado', 'detalhe'
            ]
            
            # Garantir que todas as colunas existam
            for col in colunas_principais:
                if col not in df.columns:
                    df[col] = ''
            
            df_principal = df[colunas_principais].copy()
            
            # Colunas completas para análise (manter para outras abas)
            colunas_completas = [
                'linha', 'pedido', 'status_osab', 'dt_ref_planilha', 'dt_ref_crm',
                'consta_osab', 'consta_crm', 'resultado_osab', 'resultado_crm', 'detalhe'
            ]
            for col in colunas_completas:
                if col not in df.columns:
                    df[col] = ''
            df_completo = df[colunas_completas]

            resumo = [
                {'metrica': 'Total registros planilha', 'valor': report.get('total_registros', len(df))},
                {'metrica': 'Pedidos válidos planilha', 'valor': report.get('pedidos_validos_planilha', 0)},
                {'metrica': 'Vendas encontradas CRM', 'valor': report.get('vendas_encontradas', 0)},
                {'metrica': 'Atualizados CRM', 'valor': report.get('atualizados', 0)},
                {'metrica': 'INSTALADA OUTRO PDV (pós-import.)', 'valor': report.get('crm_sem_osab_outro_pdv', 0)},
                {'metrica': 'NÃO CONSTA OSAB (pós-import.)', 'valor': report.get('crm_sem_osab_nao_consta', 0)},
                {
                    'metrica': 'Período coberto pela planilha (abertura)',
                    'valor': (
                        f"{report.get('cobertura_inicio')} a {report.get('cobertura_fim')}"
                        if report.get('cobertura_inicio') else 'não identificado'
                    ),
                },
                {
                    'metrica': 'Sem OSAB ignoradas (abertas após a cobertura)',
                    'valor': report.get('crm_sem_osab_ignoradas_apos_cobertura', 0)
                    + report.get('crm_sem_osab_ignoradas_mesmo_dia', 0),
                },
                {
                    'metrica': 'Sem OSAB ignoradas (abertas antes da cobertura)',
                    'valor': report.get('crm_sem_osab_ignoradas_antes_cobertura', 0),
                },
                {'metrica': 'Criados OSAB', 'valor': report.get('criados', 0)},
                {'metrica': 'Ignorados DT_REF', 'valor': report.get('ignorados_dt_ref', 0)},
                {'metrica': 'Erros', 'valor': len(report.get('erros', []))},
            ]
            if report.get('pos_processamento_ausentes_pulado'):
                resumo.append({
                    'metrica': 'Pós-processamento ausentes',
                    'valor': report.get('pos_processamento_ausentes_motivo', 'Pulado'),
                })
            df_resumo = pd.DataFrame(resumo)
            
            # Tratar caso de DataFrame vazio
            if len(df_completo) > 0:
                df_contagem_osab = df_completo['resultado_osab'].value_counts().reset_index()
                df_contagem_osab.columns = ['resultado_osab', 'quantidade']
                df_contagem_resultado = df_principal['resultado'].value_counts().reset_index()
                df_contagem_resultado.columns = ['resultado', 'quantidade']
                df_planilha_nao_crm = df_completo[df_completo['resultado_crm'] == 'NAO_ENCONTRADO_CRM'].copy()
            else:
                df_contagem_osab = pd.DataFrame(columns=['resultado_osab', 'quantidade'])
                df_contagem_resultado = pd.DataFrame(columns=['resultado', 'quantidade'])
                df_planilha_nao_crm = pd.DataFrame(columns=colunas_completas)

            pedidos_planilha = set(df_principal['pedido'].dropna().astype(str)) if len(df_principal) > 0 else set()
            qs_crm = ImportacaoOsab.objects.exclude(documento__in=pedidos_planilha).values(
                'documento', 'dt_ref', 'uf', 'localidade', 'produto'
            )
            df_crm_nao_planilha = pd.DataFrame(list(qs_crm))
            if df_crm_nao_planilha.empty:
                df_crm_nao_planilha = pd.DataFrame(columns=['documento', 'dt_ref', 'uf', 'localidade', 'produto'])

            output = BytesIO()
            with pd.ExcelWriter(output, engine='openpyxl') as writer:
                df_resumo.to_excel(writer, sheet_name='Resumo', index=False)
                df_contagem_resultado.to_excel(writer, sheet_name='Resumo_Resultados', index=False)
                df_contagem_osab.to_excel(writer, sheet_name='Resumo_OSAB', index=False)
                df_principal.to_excel(writer, sheet_name='Detalhado', index=False)  # Aba principal simplificada
                df_completo.to_excel(writer, sheet_name='Completo', index=False)  # Aba com todos os campos
                df_planilha_nao_crm.to_excel(writer, sheet_name='Planilha_nao_CRM', index=False)
                df_crm_nao_planilha.to_excel(writer, sheet_name='CRM_nao_Planilha', index=False)

            output.seek(0)
            # Limpar nome do arquivo: remover extensões e caracteres especiais
            nome_limpo = log.nome_arquivo.rsplit('.', 1)[0]  # Remove extensão (.xlsb, .xlsx, etc)
            nome_limpo = nome_limpo.replace(' ', '_').replace('-', '_')
            # Remover underscores repetidos e no final
            import re
            nome_limpo = re.sub(r'_+', '_', nome_limpo)  # Remove underscores repetidos
            nome_limpo = nome_limpo.rstrip('_')  # Remove underscores no final
            filename = f"Relatorio_OSAB_{log.id}_{nome_limpo}.xlsx"
            # Garantir que filename não termina com underscore antes da extensão
            filename = re.sub(r'_+\.xlsx$', '.xlsx', filename)  # Remove underscore(s) antes de .xlsx
            response = HttpResponse(
                output.getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            return response
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Erro ao gerar relatório OSAB (log_id={log_id}): {str(e)}\n{traceback.format_exc()}")
            return Response({'error': f'Erro ao gerar relatório: {str(e)}'}, status=500)


class AnaliseComparacaoOSABView(APIView):
    """Análise comparativa entre planilha OSAB e banco de dados (sem importar)"""
    permission_classes = [CheckAPIPermission]
    resource_name = 'importacaoosab'
    parser_classes = [MultiPartParser, FormParser]

    def _clean_key(self, key):
        import pandas as pd
        if pd.isna(key) or key is None: return None
        return str(key).replace('.0', '').strip()

    def _normalize_dt_ref(self, val):
        import datetime as dt_sys
        if val is None:
            return None
        if isinstance(val, dt_sys.datetime):
            return val.date()
        if isinstance(val, dt_sys.date):
            return val
        return None

    def post(self, request, *args, **kwargs):
        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'error': 'Nenhum arquivo enviado.'}, status=400)

        try:
            from io import BytesIO
            from crm_app.models import ImportacaoOsab
            import pandas as pd
            import numpy as np

            # Ler arquivo
            file_buffer = BytesIO(file_obj.read())
            file_name = file_obj.name
            
            if file_name.endswith('.xlsb'):
                df = pd.read_excel(file_buffer, engine='pyxlsb')
            elif file_name.endswith(('.xlsx', '.xls')):
                df = pd.read_excel(file_buffer)
            else:
                return Response({'error': 'Formato inválido. Use .xlsx, .xls ou .xlsb'}, status=400)

            # Normalizar colunas
            df.columns = [str(col).strip().upper().replace(' ', '_') for col in df.columns]
            
            if 'PEDIDO' not in df.columns:
                return Response({'error': 'Coluna PEDIDO não encontrada na planilha'}, status=400)

            # Limpar pedidos
            lista_pedidos_limpos = []
            for p in df['PEDIDO'].dropna():
                p_limpo = self._clean_key(p)
                if p_limpo:
                    lista_pedidos_limpos.append(p_limpo)

            if not lista_pedidos_limpos:
                return Response({'error': 'Nenhum pedido válido encontrado na planilha'}, status=400)

            # Buscar registros no banco
            osab_existentes = {
                obj.documento: obj for obj in ImportacaoOsab.objects.filter(documento__in=lista_pedidos_limpos)
            }

            # Análise
            total_planilha = len(df)
            total_banco = len(osab_existentes)
            
            analise_detalhada = []
            stats = {
                'existe_banco': 0,
                'nao_existe_banco': 0,
                'dt_ref_planilha_none': 0,
                'dt_ref_banco_none': 0,
                'seria_ignorado': 0,
                'seria_processado': 0,
                'dt_ref_planilha_maior': 0,
                'dt_ref_planilha_igual': 0,
                'dt_ref_planilha_menor': 0,
            }

            # Processar parser de data (mesma lógica da importação)
            def smart_date_parser(val):
                import datetime as dt_sys
                import pandas as pd
                if val is None or pd.isna(val) or val == '':
                    return None
                if isinstance(val, (dt_sys.datetime, dt_sys.date, pd.Timestamp)):
                    return val.date() if hasattr(val, 'date') else val
                if isinstance(val, (float, int)):
                    try:
                        return (dt_sys.datetime(1899, 12, 30) + dt_sys.timedelta(days=float(val))).date()
                    except:
                        return None
                s_val = str(val).strip()
                import re
                match_br = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', s_val)
                if match_br:
                    d, m, y = match_br.groups()
                    try:
                        return dt_sys.date(int(y), int(m), int(d))
                    except ValueError:
                        pass
                match_iso = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})', s_val)
                if match_iso:
                    y, m, d = match_iso.groups()
                    try:
                        return dt_sys.date(int(y), int(m), int(d))
                    except ValueError:
                        pass
                return None

            # Processar DT_REF da planilha
            if 'DT_REF' in df.columns:
                df['DT_REF_PARSED'] = df['DT_REF'].apply(smart_date_parser)
            else:
                df['DT_REF_PARSED'] = None

            # Analisar cada linha
            for index, row in df.iterrows():
                pedido = self._clean_key(row.get('PEDIDO'))
                if not pedido:
                    continue

                dt_ref_planilha = row.get('DT_REF_PARSED')
                obj_banco = osab_existentes.get(pedido)
                
                item_analise = {
                    'linha': index + 2,
                    'pedido': pedido,
                    'dt_ref_planilha': str(dt_ref_planilha) if dt_ref_planilha else None,
                    'existe_banco': obj_banco is not None,
                    'dt_ref_banco': str(obj_banco.dt_ref) if obj_banco and obj_banco.dt_ref else None,
                    'seria_ignorado': False,
                    'motivo': ''
                }

                if obj_banco:
                    stats['existe_banco'] += 1
                    dt_ref_banco = self._normalize_dt_ref(obj_banco.dt_ref)
                    
                    if dt_ref_banco is None:
                        stats['dt_ref_banco_none'] += 1
                    if dt_ref_planilha is None:
                        stats['dt_ref_planilha_none'] += 1
                    
                    # Aplicar mesma lógica da importação
                    if dt_ref_banco and (dt_ref_planilha is None or dt_ref_planilha <= dt_ref_banco):
                        stats['seria_ignorado'] += 1
                        item_analise['seria_ignorado'] = True
                        if dt_ref_planilha is None:
                            item_analise['motivo'] = 'DT_REF planilha é None'
                        elif dt_ref_planilha <= dt_ref_banco:
                            if dt_ref_planilha == dt_ref_banco:
                                stats['dt_ref_planilha_igual'] += 1
                                item_analise['motivo'] = f'DT_REF planilha ({dt_ref_planilha}) == DT_REF banco ({dt_ref_banco})'
                            else:
                                stats['dt_ref_planilha_menor'] += 1
                                item_analise['motivo'] = f'DT_REF planilha ({dt_ref_planilha}) < DT_REF banco ({dt_ref_banco})'
                    else:
                        stats['seria_processado'] += 1
                        if dt_ref_planilha and dt_ref_banco and dt_ref_planilha > dt_ref_banco:
                            stats['dt_ref_planilha_maior'] += 1
                            item_analise['motivo'] = f'DT_REF planilha ({dt_ref_planilha}) > DT_REF banco ({dt_ref_banco}) - SERIA PROCESSADO'
                else:
                    stats['nao_existe_banco'] += 1
                    stats['seria_processado'] += 1
                    item_analise['motivo'] = 'Não existe no banco - seria criado'

                analise_detalhada.append(item_analise)

            return Response({
                'resumo': {
                    'total_planilha': total_planilha,
                    'total_banco': total_banco,
                    'existe_banco': stats['existe_banco'],
                    'nao_existe_banco': stats['nao_existe_banco'],
                    'seria_ignorado': stats['seria_ignorado'],
                    'seria_processado': stats['seria_processado'],
                    'dt_ref_planilha_none': stats['dt_ref_planilha_none'],
                    'dt_ref_banco_none': stats['dt_ref_banco_none'],
                    'dt_ref_planilha_maior': stats['dt_ref_planilha_maior'],
                    'dt_ref_planilha_igual': stats['dt_ref_planilha_igual'],
                    'dt_ref_planilha_menor': stats['dt_ref_planilha_menor'],
                },
                'detalhes': analise_detalhada[:100],  # Limitar a 100 primeiros para não sobrecarregar
                'total_detalhes': len(analise_detalhada)
            })

        except Exception as e:
            import traceback
            return Response({'error': f'Erro na análise: {str(e)}\n{traceback.format_exc()}'}, status=500)


class LimparImportacaoOSABView(APIView):
    """Limpa todos os registros da tabela ImportacaoOsab"""
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        from crm_app.models import ImportacaoOsab
        from rest_framework.permissions import IsAdminUser
        
        # Apenas admin pode limpar
        if not request.user.is_staff:
            return Response({'error': 'Apenas administradores podem limpar a tabela OSAB.'}, status=403)
        
        try:
            count = ImportacaoOsab.objects.count()
            ImportacaoOsab.objects.all().delete()
            return Response({
                'mensagem': f'Tabela ImportacaoOsab limpa com sucesso.',
                'registros_removidos': count
            })
        except Exception as e:
            return Response({'error': f'Erro ao limpar tabela: {str(e)}'}, status=500)


class CancelarImportacaoOSABView(APIView):
    """Cancela uma importação OSAB em processamento."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, log_id):
        from django.utils import timezone
        from crm_app.models import LogImportacaoOSAB

        log = LogImportacaoOSAB.objects.filter(id=log_id).first()
        if not log:
            return Response({'error': 'Log não encontrado.'}, status=404)

        if not is_member(request.user, ['Admin', 'Diretoria', 'BackOffice']) and log.usuario != request.user:
            return Response({'error': 'Sem permissão para cancelar este log.'}, status=403)

        if log.status != 'PROCESSANDO':
            return Response({'error': 'A importação já foi finalizada.'}, status=400)

        LogImportacaoOSAB.objects.filter(id=log_id).update(
            status='ERRO',
            mensagem_erro='Cancelado manualmente pelo usuário.',
            finalizado_em=timezone.now()
        )
        log.calcular_duracao()

        return Response({'success': True, 'message': 'Importação cancelada.'})


class ReverterImportacaoOSABView(APIView):
    """Reverte alterações de vendas CRM feitas por uma importação OSAB concluída."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, log_id):
        from django.db import connection, transaction
        from crm_app.models import (
            LogImportacaoOSAB,
            LogImportacaoOSABSnapshotVenda,
            Venda,
            HistoricoAlteracaoVenda,
        )
        from crm_app.osab_revert_utils import aplicar_snapshot_venda_osab

        log = LogImportacaoOSAB.objects.filter(id=log_id).first()
        if not log:
            return Response({'error': 'Log não encontrado.'}, status=404)

        if not is_member(request.user, ['Admin', 'Diretoria', 'BackOffice']) and log.usuario != request.user:
            return Response({'error': 'Sem permissão para reverter esta importação.'}, status=403)

        if log.status == 'REVERTIDO':
            return Response({'error': 'Esta importação já foi revertida.'}, status=400)

        if log.status not in ('SUCESSO', 'PARCIAL'):
            return Response(
                {'error': 'Só é possível reverter importações concluídas com sucesso ou parcial.'},
                status=400,
            )

        snapshots = list(
            LogImportacaoOSABSnapshotVenda.objects.filter(log_id=log_id).select_related('venda')
        )
        if not snapshots:
            return Response(
                {
                    'error': (
                        'Não há snapshot de reversão para esta importação '
                        '(importações anteriores ao recurso de reversão não podem ser desfeitas automaticamente).'
                    ),
                },
                status=400,
            )

        vendas_por_id = {
            v.id: v
            for v in Venda.objects.filter(
                id__in=[s.venda_id for s in snapshots],
                ativo=True,
            )
        }

        vendas_restaurar = []
        historicos = []
        nao_encontradas = 0
        sem_mudanca = 0

        for snap in snapshots:
            venda = vendas_por_id.get(snap.venda_id)
            if not venda:
                nao_encontradas += 1
                continue
            campos = aplicar_snapshot_venda_osab(venda, snap.valores_antes or {})
            if campos:
                vendas_restaurar.append(venda)
                historicos.append(
                    HistoricoAlteracaoVenda(
                        venda=venda,
                        usuario=request.user,
                        alteracoes={
                            'reversao_importacao_osab': (
                                f"Revertido log OSAB #{log_id} ({log.nome_arquivo}): "
                                f"{', '.join(campos)}"
                            ),
                        },
                    )
                )
            else:
                sem_mudanca += 1

        if not vendas_restaurar:
            return Response(
                {
                    'error': 'Nenhuma venda precisava ser restaurada (dados já estão como antes da importação).',
                    'nao_encontradas': nao_encontradas,
                    'sem_mudanca': sem_mudanca,
                },
                status=400,
            )

        campos_venda = [
            'status_esteira', 'status_tratamento', 'data_instalacao',
            'data_agendamento', 'forma_pagamento', 'motivo_pendencia', 'data_abertura',
        ]
        agora = timezone.now()

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = '300000ms'")
                Venda.objects.bulk_update(vendas_restaurar, campos_venda, batch_size=500)
                if historicos:
                    HistoricoAlteracaoVenda.objects.bulk_create(historicos, batch_size=500)
                log.status = 'REVERTIDO'
                log.revertido_em = agora
                log.revertido_por = request.user
                log.mensagem = (
                    f"{log.mensagem or ''}\n"
                    f"[REVERTIDO em {agora.strftime('%d/%m/%Y %H:%M')} por {request.user.username}] "
                    f"{len(vendas_restaurar)} venda(s) restaurada(s)."
                ).strip()
                log.save(update_fields=['status', 'revertido_em', 'revertido_por', 'mensagem'])
        except Exception as e:
            return Response({'error': f'Erro ao reverter importação: {e}'}, status=500)

        return Response({
            'success': True,
            'message': f'Importação revertida: {len(vendas_restaurar)} venda(s) restaurada(s).',
            'vendas_restauradas': len(vendas_restaurar),
            'nao_encontradas': nao_encontradas,
            'sem_mudanca': sem_mudanca,
            'total_snapshots': len(snapshots),
        })


