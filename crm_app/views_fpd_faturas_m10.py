"""Views e helpers do dominio FPD / Faturas / Bonus M-10 / Churn / DFV.

Modulo extraido mecanicamente de `crm_app/views.py` na Onda 3D.3.
Todos os simbolos publicos e helpers internos continuam re-exportados em
`crm_app.views` (fachada) para preservar `urls.py` e imports externos intactos.
"""
from datetime import date, datetime, timedelta
from io import BytesIO
import logging
from operator import itemgetter
import re
import threading

from dateutil.relativedelta import relativedelta
import numpy as np
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import pandas as pd
from xhtml2pdf import pisa

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from rest_framework import generics, permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from crm_app.utils import is_member
from usuarios.permissions import CheckAPIPermission

from .fpd_status_mapping import (
    INDICADOR_PARA_NUMERO_FATURA,
    resolver_status_fatura_fpd,
)
from .models import (
    ContratoM10,
    FaturaM10,
    ImportacaoChurn,
    Operadora,
    SafraM10,
    Venda,
)
from .serializers import (
    FaturaM10Serializer,
    ImportacaoChurnSerializer,
)

logger = logging.getLogger(__name__)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def buscar_fatura_nio_bonus_m10(request):
    import logging
    import re
    import requests
    from datetime import datetime

    logger = logging.getLogger(__name__)
    cpf = request.data.get("cpf")

    if not cpf:
        return Response({"error": "CPF não informado."}, status=400)

    cpf_limpo = re.sub(r"\D", "", str(cpf))
    if not cpf_limpo or len(cpf_limpo) < 11:
        return Response({"error": "CPF inválido."}, status=400)

    def _fmt_date(val):
        if val is None:
            return None
        if hasattr(val, "strftime"):
            return val.strftime("%Y-%m-%d")
        s = str(val).strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
            except Exception:
                continue
        return None

    try:
        from crm_app.nio_api import consultar_dividas_nio, get_invoice_pdf_url

        api_result = consultar_dividas_nio(cpf_limpo, offset=0, limit=50, headless=True)
        invoices = api_result.get("invoices") or []

        if not invoices:
            return Response({
                "success": False,
                "message": "Nenhuma fatura encontrada para este CPF.",
            }, status=404)

        inv = invoices[0]
        valor = inv.get("amount")
        codigo_pix = inv.get("pix") or inv.get("codigo_pix")
        codigo_barras = inv.get("barcode") or inv.get("codigo_barras")
        due = inv.get("due_date_raw") or inv.get("data_vencimento")
        data_vencimento = None
        if due:
            if hasattr(due, "strftime"):
                data_vencimento = due
            elif isinstance(due, str) and len(due) >= 8:
                try:
                    s = due[:10].replace("/", "-")
                    if "-" in s:
                        data_vencimento = datetime.strptime(s, "%Y-%m-%d").date()
                    elif due[:8].isdigit():
                        data_vencimento = datetime.strptime(due[:8], "%Y%m%d").date()
                except Exception:
                    pass

        pdf_url = None
        if api_result.get("token") and api_result.get("api_base") and api_result.get("session_id"):
            sess = requests.Session()
            pdf_url = get_invoice_pdf_url(
                api_result["api_base"],
                api_result["token"],
                api_result["session_id"],
                inv.get("debt_id", ""),
                str(inv.get("invoice_id", "")),
                cpf_limpo,
                inv.get("reference_month", "") or "",
                sess,
            )

        dv = data_vencimento
        return Response({
            "success": True,
            "valor": valor,
            "codigo_pix": codigo_pix,
            "codigo_barras": codigo_barras,
            "data_vencimento": dv.strftime("%Y-%m-%d") if hasattr(dv, "strftime") else _fmt_date(dv),
            "pdf_url": pdf_url,
            "metodo_usado": "api_nio",
        })
    except Exception as e:
        logger.exception(f"[Bonus M-10] Erro ao buscar fatura (Plano A / API Nio): {e}")
        return Response({
            "success": False,
            "message": "Não foi possível buscar a fatura. Verifique o CPF ou tente novamente.",
        }, status=500)

class GerarRelatorioPDFView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        ano = int(request.data.get('ano'))
        mes = int(request.data.get('mes'))
        consultores_ids = request.data.get('consultores', [])

        data_inicio = datetime(ano, mes, 1)
        if mes == 12: data_fim = datetime(ano + 1, 1, 1)
        else: data_fim = datetime(ano, mes + 1, 1)

        vendas = Venda.objects.filter(
            ativo=True,
            status_esteira__nome__iexact='INSTALADA',
            data_instalacao__gte=data_inicio,
            data_instalacao__lt=data_fim
        ).select_related('vendedor', 'cliente', 'plano', 'forma_pagamento', 'status_esteira')
        vendas = filtrar_vendas_por_operadora(vendas, request.user)

        if consultores_ids:
            vendas = vendas.filter(vendedor_id__in=consultores_ids)

        anomes_str = f"{ano}{mes:02d}"
        churns = ImportacaoChurn.objects.filter(anomes_retirada=anomes_str)
        churn_map = {c.numero_pedido: c for c in churns}

        lista_final = []
        for v in vendas:
            eh_dacc = "SIM" if v.forma_pagamento and "DÉBITO" in v.forma_pagamento.nome.upper() else "NÃO"
            
            chave_busca = v.ordem_servico or "SEM_OS"
            dados_churn = churn_map.get(chave_busca)
            
            status_final = "ATIVO"
            dt_churn = "-"
            motivo_churn = "-"
            
            if dados_churn:
                status_final = "CHURN"
                dt_churn = dados_churn.dt_retirada.strftime('%d/%m/%Y') if dados_churn.dt_retirada else "S/D"
                motivo_churn = dados_churn.motivo_retirada or "Não informado"

            lista_final.append({
                'vendedor': v.vendedor.username.upper() if v.vendedor else 'SEM VENDEDOR',
                'cpf_cnpj': v.cliente.cpf_cnpj,
                'dacc': eh_dacc,
                'cliente': v.cliente.nome_razao_social.upper(),
                'plano': v.plano.nome.upper(),
                'dt_criacao': v.data_criacao.strftime('%d/%m/%Y'),
                'dt_instalacao': v.data_instalacao.strftime('%d/%m/%Y') if v.data_instalacao else "-",
                'os': v.ordem_servico or "-",
                'status_esteira': v.status_esteira.nome.upper() if v.status_esteira else "-",
                'dt_churn': dt_churn,
                'motivo_churn': motivo_churn,
                'situacao': status_final,
                'style_class': 'color: red; font-weight: bold;' if status_final == 'CHURN' else ''
            })

        lista_final.sort(key=itemgetter('vendedor', 'cliente'))

        html_string = f"""
        <html>
        <head>
            <meta http-equiv="Content-Type" content="text/html; charset=utf-8">
            <style>
                @page {{ size: A4 landscape; margin: 1cm; }}
                body {{ font-family: Helvetica, sans-serif; font-size: 9px; }}
                table {{ width: 100%; border-collapse: collapse; }}
                th {{ background-color: #f2f2f2; border: 1px solid #ccc; padding: 4px; text-align: left; font-weight: bold; }}
                td {{ border: 1px solid #ccc; padding: 3px; }}
                h2 {{ text-align: center; color: #333; margin-bottom: 5px; }}
                .meta {{ text-align: center; font-size: 10px; margin-bottom: 15px; color: #666; }}
            </style>
        </head>
        <body>
            <h2>Extrato de Comissionamento - {mes}/{ano}</h2>
            <div class="meta">Gerado em: {timezone.now().strftime('%d/%m/%Y %H:%M')} | Total Vendas: {len(lista_final)}</div>
            <table>
                <thead>
                    <tr>
                        <th>VENDEDOR</th>
                        <th>CPF/CNPJ</th>
                        <th>DACC</th>
                        <th>CLIENTE</th>
                        <th>PLANO</th>
                        <th>DT VENDA</th>
                        <th>DT INST</th>
                        <th>O.S.</th>
                        <th>STATUS</th>
                        <th>DT CHURN</th>
                        <th>MOTIVO</th>
                        <th>SITUAÇÃO</th>
                    </tr>
                </thead>
                <tbody>
        """
        
        for item in lista_final:
            html_string += f"""
            <tr style="{item['style_class']}">
                <td>{item['vendedor']}</td>
                <td>{item['cpf_cnpj']}</td>
                <td>{item['dacc']}</td>
                <td>{item['cliente'][:25]}</td>
                <td>{item['plano']}</td>
                <td>{item['dt_criacao']}</td>
                <td>{item['dt_instalacao']}</td>
                <td>{item['os']}</td>
                <td>{item['status_esteira']}</td>
                <td>{item['dt_churn']}</td>
                <td>{item['motivo_churn'][:15]}</td>
                <td>{item['situacao']}</td>
            </tr>
            """
        
        html_string += """
                </tbody>
            </table>
        </body>
        </html>
        """

        result = BytesIO()
        pdf = pisa.pisaDocument(BytesIO(html_string.encode("UTF-8")), result, encoding='utf-8')
        
        if not pdf.err:
            response = HttpResponse(result.getvalue(), content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="extrato_comissao_{mes}_{ano}.pdf"'
            return response
        return Response({"error": "Erro ao gerar PDF"}, status=500)

def _normalizar_anomes_gross(val):
    """Normaliza ANOMES_GROSS para formato AAAAMM (ex.: '2025-07' -> '202507'). Aceita também número serial do Excel."""
    if val is None or pd.isna(val):
        return None
    # Número serial do Excel (ex.: 45658 = 1/12/2025)
    try:
        if isinstance(val, (int, float)) and 30000 <= float(val) <= 60000:
            from datetime import datetime, timedelta
            d = datetime(1899, 12, 30) + timedelta(days=int(float(val)))
            return d.strftime('%Y%m')
    except (ValueError, OSError):
        pass
    s = str(val).strip()
    if not s or s.lower() in ('nan', 'none', ''):
        return None
    # Remover separadores comuns
    s = s.replace('-', '').replace('/', '').replace(' ', '')
    # Se tem formato de data completa (YYYY-MM-DD), pegar só YYYYMM
    if len(s) >= 6 and s[:4].isdigit():
        if len(s) >= 8:  # YYYYMMDD ou YYYYMMDDHH...
            return s[:6]  # Pega YYYYMM
        elif len(s) == 6 and s.isdigit():
            return s  # Já está no formato AAAAMM
        elif len(s) == 7 and s[4] in ('-', '/'):  # YYYY-MM ou YYYY/MM
            return s[:4] + s[5:7]
    return s[:6] if len(s) >= 6 else None

_CHURN_COLUNAS_CHAVE = {'PEDIDO', 'NUMERO_PEDIDO', 'DT_RETIRADA', 'NR_ORDEM'}
_CHURN_ALIASES = {
    'PEDIDO': 'NUMERO_PEDIDO',
    'NR_PEDIDO': 'NUMERO_PEDIDO',
    'TP_RETIRADA': 'TIPO_RETIRADA',
    'DS_MOTIVO_RETIRADA': 'MOTIVO_RETIRADA',
    'ANOMES_RET': 'ANOMES_RETIRADA',
    'DT_INSTALACAO': 'DT_GROSS',
    'NM_MUNICIPIO': 'MUNICIPIO',
    'SG_UF': 'UF',
}
_CHURN_COLUNA_MAP = {
    'UF': 'uf', 'PRODUTO': 'produto', 'MATRICULA_VENDEDOR': 'matricula_vendedor',
    'CD_TR_VDD_ORIGINAL': 'cd_tr_vdd_original', 'GV': 'gv',
    'SAP_PRINCIPAL_FIM': 'sap_principal_fim', 'GESTAO': 'gestao', 'ST_REGIONAL': 'st_regional',
    'GC': 'gc', 'NUMERO_PEDIDO': 'numero_pedido', 'NR_ORDEM': 'nr_ordem', 'DT_GROSS': 'dt_gross',
    'ANOMES_GROSS': 'anomes_gross', 'DT_RETIRADA': 'dt_retirada', 'ANOMES_RETIRADA': 'anomes_retirada',
    'GRUPO_UNIDADE': 'grupo_unidade', 'CODIGO_SAP': 'codigo_sap', 'MUNICIPIO': 'municipio',
    'TIPO_RETIRADA': 'tipo_retirada', 'MOTIVO_RETIRADA': 'motivo_retirada',
    'SUBMOTIVO_RETIRADA': 'submotivo_retirada', 'CLASSIFICACAO': 'classificacao',
    'DESC_APELIDO': 'desc_apelido', 'NR_VELOCIDADE': 'nr_velocidade', 'VELOCIDADE': 'nr_velocidade',
}

def _normalizar_nome_coluna_churn(col):
    return str(col).strip().upper().replace(' ', '_')

def _aba_planilha_churn(excel):
    """Prefere a aba que tem PEDIDO / DT_RETIRADA. A primeira aba do 1068561 é BASE_CLICK."""
    for nome in excel.sheet_names:
        cols = pd.read_excel(excel, sheet_name=nome, nrows=0).columns
        normalizados = {_normalizar_nome_coluna_churn(c) for c in cols}
        if normalizados & _CHURN_COLUNAS_CHAVE:
            return nome
    return excel.sheet_names[0]

def _ler_dataframe_churn(file_obj):
    nome = (getattr(file_obj, 'name', '') or '').lower()
    if nome.endswith('.csv'):
        return pd.read_csv(file_obj)
    if nome.endswith('.xlsb'):
        excel = pd.ExcelFile(file_obj, engine='pyxlsb')
    elif nome.endswith(('.xlsx', '.xls')):
        excel = pd.ExcelFile(file_obj)
    else:
        raise ValueError('Formato inválido. Use .xlsx, .xls, .xlsb ou .csv')
    return pd.read_excel(excel, sheet_name=_aba_planilha_churn(excel))

def _texto_planilha_churn(val, max_len=None):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(val, float) and val.is_integer():
        texto = str(int(val))
    elif isinstance(val, (int, np.integer)):
        texto = str(int(val))
    else:
        texto = str(val).strip()
    if texto.endswith('.0') and texto[:-2].replace('-', '').isdigit():
        texto = texto[:-2]
    if not texto or texto.lower() in ('nan', 'none', 'nat'):
        return None
    if max_len:
        texto = texto[:max_len]
    return texto

def _data_planilha_churn(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    # .xlsb (pyxlsb) entrega datas como número serial do Excel; pd.to_datetime leria como nanossegundos (1970).
    if isinstance(val, (int, float, np.integer, np.floating)) and not isinstance(val, bool):
        if 1 <= float(val) <= 2958465:
            return (datetime(1899, 12, 30) + timedelta(days=int(float(val)))).date()
        return None
    convertido = pd.to_datetime(val, errors='coerce', dayfirst=True)
    if pd.isna(convertido):
        return None
    return convertido.date()

def _sanitizar_linha_churn(data):
    concretos = {
        f.name: f
        for f in ImportacaoChurn._meta.concrete_fields
        if not getattr(f, 'primary_key', False)
    }
    limpo = {}
    for nome, field in concretos.items():
        if nome not in data:
            continue
        valor = data.get(nome)
        tipo = field.get_internal_type()
        if tipo == 'DateField':
            limpo[nome] = _data_planilha_churn(valor)
        elif nome in ('anomes_gross', 'anomes_retirada'):
            limpo[nome] = _normalizar_anomes_gross(valor)
        elif tipo in ('CharField', 'TextField'):
            limpo[nome] = _texto_planilha_churn(valor, getattr(field, 'max_length', None))
        else:
            try:
                if valor is not None and pd.isna(valor):
                    valor = None
            except (TypeError, ValueError):
                pass
            limpo[nome] = valor
    return limpo

class ImportacaoChurnView(APIView):
    permission_classes = [CheckAPIPermission]
    resource_name = 'importacao_churn'
    parser_classes = [MultiPartParser, FormParser]

    def get_permissions(self):
        # O POST da tela interna precisa devolver {"error": ...}. O CheckAPIPermission
        # responde 403 com {"detail": ...}, e a tela mostra isso como "Erro desconhecido".
        # Nenhum grupo tem add_importacao_churn; só superusuário passava.
        if self.request.method == 'POST':
            return [permissions.IsAuthenticated()]
        return super().get_permissions()

    def get(self, request):
        queryset = ImportacaoChurn.objects.all().order_by('-id')
        serializer = ImportacaoChurnSerializer(queryset, many=True)
        return Response(serializer.data)

    def post(self, request, *args, **kwargs):
        if not (
            request.user.is_superuser
            or request.user.has_perm('crm_app.add_importacao_churn')
            or is_member(request.user, ['Admin', 'Administrador', 'BackOffice', 'Diretoria'])
        ):
            return Response({'error': 'Sem permissão para importar cancelamentos.'}, status=403)

        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({'error': 'Nenhum arquivo.'}, status=400)
        log = logging.getLogger(__name__)
        log.info(
            'ImportacaoChurn inicio arquivo=%s tamanho=%s usuario=%s',
            getattr(file_obj, 'name', ''),
            getattr(file_obj, 'size', None),
            getattr(request.user, 'username', ''),
        )
        try:
            df = _ler_dataframe_churn(file_obj)
        except Exception as e:
            log.exception('ImportacaoChurn falha ao ler arquivo')
            return Response({'error': str(e)}, status=400)

        try:
            df.columns = [_normalizar_nome_coluna_churn(col) for col in df.columns]
            for origem, destino in _CHURN_ALIASES.items():
                if origem in df.columns and destino not in df.columns:
                    df.rename(columns={origem: destino}, inplace=True)
            df = df.replace({np.nan: None, pd.NaT: None})
            df.rename(columns=_CHURN_COLUNA_MAP, inplace=True)

            campos_concretos = [
                f.name for f in ImportacaoChurn._meta.concrete_fields if not f.primary_key
            ]
            linhas = []
            linhas_ignoradas = 0
            motivo_ignoradas = []
            erros = []
            for idx, row in df.iterrows():
                try:
                    data = _sanitizar_linha_churn(row.to_dict())
                    pedido = data.get('numero_pedido')
                    nr_ordem_val = data.get('nr_ordem')
                    if not pedido and not nr_ordem_val:
                        linhas_ignoradas += 1
                        if len(motivo_ignoradas) < 10:
                            motivo_ignoradas.append(f"Linha {idx + 2}: sem PEDIDO e sem NR_ORDEM")
                        continue
                    linhas.append(data)
                except Exception as e:
                    erros.append(f"Linha {idx + 2}: {e}")

            pedidos = [item['numero_pedido'] for item in linhas if item.get('numero_pedido')]
            ordens = [item['nr_ordem'] for item in linhas if item.get('nr_ordem')]
            existentes_pedido = {
                obj.numero_pedido: obj
                for obj in ImportacaoChurn.objects.filter(numero_pedido__in=pedidos)
                if obj.numero_pedido
            }
            existentes_nr_ordem = {
                obj.nr_ordem: obj
                for obj in ImportacaoChurn.objects.filter(nr_ordem__in=ordens)
                if obj.nr_ordem
            }

            criar_por_pedido = {}
            criar_sem_pedido = []
            atualizar = {}
            agora_carga = timezone.now()
            for data in linhas:
                pedido = data.get('numero_pedido')
                nr_ordem_val = data.get('nr_ordem')
                obj_existente = None
                if pedido and pedido in existentes_pedido:
                    obj_existente = existentes_pedido[pedido]
                elif nr_ordem_val and nr_ordem_val in existentes_nr_ordem:
                    obj_existente = existentes_nr_ordem[nr_ordem_val]
                if obj_existente:
                    for chave, valor in data.items():
                        setattr(obj_existente, chave, valor)
                    atualizar[obj_existente.pk] = obj_existente
                elif pedido:
                    criar_por_pedido[pedido] = ImportacaoChurn(**{**data, 'data_importacao': agora_carga})
                else:
                    criar_sem_pedido.append(ImportacaoChurn(**{**data, 'data_importacao': agora_carga}))

            to_create = list(criar_por_pedido.values()) + criar_sem_pedido
            to_update = list(atualizar.values())
            with transaction.atomic():
                if to_create:
                    ImportacaoChurn.objects.bulk_create(to_create, batch_size=1000)
                if to_update:
                    ImportacaoChurn.objects.bulk_update(to_update, campos_concretos, batch_size=1000)
        except Exception as e:
            log.exception('ImportacaoChurn falha ao gravar')
            return Response({'error': f'Erro ao processar arquivo: {e}'}, status=500)

        if not to_create and not to_update:
            colunas = ', '.join(str(c) for c in list(df.columns)[:12])
            return Response({
                'error': (
                    'Nenhuma linha foi importada. A planilha precisa das colunas PEDIDO ou NR_ORDEM. '
                    f'Colunas lidas: {colunas}'
                ),
                'linhas_ignoradas': linhas_ignoradas,
                'motivo_ignoradas': motivo_ignoradas,
            }, status=400)

        return Response({
            'status': 'sucesso',
            'total_registros': len(df),
            'criados': len(to_create),
            'atualizados': len(to_update),
            'linhas_ignoradas': linhas_ignoradas,
            'motivo_ignoradas': motivo_ignoradas,
            'erros': erros,
        }, status=200)

class ImportacaoChurnDetailView(generics.RetrieveUpdateAPIView):
    queryset = ImportacaoChurn.objects.all()
    serializer_class = ImportacaoChurnSerializer
    permission_classes = [permissions.IsAuthenticated]

class ImportarDFVView(APIView):
    """
    View para importação de arquivos DFV (Dados do Faturamento de Vendas).
    
    Esta view segue as melhores práticas:
    - Separação de responsabilidades (usa Service Layer)
    - Processamento assíncrono em background
    - Resposta imediata ao cliente
    - Tratamento robusto de erros
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, *args, **kwargs):
        """
        Endpoint para upload e processamento de arquivo DFV.
        
        Returns:
            Response com log_id e status da importação iniciada
        """
        import logging
        import threading
        import tempfile
        import os
        
        logger = logging.getLogger(__name__)
        
        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response(
                {'error': 'Arquivo CSV não enviado.'}, 
                status=400
            )
        
        try:
            from .models import LogImportacaoDFV
            from django.utils import timezone
            
            # Evitar múltiplas importações simultâneas (reduz lock e travamentos)
            log_em_andamento = LogImportacaoDFV.objects.filter(status='PROCESSANDO').order_by('-iniciado_em').first()
            if log_em_andamento:
                return Response(
                    {
                        'error': 'Já existe uma importação DFV em andamento. Aguarde finalizar para enviar outro arquivo.',
                        'log_id': log_em_andamento.id,
                        'status': 'PROCESSANDO'
                    },
                    status=409
                )
            
            # Criar log de importação ANTES de ler o arquivo
            log = LogImportacaoDFV.objects.create(
                nome_arquivo=file_obj.name,
                usuario=request.user,
                status='PROCESSANDO',
                tamanho_arquivo=0  # Será atualizado durante o processamento
            )
            
            logger.info(
                f"[DFV] Nova importação iniciada - Log ID: {log.id}, "
                f"Arquivo: {file_obj.name}, Usuário: {request.user.username}"
            )
            
            # Salvar arquivo em disco temporário para evitar uso excessivo de memória
            chunk_size = 1024 * 1024  # 1MB por chunk
            temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.csv')
            temp_path = temp_file.name
            total_bytes = 0

            logger.debug(f"[DFV] Salvando arquivo {file_obj.name} em disco temporário...")
            for chunk in file_obj.chunks(chunk_size):
                temp_file.write(chunk)
                total_bytes += len(chunk)
            temp_file.close()

            logger.info(
                f"[DFV] Arquivo salvo em disco: {file_obj.name} "
                f"({total_bytes / (1024*1024):.2f} MB)"
            )

            # Atualizar tamanho do arquivo no log
            LogImportacaoDFV.objects.filter(id=log.id).update(tamanho_arquivo=total_bytes)
            
            # Iniciar processamento em thread background
            def processar_dfv_async():
                """Wrapper para processamento assíncrono"""
                try:
                    from .services.dfv_import_service import DFVImportService
                    
                    service = DFVImportService(log_id=log.id)
                    service.process(None, file_obj.name, arquivo_path=temp_path)
                except Exception as e:
                    logger.error(
                        f"[DFV] Erro crítico no processamento assíncrono: {e}",
                        exc_info=True
                    )
                    # O serviço já atualiza o log em caso de erro
                finally:
                    try:
                        if os.path.exists(temp_path):
                            os.remove(temp_path)
                    except Exception as e:
                        logger.warning(f"[DFV] Não foi possível remover arquivo temporário: {e}")
            
            thread = threading.Thread(target=processar_dfv_async, daemon=True)
            thread.start()
            
            # Retornar imediatamente ao cliente
            return Response({
                'success': True,
                'log_id': log.id,
                'message': 'Importação DFV iniciada! O processamento continuará em segundo plano.',
                'status': 'PROCESSANDO',
                'background': True
            })
            
        except Exception as e:
            logger.error(
                f"[DFV] Erro ao iniciar importação: {e}",
                exc_info=True
            )
            return Response(
                {'error': f'Erro ao iniciar importação: {str(e)}'}, 
                status=500
            )

def page_bonus_m10(request):
    """Legado: redireciona para o módulo Qualidade."""
    from django.shortcuts import redirect
    return redirect('page_qualidade', permanent=False)

def page_validacao_fpd(request):
    """View para renderizar a página de validação de importações FPD"""
    return render(request, 'validacao-fpd.html')

def page_validacao_churn(request):
    """View para renderizar a página de validação de importações CHURN"""
    return render(request, 'validacao-churn.html')

def page_validacao_dfv(request):
    """View para renderizar a página de validação de importações DFV"""
    return render(request, 'validacao-dfv.html')

class SafraM10ListView(APIView):
    """Lista todas as safras disponíveis"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        safras = SafraM10.objects.all().order_by('-mes_referencia')
        data = []
        # Mapeamento de meses em português
        meses_pt = {
            1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
            5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
            9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
        }
        
        pode_ver_valor_bonus = is_member(request.user, ['Diretoria', 'Admin'])
        for s in safras:
            inicio = s.mes_referencia
            fim = inicio + relativedelta(months=1)
            contratos = filtrar_vendas_por_operadora(
                ContratoM10.objects.filter(
                    data_instalacao__gte=inicio,
                    data_instalacao__lt=fim,
                ),
                request.user,
                campo_plano='venda__plano',
            ).annotate(
                total_faturas=Count('faturas', distinct=True),
                faturas_pagas=Count(
                    'faturas',
                    filter=Q(faturas__status='PAGO'),
                    distinct=True,
                ),
            )
            contratos_lista = list(contratos)
            total_instalados = len(contratos_lista)
            total_ativos = sum(
                contrato.status_contrato == 'ATIVO'
                for contrato in contratos_lista
            )
            total_elegivel = sum(
                contrato.status_contrato == 'ATIVO'
                and not contrato.teve_downgrade
                and (
                    (
                        (contrato.total_faturas or 0) > 0
                        and contrato.total_faturas == contrato.faturas_pagas
                    )
                    or (
                        (contrato.total_faturas or 0) == 0
                        and (contrato.status_fatura_fpd or '').lower().startswith('paga')
                    )
                )
                for contrato in contratos_lista
            )
            mes_nome = meses_pt.get(s.mes_referencia.month, s.mes_referencia.strftime('%m'))
            mes_formatado = f"{mes_nome}/{s.mes_referencia.year}"
            data.append({
                'id': s.id,
                'mes_referencia': s.mes_referencia.isoformat(),
                'mes_referencia_formatado': mes_formatado,
                'total_instalados': total_instalados,
                'total_ativos': total_ativos,
                'total_elegivel_bonus': total_elegivel,
                'valor_bonus_total': float(total_elegivel * 150) if pode_ver_valor_bonus else 0,
            })
        return Response(data)

def _map_status_fpd(status_raw: str) -> str:
    """Mapeia status do FPD para rótulos amigáveis segundo mapeamento do usuário:
    - Paga → Paga
    - Paga_aguardando_repasse → Paga
    - Aguardando_arrecadacao → Não Pago
    - Ajustada → Paga
    - Erro_nao_recobravel → Não Pago
    """
    if not status_raw:
        return '-'
    mapping = {
        'paga': 'Paga',
        'paga_aguardando_repasse': 'Paga',
        'aguardando_arrecadacao': 'Não Pago',
        'ajustada': 'Paga',
        'erro_nao_recobravel': 'Não Pago',
    }
    key = status_raw.lower()
    return mapping.get(key, status_raw.replace('_', ' '))

def _safra_to_data_range(safra_param):
    """Converte parâmetro safra (ID SafraM10 ou YYYY-MM) em (data_inicio, data_fim) do mês.
    data_fim é exclusivo (primeiro dia do mês seguinte). Retorna (None, None) se inválido.
    """
    if not safra_param:
        return None, None
    try:
        pk = int(safra_param)
        s = SafraM10.objects.filter(pk=pk).first()
        if s:
            di = s.mes_referencia
            df = di + relativedelta(months=1)
            return di, df
    except (ValueError, TypeError):
        pass
    if isinstance(safra_param, str) and len(safra_param) == 7 and safra_param[4] == '-':
        try:
            ano, mes = int(safra_param[:4]), int(safra_param[5:7])
            di = date(ano, mes, 1)
            df = di + relativedelta(months=1)
            return di, df
        except (ValueError, TypeError):
            pass
    return None, None

def _recalcular_totais_safra_m10(safra_str):
    """GAP 3: Recalcula total_instalados, total_ativos, total_elegivel_bonus e valor_bonus_total da SafraM10.
    safra_str: formato YYYY-MM (mês de instalação).
    """
    data_inicio, data_fim = _safra_to_data_range(safra_str)
    if data_inicio is None or data_fim is None:
        return
    from django.db.models import Count, Q
    total_instalados = ContratoM10.objects.filter(
        data_instalacao__gte=data_inicio,
        data_instalacao__lt=data_fim,
    ).count()
    total_ativos = ContratoM10.objects.filter(
        data_instalacao__gte=data_inicio,
        data_instalacao__lt=data_fim,
        status_contrato='ATIVO',
    ).count()
    # Elegíveis: ativo, sem downgrade, todas as faturas cadastradas pagas (ou fallback FPD paga)
    contratos_safra = ContratoM10.objects.filter(
        data_instalacao__gte=data_inicio,
        data_instalacao__lt=data_fim,
    ).annotate(
        total_faturas=Count('faturas', distinct=True),
        faturas_pagas=Count('faturas', filter=Q(faturas__status='PAGO'), distinct=True),
    )
    elegiveis = 0
    for c in contratos_safra:
        total_f = c.total_faturas or 0
        pagas = c.faturas_pagas or 0
        if total_f == 0 and c.status_fatura_fpd and str(c.status_fatura_fpd).lower().startswith('paga'):
            total_f, pagas = 1, 1
        if (c.status_contrato == 'ATIVO' and not c.teve_downgrade and
                total_f > 0 and pagas == total_f):
            elegiveis += 1
    valor_bonus_total = elegiveis * 150
    SafraM10.objects.filter(mes_referencia=data_inicio).update(
        total_instalados=total_instalados,
        total_ativos=total_ativos,
        total_elegivel_bonus=elegiveis,
        valor_bonus_total=valor_bonus_total,
    )

class VendedoresM10View(APIView):
    """Lista vendedores que têm contratos na M-10 (opcionalmente filtrado por safra)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        safra_param = request.GET.get('safra')
        queryset = ContratoM10.objects.select_related('vendedor').filter(vendedor__isnull=False)
        queryset = filtrar_vendas_por_operadora(
            queryset,
            request.user,
            campo_plano='venda__plano',
        )
        if safra_param:
            data_inicio, data_fim = _safra_to_data_range(safra_param)
            if data_inicio is not None and data_fim is not None:
                queryset = queryset.filter(
                    data_instalacao__gte=data_inicio,
                    data_instalacao__lt=data_fim,
                )

        # Deduplica por vendedor_id para evitar repetição na lista
        vistos = {}
        for v in queryset.values('vendedor_id', 'vendedor__username', 'vendedor__first_name', 'vendedor__last_name'):
            vid = v['vendedor_id']
            if vid not in vistos and vid is not None:
                nome = f"{v.get('vendedor__first_name', '')} {v.get('vendedor__last_name', '')}".strip()
                vistos[vid] = {
                    'id': vid,
                    'username': v.get('vendedor__username') or '-',
                    'nome': nome or v.get('vendedor__username') or '-',
                }

        data = sorted(vistos.values(), key=lambda x: (x['username'] or '').lower())
        return Response(data)

class DashboardM10View(APIView):
    """Dashboard com estatísticas M-10"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            safra_id = request.GET.get('safra')
            if not safra_id:
                return Response({'error': 'Safra não informada'}, status=400)

            try:
                safra = SafraM10.objects.get(id=safra_id)
            except SafraM10.DoesNotExist:
                return Response({'error': 'Safra não encontrada'}, status=404)

            # Regra: safra = mês da data de instalação. Ao filtrar pelo mês selecionado,
            # exibir todos os contratos cuja data_instalacao está naquele mês.
            data_inicio = safra.mes_referencia
            data_fim = data_inicio + relativedelta(months=1)

            queryset = ContratoM10.objects.filter(
                data_instalacao__gte=data_inicio,
                data_instalacao__lt=data_fim,
            ).select_related('vendedor')
            queryset = filtrar_vendas_por_operadora(
                queryset,
                request.user,
                campo_plano='venda__plano',
            )
            
            vendedor = request.GET.get('vendedor')
            if vendedor:
                queryset = queryset.filter(vendedor_id=vendedor)
            
            status = request.GET.get('status')
            if status:
                queryset = queryset.filter(status_contrato=status)
            
            elegivel = request.GET.get('elegivel')
            if elegivel:
                queryset = queryset.filter(elegivel_bonus=(elegivel == 'true'))

            busca = request.GET.get('q')
            if busca:
                busca_digits = re.sub(r'\D', '', busca)
                filtros_busca = (
                    Q(numero_contrato__icontains=busca)
                    | Q(numero_contrato_definitivo__icontains=busca)
                    | Q(cliente_nome__icontains=busca)
                    | Q(ordem_servico__icontains=busca)
                )
                if busca_digits:
                    filtros_busca |= Q(cpf_cliente__icontains=busca_digits)
                queryset = queryset.filter(filtros_busca)

            # Anotações de faturas para calcular elegibilidade dinâmica
            queryset = queryset.annotate(
                total_faturas=Count('faturas', distinct=True),
                faturas_pagas=Count('faturas', filter=Q(faturas__status='PAGO'), distinct=True),
            )

            # Aplica fallback: se não houver faturas cadastradas mas status FPD for Paga, conta como 1/1
            contratos_list = list(queryset)
            for c in contratos_list:
                if c.total_faturas == 0 and c.status_fatura_fpd and str(c.status_fatura_fpd).lower().startswith('paga'):
                    c.total_faturas = 1
                    c.faturas_pagas = 1

            # Mapa da fatura 1 por contrato (prioridade para exibir vencimento/status na lista)
            ids_contratos = [c.id for c in contratos_list]
            faturas1_map = {
                f.contrato_id: f
                for f in FaturaM10.objects.filter(contrato_id__in=ids_contratos, numero_fatura=1)
            }
            status_display_map = dict(FaturaM10.STATUS_CHOICES)

            # Estatísticas
            total = len(contratos_list)
            ativos = len([c for c in contratos_list if c.status_contrato == 'ATIVO'])
            elegiveis = len([
                c for c in contratos_list
                if c.status_contrato == 'ATIVO'
                and not c.teve_downgrade
                and (c.total_faturas or 0) > 0
                and c.total_faturas == c.faturas_pagas
            ])
            valor_total = elegiveis * 150  # R$ 150 por contrato elegível
            # Valor total do bônus só visível para Diretoria e Admin
            pode_ver_valor_bonus = is_member(request.user, ['Diretoria', 'Admin'])
            if not pode_ver_valor_bonus:
                valor_total = 0

            taxa_permanencia = round((ativos / total * 100) if total > 0 else 0, 1)

            # Paginação - Limita a 100 registros por página
            page = int(request.GET.get('page', 1))
            page_size = int(request.GET.get('page_size', 100))
            start = (page - 1) * page_size
            end = start + page_size

            # Contratos para tabela (apenas dados essenciais)
            contratos_data = []
            for c in contratos_list[start:end]:
                is_elegivel = (
                    c.status_contrato == 'ATIVO'
                    and (c.total_faturas or 0) > 0
                    and c.faturas_pagas == c.total_faturas
                    and not c.teve_downgrade
                )
                data_instalacao_fmt = c.data_instalacao.strftime('%d/%m/%Y') if c.data_instalacao else '-'
                f1 = faturas1_map.get(c.id)
                venc_fatura1 = f1.data_vencimento.strftime('%d/%m/%Y') if f1 and f1.data_vencimento else None
                pagto_fatura1 = f1.data_pagamento.strftime('%d/%m/%Y') if f1 and f1.data_pagamento else None
                status_fatura1 = f1.status if f1 else None
                status_fatura1_display = status_display_map.get(status_fatura1, '-') if status_fatura1 else None
                # FPD permanece fallback se não houver fatura 1
                venc_exib = venc_fatura1 or (c.data_vencimento_fpd.strftime('%d/%m/%Y') if c.data_vencimento_fpd else '-')
                pagto_exib = pagto_fatura1 or (c.data_pagamento_fpd.strftime('%d/%m/%Y') if c.data_pagamento_fpd else '-')
                # Sempre mostrar status da fatura 1 se existir, senão FPD
                status_fpd_exib = status_fatura1 or (c.status_fatura_fpd or '-')
                # Aplicar mapeamento em ambos os casos (fatura 1 ou FPD)
                if status_fatura1_display:
                    status_fpd_display = status_fatura1_display
                else:
                    status_fpd_display = _map_status_fpd(c.status_fatura_fpd)
                contratos_data.append({
                    'id': c.id,
                    'numero_contrato': c.numero_contrato,
                    'numero_contrato_definitivo': c.numero_contrato_definitivo or '-',
                    'cliente_nome': c.cliente_nome,
                    'cpf_cliente': c.cpf_cliente,
                    'vendedor_nome': c.vendedor.username if c.vendedor else '-',
                    'data_instalacao': data_instalacao_fmt,
                    'plano_atual': c.plano_atual,
                    'status': c.status_contrato,
                    'status_display': c.get_status_contrato_display(),
                    'faturas_pagas': c.faturas_pagas,
                    'total_faturas': c.total_faturas,
                    'elegivel': is_elegivel,
                    # Dados de fatura 1 (prioritário) ou FPD como fallback
                    'status_fatura_fpd': status_fpd_exib,
                    'status_fatura_fpd_display': status_fpd_display,
                    'data_vencimento_fpd': venc_exib,
                    'data_pagamento_fpd': pagto_exib,
                    'valor_fatura_fpd': float(c.valor_fatura_fpd) if c.valor_fatura_fpd else 0,
                    'nr_dias_atraso_fpd': c.nr_dias_atraso_fpd or 0,
                })

            total_pages = (total + page_size - 1) // page_size

            return Response({
                'total': total,
                'ativos': ativos,
                'elegiveis': elegiveis,
                'valor_total': valor_total,
                'pode_ver_valor_bonus': pode_ver_valor_bonus,
                'taxa_permanencia': taxa_permanencia,
                'contratos': contratos_data,
                'page': page,
                'total_pages': total_pages,
                'page_size': page_size,
            })

        except Exception as e:
            logger.exception('Erro ao gerar dashboard M-10')
            return Response({'error': 'Erro ao carregar dashboard M-10', 'detail': str(e)}, status=500)

class DashboardFPDView(APIView):
    """Dashboard com estatísticas FPD"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            mes_str = request.GET.get('mes')  # formato: 2025-07
            
            # Filtrar faturas número 1 (primeira fatura)
            queryset = FaturaM10.objects.filter(numero_fatura=1)
            queryset = filtrar_vendas_por_operadora(
                queryset,
                request.user,
                campo_plano='contrato__venda__plano',
            )
            
            if mes_str:
                try:
                    ano, mes = mes_str.split('-')
                    queryset = queryset.filter(data_vencimento__year=ano, data_vencimento__month=mes)
                except ValueError:
                    return Response({'error': 'Parâmetro mes inválido. Use YYYY-MM.'}, status=400)
            
            status_filtro = request.GET.get('status')
            if status_filtro:
                queryset = queryset.filter(status=status_filtro)
            
            vendedor = request.GET.get('vendedor')
            if vendedor:
                queryset = queryset.filter(contrato__vendedor_id=vendedor)

            # Estatísticas
            total_geradas = queryset.count()
            total_pagas = queryset.filter(status='PAGO').count()
            total_aberto = total_geradas - total_pagas  # contas em aberto = total - pagas
            # Taxa FPD = volume de contas em aberto / total de contas (em %)
            taxa_fpd = round((total_aberto / total_geradas * 100) if total_geradas > 0 else 0, 1)

            # Faturas para tabela
            faturas_data = []
            for f in queryset.select_related('contrato', 'contrato__vendedor'):
                data_venc = f.data_vencimento.strftime('%d/%m/%Y') if f.data_vencimento else '-'
                data_pag = f.data_pagamento.strftime('%d/%m/%Y') if f.data_pagamento else None
                faturas_data.append({
                    'id': f.id,
                    'contrato_id': f.contrato.id,
                    'numero_contrato': f.contrato.numero_contrato,
                    'cliente_nome': f.contrato.cliente_nome,
                    'vendedor_nome': f.contrato.vendedor.username if f.contrato.vendedor else '-',
                    'data_vencimento': data_venc,
                    'valor': float(f.valor) if f.valor is not None else 0,
                    'data_pagamento': data_pag,
                    'status': f.status,
                    'status_display': f.get_status_display(),
                })

            return Response({
                'total_geradas': total_geradas,
                'total_pagas': total_pagas,
                'total_aberto': total_aberto,
                'taxa_fpd': taxa_fpd,
                'faturas': faturas_data,
            })

        except Exception as e:
            logger.exception('Erro ao gerar dashboard FPD')
            return Response({'error': 'Erro ao carregar dashboard FPD', 'detail': str(e)}, status=500)

class PopularSafraM10View(APIView):
    """Popula SafraM10 e ContratoM10 a partir da tabela Venda baseado em data_instalacao"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria', 'Qualidade']):
            return Response({'error': 'Sem permissão'}, status=403)

        mes_referencia = request.data.get('mes_referencia')  # Formato: '2025-07'
        
        if not mes_referencia:
            return Response({'error': 'mes_referencia é obrigatório (formato: YYYY-MM)'}, status=400)

        try:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            # Converte para data (primeiro dia do mês)
            ano, mes = mes_referencia.split('-')
            data_inicio = datetime(int(ano), int(mes), 1).date()
            # Próximo mês para o range
            if mes == '12':
                data_fim = datetime(int(ano) + 1, 1, 1).date()
            else:
                data_fim = datetime(int(ano), int(mes) + 1, 1).date()
            
            # Busca ou cria a Safra M-10
            safra, safra_criada = SafraM10.objects.get_or_create(
                mes_referencia=data_inicio,
                defaults={
                    'total_instalados': 0,
                    'total_ativos': 0,
                    'total_elegivel_bonus': 0,
                    'valor_bonus_total': 0,
                }
            )

            safra_str = mes_referencia  # YYYY-MM, usado para contagens e filtros

            # Busca Vendas com data_instalacao no mês de referência E status INSTALADA.
            # Ordena por data_criacao (mais antiga primeiro): quando a mesma O.S. tem várias vendas
            # (ex.: criada junho vs julho, ambas instaladas em julho), preferimos a de criação
            # fora do mês, que antes ficava "não considerada".
            vendas = Venda.objects.filter(
                data_instalacao__gte=data_inicio,
                data_instalacao__lt=data_fim,
                data_instalacao__isnull=False,
                ativo=True,
                status_esteira__nome__iexact='INSTALADA'
            ).order_by('data_criacao').select_related('cliente', 'vendedor', 'status_esteira', 'plano')
            vendas = filtrar_vendas_por_operadora(vendas, request.user)

            contratos_criados = 0
            contratos_duplicados = 0

            for venda in vendas:
                numero_contrato = venda.ordem_servico or f"VENDA_{venda.id}"
                # Evita duplicata: por O.S. ou por numero_contrato (VENDA_X quando sem O.S.)
                if venda.ordem_servico:
                    contrato_existe = ContratoM10.objects.filter(ordem_servico=venda.ordem_servico).exists()
                else:
                    contrato_existe = ContratoM10.objects.filter(numero_contrato=numero_contrato).exists()

                if contrato_existe:
                    contratos_duplicados += 1
                    continue

                # Cria novo ContratoM10 (safra = mês da instalação)
                contrato = ContratoM10.objects.create(
                    safra=safra_str,
                    venda=venda,
                    numero_contrato=numero_contrato,
                    ordem_servico=venda.ordem_servico,
                    cliente_nome=venda.cliente.nome_razao_social if venda.cliente else 'N/D',
                    cpf_cliente=venda.cliente.cpf_cnpj if venda.cliente else '',
                    vendedor=venda.vendedor,
                    data_instalacao=venda.data_instalacao,
                    plano_original=venda.plano.nome if venda.plano else 'N/D',
                    plano_atual=venda.plano.nome if venda.plano else 'N/D',
                    valor_plano=venda.plano.valor if venda.plano else 0,
                    status_contrato='ATIVO',
                    observacao=f"Importado de Venda #{venda.id}"
                )
                contratos_criados += 1

            # Conta por data_instalacao no mês (igual ao dashboard)
            total_contratos_safra = ContratoM10.objects.filter(
                data_instalacao__gte=data_inicio,
                data_instalacao__lt=data_fim,
            ).count()
            total_ativos = ContratoM10.objects.filter(
                data_instalacao__gte=data_inicio,
                data_instalacao__lt=data_fim,
                status_contrato='ATIVO',
            ).count()

            safra.total_instalados = total_contratos_safra
            safra.total_ativos = total_ativos
            safra.save()
            # GAP 3: Recalcular elegíveis e valor do bônus da safra
            _recalcular_totais_safra_m10(safra_str)

            return Response({
                'message': f'Safra {mes_referencia} populada com sucesso!',
                'safra_id': safra.id,
                'contratos_criados': contratos_criados,
                'contratos_duplicados': contratos_duplicados,
                'total_contratos_safra': total_contratos_safra,
            })

        except ValueError as e:
            return Response({'error': f'Formato de data inválido: {str(e)}'}, status=400)
        except Exception as e:
            return Response({'error': f'Erro ao popular safra: {str(e)}'}, status=500)

class ContratoM10DetailView(APIView):
    """Detalhes de um contrato com suas faturas"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        try:
            contrato = filtrar_vendas_por_operadora(
                ContratoM10.objects.all(),
                request.user,
                campo_plano='venda__plano',
            ).get(pk=pk)
            faturas = []
            for f in contrato.faturas.all().order_by('numero_fatura'):
                data_venc = f.data_vencimento.isoformat() if f.data_vencimento else None
                data_pag = f.data_pagamento.isoformat() if f.data_pagamento else None
                faturas.append({
                    'id': f.id,
                    'numero_fatura': f.numero_fatura,
                    'numero_fatura_operadora': f.numero_fatura_operadora or '',
                    'valor': float(f.valor) if f.valor is not None else 0,
                    'data_vencimento': data_venc,
                    'data_pagamento': data_pag or '',
                    'status': f.status,
                })
            
            return Response({
                'id': contrato.id,
                'numero_contrato': contrato.numero_contrato,
                'cliente_nome': contrato.cliente_nome,
                'cpf_cliente': contrato.cpf_cliente,
                'data_vencimento_fpd': contrato.data_vencimento_fpd.isoformat() if contrato.data_vencimento_fpd else None,
                'data_pagamento_fpd': contrato.data_pagamento_fpd.isoformat() if contrato.data_pagamento_fpd else None,
                'status_fatura_fpd': contrato.status_fatura_fpd or '',
                'valor_fatura_fpd': float(contrato.valor_fatura_fpd) if contrato.valor_fatura_fpd else 0,
                'faturas': faturas,
            })
        except ContratoM10.DoesNotExist:
            return Response({'error': 'Contrato não encontrado'}, status=404)
        except Exception as e:
            logger.exception('Erro ao recuperar contrato M-10')
            return Response({'error': 'Erro ao carregar contrato', 'detail': str(e)}, status=500)

class ImportarFPDView(APIView):
    """Importa planilha FPD da operadora e faz crossover com ContratoM10 por O.S"""
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)
    
    def post(self, request):
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria', 'Qualidade']):
            return Response({'error': 'Sem permissão'}, status=403)

        arquivo = request.FILES.get('file')
        if not arquivo:
            return Response({'error': 'Arquivo não enviado'}, status=400)

        from .models import ImportacaoFPD, LogImportacaoFPD
        from django.utils import timezone
        from django.db import transaction
        
        # Criar log de importação
        log = LogImportacaoFPD.objects.create(
            nome_arquivo=arquivo.name,
            usuario=request.user,
            status='PROCESSANDO'
        )
        
        # Ler arquivo em memória para passar para thread
        arquivo_bytes = arquivo.read()
        arquivo_nome = arquivo.name
        user_id = request.user.id
        
        # Iniciar processamento em thread background
        def processar_fpd_async():
            self._processar_fpd_interno(log.id, arquivo_bytes, arquivo_nome, user_id)
        
        thread = threading.Thread(target=processar_fpd_async, daemon=True)
        thread.start()
        
        # Retornar imediatamente ao cliente
        return Response({
            'success': True,
            'log_id': log.id,
            'message': 'Importação FPD iniciada! O processamento continuará em segundo plano. Atualize a página em alguns minutos para ver o resultado.',
            'status': 'PROCESSANDO',
            'background': True
        })
    
    def _processar_fpd_interno(self, log_id, arquivo_bytes, arquivo_nome, user_id):
        """Processa FPD em background thread"""
        from .models import ImportacaoFPD, LogImportacaoFPD
        from django.utils import timezone
        from django.db import transaction
        from io import BytesIO
        
        # Recuperar log e usuário
        log = LogImportacaoFPD.objects.get(id=log_id)
        User = get_user_model()
        usuario = User.objects.get(id=user_id)
        # Recuperar log e usuário
        log = LogImportacaoFPD.objects.get(id=log_id)
        User = get_user_model()
        usuario = User.objects.get(id=user_id)
        
        inicio = timezone.now()
        os_nao_encontradas = []
        erros_detalhados = []

        try:
            # Criar objeto BytesIO do arquivo
            arquivo_io = BytesIO(arquivo_bytes)
            
            # Lê arquivo Excel/CSV
            # IMPORTANTE: Ler colunas numéricas como STRING para preservar leading zeros
            dtype_spec = {
                'ID_CONTRATO': str,      # Força leitura como texto
                'NR_FATURA': str,        # Força leitura como texto
                'NR_ORDEM': str,         # Força leitura como texto
                'NR_ORDEM_VENDA': str,   # Portal Parceiros
            }
            
            from crm_app.portal_parceiros_import_utils import (
                coluna_nr_ordem_fpd_presente,
                extrair_indicador_fpd,
                extrair_vl_fatura_fpd,
                ler_excel_fpd,
                normalizar_colunas_fpd,
            )

            try:
                if arquivo_nome.endswith('.csv'):
                    df = pd.read_csv(arquivo_io, dtype=dtype_spec)
                elif arquivo_nome.endswith('.xlsb'):
                    df = ler_excel_fpd(arquivo_io, engine='pyxlsb', dtype_base=dtype_spec)
                else:
                    df = ler_excel_fpd(arquivo_io, dtype_base=dtype_spec)
            except Exception as e:
                if arquivo_nome.endswith('.xlsb'):
                    log.status = 'ERRO'
                    log.mensagem_erro = f'Formato .xlsb não suportado: {str(e)}'
                    log.finalizado_em = timezone.now()
                    log.calcular_duracao()
                    log.save()
                    return
                raise

            df = normalizar_colunas_fpd(df)

            # Validar presença da coluna obrigatória NR_ORDEM (ou alias nr_ordem_venda).
            # A caixa do cabeçalho não importa: nr_ordem e NR_ORDEM são equivalentes.
            if not coluna_nr_ordem_fpd_presente(df):
                colunas_encontradas = ', '.join(sorted(str(c) for c in list(df.columns)[:15]))
                aba = df.attrs.get('aba_fpd')
                onde = f' na aba "{aba}"' if aba else ''
                log.status = 'ERRO'
                log.mensagem_erro = (
                    'Coluna NR_ORDEM não encontrada no arquivo. '
                    'A planilha FPD deve ter "NR_ORDEM" ou "NR_ORDEM_VENDA" (Portal Parceiros). '
                    f'Colunas encontradas{onde}: {colunas_encontradas}' + ('...' if len(df.columns) > 15 else '')
                )
                log.finalizado_em = timezone.now()
                log.calcular_duracao()
                log.save()
                return
            
            log.total_linhas = len(df)
            log.save(update_fields=['total_linhas'])
            registros_nao_encontrados = 0
            registros_importacoes_fpd = 0
            registros_atualizados = 0
            registros_pulados = 0
            valor_total = 0
            data_importacao_agora = timezone.now()
            
            # Otimização: pre-carregar contratos em memória para evitar N queries
            # Criar dicionário com múltiplas variações de chaves para melhor matching
            contratos_dict = {}
            # Pre-carregar faturas para evitar N+1 queries
            contratos_list = list(ContratoM10.objects.prefetch_related('faturas').all())
            # Criar dicionário de faturas por contrato para acesso rápido
            faturas_por_contrato = {}
            for c in contratos_list:
                if c.ordem_servico:
                    os = str(c.ordem_servico).strip()
                    if not os:
                        continue
                    # Indexar por múltiplas variações para facilitar busca
                    os_sem_zeros = os.lstrip('0') or '0'  # Proteger contra string vazia
                    variacoes = [
                        os,
                        os_sem_zeros,
                        os.zfill(8) if len(os) <= 8 else os,  # 8 dígitos (compatível com churn)
                        f'OS-{os}',
                        f'OS-{os_sem_zeros}',
                        f'OS-{os.zfill(8)}' if len(os) <= 8 else None,
                    ]
                    variacoes = [v for v in variacoes if v]
                    for variacao in variacoes:
                        if variacao and variacao not in contratos_dict:
                            contratos_dict[variacao] = c
                # Pre-carregar faturas do contrato em dicionário para acesso rápido
                faturas_contrato = list(c.faturas.all())
                faturas_por_contrato[c.id] = {f.numero_fatura: f for f in faturas_contrato}
            
            # Uma linha por nr_fatura+indicador (ou O.S./id_contrato sem zeros à esquerda).
            # SPD não pode sobrescrever o registro do FPD: a chave inclui o indicador.
            from crm_app.services.fpd_import_service import (
                buscar_importacao_indexada,
                indexar_importacoes,
                match_status_para_contrato,
                registrar_importacao_no_indice,
            )
            importacoes_dict = indexar_importacoes(ImportacaoFPD.objects.all())
            
            # Listas para bulk operations (reduz queries drasticamente)
            faturas_para_criar = []
            faturas_para_atualizar = []
            importacoes_para_criar = []
            importacoes_para_atualizar = []
            # GAP 1+2: contratos que tiveram fatura 1 criada/atualizada (para atualizar ContratoM10 e elegibilidade)
            contratos_afetados_ids = set()
            contratos_fatura1_ids = set()
            faturas_atualizar_ids: set[int] = set()

            def _carregar_faturas_contrato(contrato_id: int) -> dict:
                """Garante cache com faturas do banco (signal de órfão cria fatura 1 na hora)."""
                cache = faturas_por_contrato.get(contrato_id)
                if cache is None:
                    cache = {
                        f.numero_fatura: f
                        for f in FaturaM10.objects.filter(contrato_id=contrato_id)
                    }
                    faturas_por_contrato[contrato_id] = cache
                return cache

            from crm_app.services.fpd_import_service import aplicar_status_fpd_com_conferencia

            def _agendar_fatura(contrato, numero: int, campos: dict) -> None:
                """Agenda create/update da fatura do indicador (1=FPD, 2=SPD, 3=TPD)."""
                cache = _carregar_faturas_contrato(contrato.id)
                fatura = cache.get(numero)
                if fatura is None:
                    fatura = FaturaM10.objects.filter(
                        contrato_id=contrato.id, numero_fatura=numero
                    ).first()
                    if fatura:
                        cache[numero] = fatura

                if fatura is not None and getattr(fatura, 'pk', None):
                    campos = aplicar_status_fpd_com_conferencia(
                        fatura,
                        status_fpd=campos.get('status') or 'NAO_PAGO',
                        campos_fpd=campos,
                    )
                    for chave, valor in campos.items():
                        setattr(fatura, chave, valor)
                    if fatura.pk not in faturas_atualizar_ids:
                        faturas_para_atualizar.append(fatura)
                        faturas_atualizar_ids.add(fatura.pk)
                    cache[numero] = fatura
                elif fatura is not None:
                    # Já enfileirada em faturas_para_criar (O.S repetida na planilha)
                    for chave, valor in campos.items():
                        setattr(fatura, chave, valor)
                else:
                    nova = FaturaM10(contrato=contrato, numero_fatura=numero, **campos)
                    faturas_para_criar.append(nova)
                    cache[numero] = nova

            with transaction.atomic():  # Garantir atomicidade
                for idx, row in df.iterrows():
                    try:
                        # Busca por O.S (nr_ordem - com coluna normalizada para minúsculas)
                        nr_ordem_raw = row.get('nr_ordem', '')
                        
                        # Converter para string mas MANTER ZEROS à esquerda
                        if pd.isna(nr_ordem_raw):
                            registros_pulados += 1
                            continue
                        
                        nr_ordem = str(nr_ordem_raw).strip()
                        
                        # Se for número, remover ".0" se existir (vem do pandas quando lê números do Excel)
                        if nr_ordem.replace('.', '').replace('-', '').isdigit():
                            nr_ordem = nr_ordem.split('.')[0]
                        
                        if not nr_ordem or nr_ordem == 'nan':
                            registros_pulados += 1
                            continue

                        # Tenta encontrar contrato por ordem_servico com variações (lookup em memória)
                        # Tenta múltiplas variações para melhor matching
                        contrato = None
                        variacoes_nr_ordem = [
                            nr_ordem,                          # Exato (como veio)
                            nr_ordem.zfill(8),                # Com zeros à esquerda (8 dígitos)
                            nr_ordem.lstrip('0') or '0',       # Sem zeros à esquerda
                            f'OS-{nr_ordem}',                  # Com prefixo OS-
                            f'OS-{nr_ordem.zfill(8)}',         # Prefixo OS- com zeros
                            f'OS-{nr_ordem.lstrip("0") or "0"}', # Prefixo OS- sem zeros
                        ]
                        for variacao in variacoes_nr_ordem:
                            if variacao in contratos_dict:
                                contrato = contratos_dict[variacao]
                                break
                        if contrato:
                            # Enriquece CPF/nome a partir da venda quando o FPD só traz O.S.
                            if contrato.venda_id:
                                venda_fk = contrato.venda
                                if venda_fk and venda_fk.cliente_id:
                                    cli = venda_fk.cliente
                                    if cli and cli.cpf_cnpj and not (contrato.cpf_cliente or '').strip():
                                        contrato.cpf_cliente = cli.cpf_cnpj
                                    if cli and cli.nome_razao_social:
                                        contrato.cliente_nome = cli.nome_razao_social
                                    if getattr(contrato, 'orfao', False) and (contrato.cpf_cliente or '').strip():
                                        contrato.orfao = False
                                    contrato.save(update_fields=[
                                        'cpf_cliente', 'cliente_nome', 'orfao', 'atualizado_em'
                                    ] if hasattr(contrato, 'orfao') else [
                                        'cpf_cliente', 'cliente_nome', 'atualizado_em'
                                    ])
                            
                            # ID_CONTRATO e NR_FATURA já vêm como STRING do pandas (dtype=str)
                            nr_contrato = str(row.get('id_contrato', '')).strip()
                            if nr_contrato and nr_contrato != 'nan':
                                contrato.numero_contrato_definitivo = nr_contrato
                                # Save será feito em bulk ao final
                            
                            # Extrai dados FPD
                            # Já vêm como STRING do pandas, preservando zeros
                            id_contrato = str(row.get('id_contrato', '')).strip()
                            dt_venc = row.get('dt_venc_orig')
                            dt_pgto = row.get('dt_pagamento')
                            status_str = str(row.get('ds_status_fatura', 'NAO_PAGO')).upper()
                            nr_fatura = str(row.get('nr_fatura', '')).strip()
                            vl_fatura_float = extrair_vl_fatura_fpd(row)
                            indicador_fpd = extrair_indicador_fpd(row)
                            nr_dias_atraso = row.get('nr_dias_atraso', 0)
                            
                            ds_sit = str(row.get('ds_sit_fatura') or '').strip()
                            if ds_sit.lower() == 'nan':
                                ds_sit = ''

                            # Extrair e converter datas - Excel armazena como números serial
                            dt_venc = row.get('dt_venc_orig')
                            if pd.notna(dt_venc):
                                # Se for número, converter de serial Excel
                                if isinstance(dt_venc, (int, float)):
                                    dt_venc_date = (pd.Timestamp("1900-01-01") + pd.Timedelta(days=dt_venc - 2)).date()
                                else:
                                    dt_venc_date = pd.to_datetime(dt_venc).date()
                            else:
                                dt_venc_date = timezone.now().date()

                            dt_pgto = row.get('dt_pagamento')
                            if pd.notna(dt_pgto):
                                # Se for número, converter de serial Excel
                                if isinstance(dt_pgto, (int, float)):
                                    dt_pgto_date = (pd.Timestamp("1900-01-01") + pd.Timedelta(days=dt_pgto - 2)).date()
                                else:
                                    dt_pgto_date = pd.to_datetime(dt_pgto).date()
                            else:
                                dt_pgto_date = None

                            # Se houver data de vencimento, define safra de FPD por mês de vencimento
                            if dt_venc_date:
                                safra_fpd_mes = dt_venc_date.replace(day=1)
                                safra_fpd, _ = SafraM10.objects.get_or_create(
                                    mes_referencia=safra_fpd_mes,
                                    defaults={'total_instalados': 0, 'total_ativos': 0}
                                )

                            # FPD=1ª, SPD=2ª, TPD=3ª. A planilha não pode cair sempre na fatura 1.
                            nr_dias_atraso_int = int(nr_dias_atraso) if pd.notna(nr_dias_atraso) else 0
                            numero_fatura = INDICADOR_PARA_NUMERO_FATURA.get(indicador_fpd, 1)
                            status = resolver_status_fatura_fpd(
                                status_str,
                                ds_sit_fatura=ds_sit,
                                data_vencimento=dt_venc_date,
                                dias_atraso=nr_dias_atraso_int,
                            )

                            _agendar_fatura(contrato, numero_fatura, {
                                'numero_fatura_operadora': nr_fatura,
                                'valor': vl_fatura_float,
                                'data_vencimento': dt_venc_date,
                                'data_pagamento': dt_pgto_date,
                                'dias_atraso': nr_dias_atraso_int,
                                'status': status,
                                'id_contrato_fpd': id_contrato,
                                'dt_pagamento_fpd': dt_pgto_date,
                                'ds_status_fatura_fpd': status_str,
                                'data_importacao_fpd': data_importacao_agora,
                            })
                            contratos_afetados_ids.add(contrato.id)
                            if numero_fatura == 1:
                                contratos_fatura1_ids.add(contrato.id)

                            # Preparar ImportacaoFPD para bulk (nr_fatura+indicador, senão O.S. sem zeros)
                            importacao_existente = buscar_importacao_indexada(
                                importacoes_dict, nr_ordem, indicador_fpd, nr_fatura, id_contrato,
                            )
                            
                            if importacao_existente:
                                # Atualizar registro existente com novos dados da planilha
                                importacao_existente.id_contrato = id_contrato
                                importacao_existente.nr_fatura = nr_fatura  # Atualiza também o nr_fatura
                                importacao_existente.dt_venc_orig = dt_venc_date
                                importacao_existente.dt_pagamento = dt_pgto_date
                                importacao_existente.nr_dias_atraso = nr_dias_atraso_int
                                importacao_existente.ds_status_fatura = status_str
                                importacao_existente.ds_sit_fatura = ds_sit.upper()
                                importacao_existente.vl_fatura = vl_fatura_float
                                importacao_existente.indicador = indicador_fpd
                                importacao_existente.numero_fatura_m10 = numero_fatura
                                importacao_existente.contrato_m10 = contrato
                                importacao_existente.match_status = match_status_para_contrato(contrato)
                                registrar_importacao_no_indice(importacoes_dict, importacao_existente)
                                if importacao_existente.pk and importacao_existente not in importacoes_para_atualizar:
                                    importacoes_para_atualizar.append(importacao_existente)
                                registros_atualizados += 1
                            else:
                                # Criar novo registro
                                nova_imp = ImportacaoFPD(
                                    nr_ordem=nr_ordem,
                                    nr_fatura=nr_fatura,
                                    id_contrato=id_contrato,
                                    dt_venc_orig=dt_venc_date,
                                    dt_pagamento=dt_pgto_date,
                                    nr_dias_atraso=nr_dias_atraso_int,
                                    ds_status_fatura=status_str,
                                    ds_sit_fatura=ds_sit.upper(),
                                    vl_fatura=vl_fatura_float,
                                    indicador=indicador_fpd,
                                    numero_fatura_m10=numero_fatura,
                                    contrato_m10=contrato,
                                    match_status=match_status_para_contrato(contrato),
                                )
                                importacoes_para_criar.append(nova_imp)
                                registrar_importacao_no_indice(importacoes_dict, nova_imp)
                                registros_importacoes_fpd += 1
                            
                            valor_total += vl_fatura_float
                        else:  # Contrato não encontrado → cria órfão Qualidade (double-check FPD)
                            from crm_app.services.qualidade_service import criar_contrato_orfao_fpd

                            id_contrato = str(row.get('id_contrato', '')).strip()
                            if id_contrato == 'nan':
                                id_contrato = ''
                            dt_venc = row.get('dt_venc_orig')
                            dt_pgto = row.get('dt_pagamento')
                            status_str = str(row.get('ds_status_fatura', 'NAO_PAGO')).upper()
                            nr_fatura = str(row.get('nr_fatura', '')).strip()
                            vl_fatura_float = extrair_vl_fatura_fpd(row)
                            indicador_fpd = extrair_indicador_fpd(row)
                            nr_dias_atraso = row.get('nr_dias_atraso', 0)
                            ds_sit = str(row.get('ds_sit_fatura') or '').strip()
                            if ds_sit.lower() == 'nan':
                                ds_sit = ''

                            if pd.notna(dt_venc):
                                if isinstance(dt_venc, (int, float)):
                                    dt_venc_date = (pd.Timestamp("1900-01-01") + pd.Timedelta(days=dt_venc - 2)).date()
                                else:
                                    dt_venc_date = pd.to_datetime(dt_venc).date()
                            else:
                                dt_venc_date = timezone.now().date()

                            if pd.notna(dt_pgto):
                                if isinstance(dt_pgto, (int, float)):
                                    dt_pgto_date = (pd.Timestamp("1900-01-01") + pd.Timedelta(days=dt_pgto - 2)).date()
                                else:
                                    dt_pgto_date = pd.to_datetime(dt_pgto).date()
                            else:
                                dt_pgto_date = None

                            vl_fatura_float = extrair_vl_fatura_fpd(row)
                            nr_dias_atraso_int = int(nr_dias_atraso) if pd.notna(nr_dias_atraso) else 0
                            numero_fatura = INDICADOR_PARA_NUMERO_FATURA.get(indicador_fpd, 1)
                            status = resolver_status_fatura_fpd(
                                status_str,
                                ds_sit_fatura=ds_sit,
                                data_vencimento=dt_venc_date,
                                dias_atraso=nr_dias_atraso_int,
                            )

                            try:
                                contrato_orfao = criar_contrato_orfao_fpd(
                                    ordem_servico=nr_ordem,
                                    id_contrato=id_contrato or None,
                                    dt_vencimento=dt_venc_date,
                                    valor_fatura=vl_fatura_float,
                                    status_fatura=status_str,
                                )
                                # Indexa para não recriar na mesma importação
                                for variacao in [
                                    nr_ordem,
                                    nr_ordem.zfill(8),
                                    nr_ordem.lstrip('0') or '0',
                                    f'OS-{nr_ordem}',
                                ]:
                                    contratos_dict[variacao] = contrato_orfao
                                # Signal post_save já pode ter criado fatura 1 — recarrega do banco
                                faturas_por_contrato[contrato_orfao.id] = {
                                    f.numero_fatura: f
                                    for f in FaturaM10.objects.filter(contrato_id=contrato_orfao.id)
                                }
                                _agendar_fatura(contrato_orfao, numero_fatura, {
                                    'numero_fatura_operadora': nr_fatura,
                                    'valor': vl_fatura_float,
                                    'data_vencimento': dt_venc_date,
                                    'data_pagamento': dt_pgto_date,
                                    'dias_atraso': nr_dias_atraso_int,
                                    'status': status,
                                    'id_contrato_fpd': id_contrato,
                                    'dt_pagamento_fpd': dt_pgto_date,
                                    'ds_status_fatura_fpd': status_str,
                                    'data_importacao_fpd': data_importacao_agora,
                                })
                                contratos_afetados_ids.add(contrato_orfao.id)
                                if numero_fatura == 1:
                                    contratos_fatura1_ids.add(contrato_orfao.id)
                                vinculo_contrato = contrato_orfao
                            except Exception as e_orf:
                                logger.warning('Falha ao criar órfão FPD OS=%s: %s', nr_ordem, e_orf)
                                vinculo_contrato = None

                            importacao_sem_contrato = buscar_importacao_indexada(
                                importacoes_dict, nr_ordem, indicador_fpd, nr_fatura, id_contrato,
                            )
                            status_match = match_status_para_contrato(
                                vinculo_contrato, sem_contrato_real=True,
                            )
                            if importacao_sem_contrato:
                                importacao_sem_contrato.id_contrato = id_contrato
                                importacao_sem_contrato.nr_fatura = nr_fatura
                                importacao_sem_contrato.dt_venc_orig = dt_venc_date
                                importacao_sem_contrato.dt_pagamento = dt_pgto_date
                                importacao_sem_contrato.nr_dias_atraso = nr_dias_atraso_int
                                importacao_sem_contrato.ds_status_fatura = status_str
                                importacao_sem_contrato.ds_sit_fatura = ds_sit.upper()
                                importacao_sem_contrato.vl_fatura = vl_fatura_float
                                importacao_sem_contrato.indicador = indicador_fpd
                                importacao_sem_contrato.numero_fatura_m10 = numero_fatura
                                importacao_sem_contrato.contrato_m10 = vinculo_contrato
                                importacao_sem_contrato.match_status = status_match
                                registrar_importacao_no_indice(importacoes_dict, importacao_sem_contrato)
                                if importacao_sem_contrato.pk and importacao_sem_contrato not in importacoes_para_atualizar:
                                    importacoes_para_atualizar.append(importacao_sem_contrato)
                                registros_nao_encontrados += 1
                            else:
                                nova_imp = ImportacaoFPD(
                                    nr_ordem=nr_ordem,
                                    nr_fatura=nr_fatura,
                                    id_contrato=id_contrato,
                                    dt_venc_orig=dt_venc_date,
                                    dt_pagamento=dt_pgto_date,
                                    nr_dias_atraso=nr_dias_atraso_int,
                                    ds_status_fatura=status_str,
                                    ds_sit_fatura=ds_sit.upper(),
                                    vl_fatura=vl_fatura_float,
                                    indicador=indicador_fpd,
                                    numero_fatura_m10=numero_fatura,
                                    contrato_m10=vinculo_contrato,
                                    match_status=status_match,
                                )
                                importacoes_para_criar.append(nova_imp)
                                registrar_importacao_no_indice(importacoes_dict, nova_imp)
                                registros_importacoes_fpd += 1
                                registros_nao_encontrados += 1

                            valor_total += vl_fatura_float
                            if len(os_nao_encontradas) < 20:
                                os_nao_encontradas.append(f"{nr_ordem} (órfão criado)" if vinculo_contrato else f"{nr_ordem} (sem contrato)")
                            continue
                    
                    except Exception as e:
                        erros_detalhados.append(f"Linha {idx+2}: {str(e)}")
                        if len(erros_detalhados) <= 10:
                            log.detalhes_json['erros'] = erros_detalhados
                
                # Executar bulk operations (reduz milhares de queries para dezenas)
                if faturas_para_criar:
                    # Última defesa: evita duplicate key se o mesmo (contrato, nº) entrou 2x
                    vistas: dict[tuple, int] = {}
                    faturas_dedup: list = []
                    for fat in faturas_para_criar:
                        cid = fat.contrato_id if fat.contrato_id is not None else (
                            fat.contrato.id if fat.contrato is not None else None
                        )
                        chave = (cid, fat.numero_fatura)
                        if chave in vistas:
                            faturas_dedup[vistas[chave]] = fat
                        else:
                            vistas[chave] = len(faturas_dedup)
                            faturas_dedup.append(fat)

                    ids_contratos_criar = {c for c, _ in vistas.keys() if c is not None}
                    ja_existem = {
                        (cid, num): pk
                        for cid, num, pk in FaturaM10.objects.filter(
                            contrato_id__in=ids_contratos_criar,
                        ).values_list('contrato_id', 'numero_fatura', 'id')
                    } if ids_contratos_criar else {}

                    so_criar = []
                    for fat in faturas_dedup:
                        cid = fat.contrato_id if fat.contrato_id is not None else (
                            fat.contrato.id if fat.contrato is not None else None
                        )
                        chave = (cid, fat.numero_fatura)
                        if chave in ja_existem:
                            fat.pk = ja_existem[chave]
                            if fat.pk not in faturas_atualizar_ids:
                                faturas_para_atualizar.append(fat)
                                faturas_atualizar_ids.add(fat.pk)
                        else:
                            so_criar.append(fat)
                    if so_criar:
                        FaturaM10.objects.bulk_create(so_criar, batch_size=500)
                if faturas_para_atualizar:
                    FaturaM10.objects.bulk_update(faturas_para_atualizar, [
                        'numero_fatura_operadora', 'valor', 'data_vencimento',
                        'data_pagamento', 'dias_atraso', 'status', 'id_contrato_fpd',
                        'dt_pagamento_fpd', 'ds_status_fatura_fpd', 'data_importacao_fpd'
                    ], batch_size=500)
                
                if importacoes_para_criar:
                    ImportacaoFPD.objects.bulk_create(importacoes_para_criar, batch_size=500)
                if importacoes_para_atualizar:
                    ImportacaoFPD.objects.bulk_update(importacoes_para_atualizar, [
                        'id_contrato', 'nr_fatura', 'dt_venc_orig', 'dt_pagamento', 'nr_dias_atraso',
                        'ds_status_fatura', 'ds_sit_fatura', 'vl_fatura', 'indicador',
                        'numero_fatura_m10', 'contrato_m10', 'match_status',
                    ], batch_size=500)
                
                # Salvar contratos atualizados em bulk
                contratos_para_atualizar = [c for c in contratos_dict.values() if c.numero_contrato_definitivo]
                if contratos_para_atualizar:
                    ContratoM10.objects.bulk_update(contratos_para_atualizar, ['numero_contrato_definitivo'], batch_size=500)

                # GAP 1+2: Atualizar campos FPD no ContratoM10 e recalcular elegibilidade nos contratos afetados
                if contratos_fatura1_ids:
                    faturas1 = FaturaM10.objects.filter(
                        contrato_id__in=contratos_fatura1_ids,
                        numero_fatura=1
                    ).select_related('contrato')
                    contratos_fpd_atualizar = []
                    for fatura in faturas1:
                        c = fatura.contrato
                        c.data_vencimento_fpd = fatura.data_vencimento
                        c.data_pagamento_fpd = fatura.data_pagamento
                        c.status_fatura_fpd = fatura.ds_status_fatura_fpd or (fatura.status if fatura.status else None)
                        c.valor_fatura_fpd = fatura.valor
                        c.nr_dias_atraso_fpd = fatura.dias_atraso or 0
                        c.data_ultima_sincronizacao_fpd = data_importacao_agora
                        contratos_fpd_atualizar.append(c)
                    if contratos_fpd_atualizar:
                        ContratoM10.objects.bulk_update(contratos_fpd_atualizar, [
                            'data_vencimento_fpd', 'data_pagamento_fpd', 'status_fatura_fpd',
                            'valor_fatura_fpd', 'nr_dias_atraso_fpd', 'data_ultima_sincronizacao_fpd'
                        ], batch_size=500)
                    for cid in contratos_afetados_ids:
                        try:
                            contrato = ContratoM10.objects.get(pk=cid)
                            contrato.calcular_elegibilidade()
                        except ContratoM10.DoesNotExist:
                            pass
                    # GAP 3: Recalcular totais das safras afetadas
                    safras_afetadas = set(
                        ContratoM10.objects.filter(id__in=contratos_afetados_ids).values_list('safra', flat=True)
                    )
                    safras_afetadas.discard(None)
                    safras_afetadas.discard('')
                    for safra_str in safras_afetadas:
                        _recalcular_totais_safra_m10(safra_str)

            # Finalizar log
            log.finalizado_em = timezone.now()
            log.calcular_duracao()
            # Total processadas = novos criados + atualizados + sem contrato criados/atualizados
            log.total_processadas = registros_importacoes_fpd + registros_atualizados
            log.total_erros = len(erros_detalhados)
            log.total_contratos_nao_encontrados = registros_nao_encontrados
            log.total_valor_importado = valor_total
            log.exemplos_nao_encontrados = ', '.join(os_nao_encontradas[:10]) if os_nao_encontradas else None
            
            # Debug log
            print(f"DEBUG Final: Pulados={registros_pulados} | Criados={registros_importacoes_fpd} | Atualizados={registros_atualizados} | Sem M10={registros_nao_encontrados}")
            
            if registros_pulados == log.total_linhas:
                # TODAS as linhas foram puladas!
                log.status = 'ERRO'
                log.mensagem_erro = f'Todas as {registros_pulados} linhas foram puladas (NR_ORDEM vazio ou inválido). Verificar formato do arquivo.'
            elif registros_nao_encontrados > 0 and registros_atualizados == 0:
                # Todos os registros foram salvos sem contrato (sem vincular ao M10)
                log.status = 'PARCIAL'
                log.mensagem_erro = f'{registros_nao_encontrados} registros FPD importados sem vínculo M10 (O.S não encontrados na base ContratoM10). Você pode fazer matching depois.'
            elif registros_nao_encontrados > 0:
                # Alguns registros com contrato, alguns sem
                log.status = 'PARCIAL'
                log.mensagem_erro = f'{registros_atualizados} registros vinculados a contratos M10, {registros_nao_encontrados} importados sem vínculo (O.S não encontradas). Pode fazer matching depois.'
            else:
                log.status = 'SUCESSO'
            
            log.save()

            # FIM DO PROCESSAMENTO - retorno já foi enviado antes via HTTP
            
        except Exception as e:
            log.status = 'ERRO'
            log.mensagem_erro = str(e)
            log.finalizado_em = timezone.now()
            log.calcular_duracao()
            log.save()

class LogsImportacaoFPDView(APIView):
    """Lista logs de importações FPD"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request):
        from .models import LogImportacaoFPD
        
        # Buscar últimos 20 logs do usuário (se não for admin, só seus próprios)
        if is_member(request.user, ['Admin', 'Diretoria']):
            logs = LogImportacaoFPD.objects.all().order_by('-iniciado_em')[:20]
        else:
            logs = LogImportacaoFPD.objects.filter(usuario=request.user).order_by('-iniciado_em')[:20]
        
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
                'total_contratos_nao_encontrados': log.total_contratos_nao_encontrados,
                'total_valor_importado': str(log.total_valor_importado) if log.total_valor_importado else '0.00',
                'mensagem_erro': log.mensagem_erro,
                'usuario_nome': log.usuario.get_full_name() if log.usuario else 'Sistema',
                'exemplos_nao_encontrados': log.exemplos_nao_encontrados,
            })
        
        return Response({
            'success': True,
            'logs': logs_data
        })

class LimparBaseDFVView(APIView):
    """
    Consulta e remove a base local DFV (fachadas) do banco.

    A consulta de fachada no WhatsApp já usa Power BI; esta tabela local
    só consome armazenamento. TRUNCATE é usado para liberar espaço rápido
    em volumes grandes (milhões de linhas).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.models import DFV, LogImportacaoDFV

        if not request.user.is_staff and not is_member(request.user, ['Admin', 'Diretoria']):
            return Response(
                {'error': 'Apenas administradores podem consultar o tamanho da base DFV.'},
                status=403,
            )

        em_andamento = LogImportacaoDFV.objects.filter(status='PROCESSANDO').exists()
        return Response({
            'success': True,
            'total_registros': DFV.objects.count(),
            'total_logs': LogImportacaoDFV.objects.count(),
            'importacao_em_andamento': em_andamento,
        })

    def post(self, request):
        from django.db import connection
        from crm_app.models import DFV, LogImportacaoDFV

        if not request.user.is_staff and not is_member(request.user, ['Admin', 'Diretoria']):
            return Response(
                {'error': 'Apenas administradores podem excluir a base DFV.'},
                status=403,
            )

        confirmacao = str(request.data.get('confirmacao', '')).strip().upper()
        if confirmacao != 'EXCLUIR DFV':
            return Response(
                {
                    'error': 'Confirmação inválida. Envie confirmacao="EXCLUIR DFV" para prosseguir.',
                },
                status=400,
            )

        if LogImportacaoDFV.objects.filter(status='PROCESSANDO').exists():
            return Response(
                {
                    'error': (
                        'Há uma importação DFV em andamento. '
                        'Aguarde concluir ou cancele antes de excluir a base.'
                    ),
                },
                status=409,
            )

        incluir_logs = bool(request.data.get('incluir_logs', True))
        total_dfv = DFV.objects.count()
        total_logs = LogImportacaoDFV.objects.count() if incluir_logs else 0

        if total_dfv == 0 and (not incluir_logs or total_logs == 0):
            return Response({
                'success': True,
                'mensagem': 'A base DFV já está vazia.',
                'registros_removidos': 0,
                'logs_removidos': 0,
            })

        try:
            # TRUNCATE evita delete linha a linha (muito lento e caro em I/O).
            with connection.cursor() as cursor:
                cursor.execute(
                    'TRUNCATE TABLE {} RESTART IDENTITY'.format(
                        connection.ops.quote_name(DFV._meta.db_table)
                    )
                )
                if incluir_logs:
                    cursor.execute(
                        'TRUNCATE TABLE {} RESTART IDENTITY'.format(
                            connection.ops.quote_name(LogImportacaoDFV._meta.db_table)
                        )
                    )

            return Response({
                'success': True,
                'mensagem': (
                    f'Base DFV excluída com sucesso. '
                    f'{total_dfv:,} registros removidos'
                    + (f' e {total_logs:,} logs' if incluir_logs else '')
                    + '. Para reduzir o armazenamento faturado no provedor, '
                    'pode ser necessário um VACUUM FULL na tabela (operação de DBA).'
                ),
                'registros_removidos': total_dfv,
                'logs_removidos': total_logs if incluir_logs else 0,
            })
        except Exception as e:
            return Response({'error': f'Erro ao excluir base DFV: {str(e)}'}, status=500)

class LogsImportacaoDFVView(APIView):
    """Lista logs de importações DFV"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request):
        from .models import LogImportacaoDFV
        
        # Buscar últimos 20 logs
        if is_member(request.user, ['Admin', 'Diretoria']):
            logs = LogImportacaoDFV.objects.all().order_by('-iniciado_em')[:20]
        else:
            logs = LogImportacaoDFV.objects.filter(usuario=request.user).order_by('-iniciado_em')[:20]
        
        logs_data = []
        for log in logs:
            logs_data.append({
                'id': log.id,
                'nome_arquivo': log.nome_arquivo,
                'status': log.status,
                'iniciado_em': log.iniciado_em.strftime('%d/%m/%Y %H:%M:%S') if log.iniciado_em else None,
                'finalizado_em': log.finalizado_em.strftime('%d/%m/%Y %H:%M:%S') if log.finalizado_em else None,
                'duracao_segundos': log.duracao_segundos,
                'total_registros': log.total_registros,
                'total_processadas': log.total_processadas,
                'sucesso': log.sucesso,
                'erros': log.erros,
                'total_valor_importado': str(log.total_valor_importado) if log.total_valor_importado else '0.00',
                'mensagem': log.mensagem,
                'mensagem_erro': log.mensagem_erro,
                'usuario_nome': log.usuario.get_full_name() if log.usuario else 'Sistema',
            })
        
        return Response({
            'success': True,
            'logs': logs_data
        })

class ImportarChurnView(APIView):
    """Importa base de churn (cancelamentos) e faz crossover com ContratoM10 por O.S"""
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def _defaults_importacao_churn_row(self, row):
        """Mapeia colunas da planilha churn (inclui aliases TP_/DS_/CD_TR_VDD_ORIGINAL)."""
        from crm_app.churn_os_utils import valor_planilha_churn

        tipo = valor_planilha_churn(row, 'TP_RETIRADA', 'TIPO_RETIRADA')
        motivo = valor_planilha_churn(row, 'DS_MOTIVO_RETIRADA', 'MOTIVO_RETIRADA')
        submotivo = valor_planilha_churn(row, 'SUBMOTIVO_RETIRADA')
        cd_vdd = valor_planilha_churn(row, 'CD_TR_VDD_ORIGINAL', 'CD_TR_VDD')
        matricula = valor_planilha_churn(row, 'MATRICULA_VENDEDOR') or cd_vdd
        return {
            'uf': str(row.get('UF', ''))[:2] if pd.notna(row.get('UF')) else None,
            'produto': str(row.get('PRODUTO', '')) if pd.notna(row.get('PRODUTO')) else None,
            'matricula_vendedor': matricula,
            'cd_tr_vdd_original': cd_vdd or matricula,
            'gv': str(row.get('GV', '')) if pd.notna(row.get('GV')) else None,
            'sap_principal_fim': str(row.get('SAP_PRINCIPAL_FIM', '')) if pd.notna(row.get('SAP_PRINCIPAL_FIM')) else None,
            'gestao': str(row.get('GESTAO', '')) if pd.notna(row.get('GESTAO')) else None,
            'st_regional': str(row.get('ST_REGIONAL', '')) if pd.notna(row.get('ST_REGIONAL')) else None,
            'gc': str(row.get('GC', '')) if pd.notna(row.get('GC')) else None,
            'dt_gross': pd.to_datetime(row.get('DT_GROSS')).date() if pd.notna(row.get('DT_GROSS')) else None,
            'anomes_gross': _normalizar_anomes_gross(row.get('ANOMES_GROSS', '')),
            'dt_retirada': pd.to_datetime(row.get('DT_RETIRADA')).date() if pd.notna(row.get('DT_RETIRADA')) else None,
            'anomes_retirada': str(row.get('ANOMES_RETIRADA', '')) if pd.notna(row.get('ANOMES_RETIRADA')) else None,
            'grupo_unidade': str(row.get('GRUPO_UNIDADE', '')) if pd.notna(row.get('GRUPO_UNIDADE')) else None,
            'codigo_sap': str(row.get('CODIGO_SAP', '')) if pd.notna(row.get('CODIGO_SAP')) else None,
            'municipio': str(row.get('MUNICIPIO', '')) if pd.notna(row.get('MUNICIPIO')) else None,
            'tipo_retirada': tipo,
            'motivo_retirada': motivo,
            'submotivo_retirada': submotivo,
            'classificacao': str(row.get('CLASSIFICACAO', '')) if pd.notna(row.get('CLASSIFICACAO')) else None,
            'desc_apelido': str(row.get('DESC_APELIDO', '')) if pd.notna(row.get('DESC_APELIDO')) else None,
            'nr_velocidade': (
                str(row.get('NR_VELOCIDADE', '') or row.get('VELOCIDADE', ''))[:50]
                if pd.notna(row.get('NR_VELOCIDADE', row.get('VELOCIDADE')))
                else None
            ),
        }

    def post(self, request):
        from .models import ImportacaoChurn, ContratoM10, LogImportacaoChurn
        
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria']):
            return Response({'error': 'Sem permissão'}, status=403)

        arquivo = request.FILES.get('file')
        if not arquivo:
            return Response({'error': 'Arquivo não enviado'}, status=400)

        # Criar log de importação
        log = LogImportacaoChurn.objects.create(
            nome_arquivo=arquivo.name,
            tamanho_arquivo=getattr(arquivo, 'size', 0) or 0,
            usuario=request.user,
            status='PROCESSANDO'
        )
        inicio = timezone.now()

        try:
            if arquivo.name.endswith('.csv'):
                df = pd.read_csv(arquivo, dtype={'PEDIDO': str, 'NR_ORDEM': str, 'NUMERO_PEDIDO': str})
            elif arquivo.name.endswith('.xlsb'):
                try:
                    df = pd.read_excel(arquivo, engine='pyxlsb', dtype={'PEDIDO': str, 'NR_ORDEM': str, 'NUMERO_PEDIDO': str})
                except Exception as e:
                    log.status = 'ERRO'
                    log.mensagem_erro = (
                        'Formato .xlsb não suportado ou falha ao ler. '
                        'Use arquivo .xlsx ou .csv. Se precisar usar .xlsb, instale: pip install pyxlsb'
                    )
                    log.finalizado_em = timezone.now()
                    log.save()
                    return Response({
                        'error': log.mensagem_erro
                    }, status=400)
            else:
                df = pd.read_excel(arquivo, dtype={'PEDIDO': str, 'NR_ORDEM': str, 'NUMERO_PEDIDO': str})

            # Normalizar nomes das colunas (ex.: "ANOMES GROSS" -> "ANOMES_GROSS", "NR ORDEM" -> "NR_ORDEM")
            df.columns = df.columns.str.strip().str.upper().str.replace(' ', '_', regex=False)
            
            log.total_linhas = len(df)
            log.save()

            cancelados = 0
            criados_churn = 0
            atualizados_churn = 0
            reativados = 0
            nao_encontrados = 0
            erros = 0
            
            # Coletar todas as O.S que aparecem no CHURN
            ordens_no_churn = set()

            # GAP 4: Dicionário de ContratoM10 por várias formas da O.S. (como no FPD)
            contratos_churn_dict = {}
            for c in ContratoM10.objects.exclude(ordem_servico__isnull=True).exclude(ordem_servico=''):
                os_val = str(c.ordem_servico).strip()
                os_sem_zeros = os_val.lstrip('0') or '0'
                for key in [os_val, os_sem_zeros, os_val.zfill(8), f'OS-{os_val}', f'OS-{os_sem_zeros}', f'OS-{os_val.zfill(8)}']:
                    if key and key not in contratos_churn_dict:
                        contratos_churn_dict[key] = c

            for _, row in df.iterrows():
                try:
                    # Busca por O.S - pode vir como NR_ORDEM ou NUMERO_PEDIDO
                    # Prioridade: NR_ORDEM se existir, senão NUMERO_PEDIDO
                    nr_ordem_raw = row.get('NR_ORDEM', '')
                    if pd.isna(nr_ordem_raw) or str(nr_ordem_raw).strip() == '':
                        # Tentar NUMERO_PEDIDO como fallback
                        numero_pedido_raw = row.get('NUMERO_PEDIDO', '')
                        if pd.notna(numero_pedido_raw) and str(numero_pedido_raw).strip():
                            nr_ordem_raw = numero_pedido_raw
                        else:
                            continue  # Pula se não tiver nenhum dos dois
                    
                    nr_ordem = str(nr_ordem_raw).strip().zfill(8)  # Padronizar com 8 dígitos
                    nr_ordem_sem_zeros = nr_ordem.lstrip('0') or '0'
                    ordens_no_churn.add(nr_ordem)
                    ordens_no_churn.add(nr_ordem_sem_zeros)

                    # Salvar registro na ImportacaoChurn
                    try:
                        # Usar PEDIDO como principal, com fallback para NUMERO_PEDIDO
                        numero_pedido_raw = row.get('PEDIDO', '') or row.get('NUMERO_PEDIDO', '')
                        numero_pedido_val = str(numero_pedido_raw).strip() if pd.notna(numero_pedido_raw) and str(numero_pedido_raw).strip() else None
                        
                        # Se numero_pedido for None, usar nr_ordem como chave alternativa
                        # Mas como numero_pedido tem unique=True, não podemos usar None
                        # Vamos usar uma chave composta ou tratar de outra forma
                        if numero_pedido_val:
                            defaults_churn = self._defaults_importacao_churn_row(row)
                            defaults_churn['nr_ordem'] = nr_ordem
                            obj, created = ImportacaoChurn.objects.update_or_create(
                                numero_pedido=numero_pedido_val,
                                defaults=defaults_churn,
                            )
                            if created:
                                if not obj.data_importacao:
                                    obj.data_importacao = timezone.now()
                                    obj.save(update_fields=['data_importacao'])
                                criados_churn += 1
                            else:
                                atualizados_churn += 1
                        else:
                            # Se numero_pedido for None, usar nr_ordem como alternativa
                            # Buscar por nr_ordem se numero_pedido não estiver disponível
                            try:
                                obj_existente = ImportacaoChurn.objects.get(nr_ordem=nr_ordem)
                                for campo, valor in self._defaults_importacao_churn_row(row).items():
                                    setattr(obj_existente, campo, valor)
                                obj_existente.save()
                                atualizados_churn += 1
                            except ImportacaoChurn.DoesNotExist:
                                # Criar novo registro sem numero_pedido (permitido pelo modelo)
                                defaults_create = self._defaults_importacao_churn_row(row)
                                defaults_create['numero_pedido'] = None
                                defaults_create['nr_ordem'] = nr_ordem
                                defaults_create['data_importacao'] = timezone.now()
                                ImportacaoChurn.objects.create(**defaults_create)
                                criados_churn += 1
                    except Exception as e:
                        erros += 1
                        print(f"Erro ao salvar ImportacaoChurn: {e}")

                    # Atualizar status do contrato M10 para CANCELADO (GAP 4: match por várias formas de O.S.)
                    try:
                        contrato = None
                        for key in [nr_ordem, nr_ordem_sem_zeros, str(nr_ordem_raw).strip(), f'OS-{nr_ordem}', f'OS-{nr_ordem_sem_zeros}']:
                            if key and key in contratos_churn_dict:
                                contrato = contratos_churn_dict[key]
                                break
                        if contrato is None:
                            nao_encontrados += 1
                            # Salvar ImportacaoChurn já foi feito acima; segue para próxima linha
                            continue
                        
                        # Marca como cancelado (apareceu no CHURN)
                        if contrato.status_contrato != 'CANCELADO':
                            contrato.status_contrato = 'CANCELADO'
                            contrato.data_cancelamento = pd.to_datetime(row.get('DT_RETIRADA')).date() if pd.notna(row.get('DT_RETIRADA')) else timezone.localdate()
                            contrato.motivo_cancelamento = str(row.get('MOTIVO_RETIRADA', '')) if pd.notna(row.get('MOTIVO_RETIRADA')) else 'CHURN'
                            contrato.elegivel_bonus = False
                            contrato.save()
                            cancelados += 1
                        
                    except Exception:
                        nao_encontrados += 1
                
                except Exception as e:
                    erros += 1
                    continue

            # GAP 6: Reativar apenas contratos que foram cancelados POR CHURN e cuja O.S. não está na planilha atual
            contratos_reativar = ContratoM10.objects.filter(
                status_contrato='CANCELADO',
                motivo_cancelamento__icontains='CHURN',
            ).exclude(ordem_servico__in=ordens_no_churn)
            reativados = contratos_reativar.update(
                status_contrato='ATIVO', data_cancelamento=None, motivo_cancelamento=None
            )

            # Atualizar log
            fim = timezone.now()
            log.finalizado_em = fim
            log.duracao_segundos = int((fim - inicio).total_seconds())
            log.total_processadas = criados_churn + atualizados_churn
            log.total_erros = erros
            log.total_contratos_cancelados = cancelados
            log.total_contratos_reativados = reativados
            log.total_nao_encontrados = nao_encontrados
            log.status = 'PARCIAL' if (cancelados > 0 and nao_encontrados > 0) else 'SUCESSO'
            log.detalhes_json = {
                'ordens_unicas': len(ordens_no_churn),
                'cancelados': cancelados,
                'reativados': reativados,
                'nao_encontrados': nao_encontrados,
                'criados_churn': criados_churn,
                'atualizados_churn': atualizados_churn,
            }
            log.save()

            return Response({
                'message': f'Base CHURN processada! {cancelados} contratos cancelados, {reativados} contratos reativados, {criados_churn + atualizados_churn} registros processados.',
                'total_registros': log.total_linhas,
                'criados': criados_churn,  # Registros criados na ImportacaoChurn
                'atualizados': atualizados_churn,  # Registros atualizados na ImportacaoChurn
                'cancelados': cancelados,
                'reativados': reativados,
                'salvos_churn': criados_churn + atualizados_churn,
                'nao_encontrados': nao_encontrados,
                'log_id': log.id,
            })

        except Exception as e:
            import traceback
            traceback.print_exc()
            
            # Atualizar log com erro
            log.status = 'ERRO'
            log.mensagem_erro = str(e)
            log.finalizado_em = timezone.now()
            log.save()
            
            return Response({'error': f'Erro ao processar arquivo: {str(e)}'}, status=500)

class AtualizarFaturasView(APIView):
    """Atualiza múltiplas faturas de uma vez"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not is_member(request.user, ['Admin', 'BackOffice', 'Diretoria']):
            return Response({'error': 'Sem permissão'}, status=403)

        updates = request.data.get('updates', [])
        
        for update in updates:
            fatura_id = update.get('id')
            field = update.get('field')
            value = update.get('value')

            try:
                fatura = FaturaM10.objects.get(id=fatura_id)
                
                if field == 'status':
                    fatura.status = value
                elif field == 'valor':
                    fatura.valor = float(value) if value else 0
                elif field == 'data_vencimento':
                    fatura.data_vencimento = datetime.strptime(value, '%Y-%m-%d').date() if value else None
                elif field == 'data_pagamento':
                    fatura.data_pagamento = datetime.strptime(value, '%Y-%m-%d').date() if value else None
                elif field == 'numero_fatura_operadora':
                    fatura.numero_fatura_operadora = value

                fatura.save()
                
                # Recalcula elegibilidade do contrato
                fatura.contrato.calcular_elegibilidade()

            except FaturaM10.DoesNotExist:
                continue

        return Response({'message': 'Faturas atualizadas com sucesso!'})

class ExportarM10View(APIView):
    """Exporta dados para Excel"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        # Cria workbook
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Bônus M-10"

        # Cabeçalhos
        headers = ['O.S/PEDIDO', 'Nº Contrato', 'Cliente', 'Vendedor', 'Instalação', 'Plano', 'Status', 'Faturas Pagas', 'Elegível', 'Bônus']
        ws.append(headers)

        # Estilo cabeçalho
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
            cell.alignment = Alignment(horizontal="center")

        # Dados
        safra_param = request.GET.get('safra')
        contratos = (
            ContratoM10.objects.all()
            .select_related('vendedor')
            .annotate(
                total_faturas=Count('faturas', distinct=True),
                faturas_pagas=Count('faturas', filter=Q(faturas__status='PAGO'), distinct=True),
            )
        )
        contratos = filtrar_vendas_por_operadora(
            contratos,
            request.user,
            campo_plano='venda__plano',
        )
        if safra_param:
            data_inicio, data_fim = _safra_to_data_range(safra_param)
            if data_inicio is not None and data_fim is not None:
                contratos = contratos.filter(
                    data_instalacao__gte=data_inicio,
                    data_instalacao__lt=data_fim,
                )
        for c in contratos:
            total_faturas = c.total_faturas
            faturas_pagas = c.faturas_pagas
            if total_faturas == 0 and c.status_fatura_fpd and str(c.status_fatura_fpd).lower().startswith('paga'):
                total_faturas = 1
                faturas_pagas = 1
            elegivel = (
                c.status_contrato == 'ATIVO'
                and not c.teve_downgrade
                and (total_faturas or 0) > 0
                and faturas_pagas == total_faturas
            )
            bonus = 150 if elegivel else 0
            ws.append([
                c.numero_contrato,
                c.numero_contrato_definitivo or '-',
                c.cliente_nome,
                c.vendedor.username if c.vendedor else '-',
                c.data_instalacao.strftime('%d/%m/%Y'),
                c.plano_atual,
                c.get_status_contrato_display(),
                f"{faturas_pagas}/{total_faturas}",
                'Sim' if elegivel else 'Não',
                f"R$ {bonus:.2f}",
            ])

        # Ajusta largura das colunas
        for column in ws.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(cell.value)
                except:
                    pass
            adjusted_width = (max_length + 2)
            ws.column_dimensions[column_letter].width = adjusted_width


        # Retorna arquivo
        response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename=bonus_m10_{timezone.localtime().strftime("%Y%m%d")}.xlsx'
        wb.save(response)
        return response

class DadosFPDView(APIView):
    """Retorna dados FPD de um contrato por O.S (Ordem de Serviço)"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/dados-fpd/?os=NR_ORDEM"""
        nr_ordem = request.query_params.get('os')
        if not nr_ordem:
            return Response({'error': 'Parâmetro os (Ordem de Serviço) é obrigatório'}, status=400)
        
        try:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            contrato = filtrar_vendas_por_operadora(
                ContratoM10.objects.all(),
                request.user,
                campo_plano='venda__plano',
            ).get(ordem_servico=nr_ordem)
            
            # Busca registros de importação FPD para esta O.S
            from .models import ImportacaoFPD
            dados_fpd = ImportacaoFPD.objects.filter(nr_ordem=nr_ordem).order_by('-importada_em')
            
            # Dados do contrato
            resultado = {
                'contrato': {
                    'numero_contrato': contrato.numero_contrato,
                    'numero_contrato_definitivo': contrato.numero_contrato_definitivo,
                    'cliente_nome': contrato.cliente_nome,
                    'cpf_cliente': contrato.cpf_cliente,
                    'ordem_servico': contrato.ordem_servico,
                    'vendedor': contrato.vendedor.get_full_name() if contrato.vendedor else None,
                    'data_instalacao': contrato.data_instalacao.isoformat(),
                    'status_contrato': contrato.get_status_contrato_display(),
                },
                'importacoes_fpd': []
            }
            
            # Adiciona dados de cada importação FPD
            for imp in dados_fpd:
                resultado['importacoes_fpd'].append({
                    'id_contrato': imp.id_contrato,
                    'nr_fatura': imp.nr_fatura,
                    'dt_venc_orig': imp.dt_venc_orig.isoformat(),
                    'dt_pagamento': imp.dt_pagamento.isoformat() if imp.dt_pagamento else None,
                    'ds_status_fatura': imp.ds_status_fatura,
                    'vl_fatura': str(imp.vl_fatura),
                    'nr_dias_atraso': imp.nr_dias_atraso,
                    'importada_em': imp.importada_em.isoformat(),
                })
            
            # Dados das faturas M10 vinculadas
            resultado['faturas_m10'] = []
            for fatura in contrato.faturas.all():
                resultado['faturas_m10'].append({
                    'numero_fatura': fatura.numero_fatura,
                    'id_contrato_fpd': fatura.id_contrato_fpd,
                    'dt_pagamento_fpd': fatura.dt_pagamento_fpd.isoformat() if fatura.dt_pagamento_fpd else None,
                    'ds_status_fatura_fpd': fatura.ds_status_fatura_fpd,
                    'status': fatura.status,
                    'valor': str(fatura.valor),
                    'data_vencimento': fatura.data_vencimento.isoformat(),
                    'data_pagamento': fatura.data_pagamento.isoformat() if fatura.data_pagamento else None,
                    'data_importacao_fpd': fatura.data_importacao_fpd.isoformat() if fatura.data_importacao_fpd else None,
                })
            
            return Response(resultado)
            
        except ContratoM10.DoesNotExist:
            return Response({'error': f'Contrato com O.S {nr_ordem} não encontrado'}, status=404)

class BuscarOSFPDView(APIView):
    """Busca por O.S específica na ImportacaoFPD"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/buscar-os-fpd/?os=07309961"""
        nr_ordem = request.query_params.get('os', '').strip()
        
        if not nr_ordem:
            return Response({'error': 'Parâmetro os é obrigatório'}, status=400)
        
        from .models import ImportacaoFPD
        
        # Buscar registros com a O.S
        registros = ImportacaoFPD.objects.filter(nr_ordem__icontains=nr_ordem).order_by('-importada_em')
        
        dados = []
        valor_total = 0
        
        for imp in registros:
            valor_total += float(imp.vl_fatura or 0)
            dados.append({
                'id': imp.id,
                'nr_ordem': imp.nr_ordem,
                'nr_fatura': imp.nr_fatura,
                'dt_venc_orig': imp.dt_venc_orig.isoformat(),
                'dt_pagamento': imp.dt_pagamento.isoformat() if imp.dt_pagamento else None,
                'ds_status_fatura': imp.ds_status_fatura,
                'vl_fatura': str(imp.vl_fatura),
                'nr_dias_atraso': imp.nr_dias_atraso,
                'contrato_m10': f"{imp.contrato_m10.numero_contrato} - {imp.contrato_m10.cliente_nome}" if imp.contrato_m10 else None,
                'importada_em': imp.importada_em.isoformat(),
            })
        
        return Response({
            'total': len(dados),
            'valor_total': str(valor_total),
            'os': nr_ordem,
            'registros': dados,
        })

class BuscarOSChurnView(APIView):
    """Busca por O.S específica na ImportacaoChurn"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/buscar-os-churn/?os=05444203"""
        nr_ordem = request.query_params.get('os', '').strip()
        
        if not nr_ordem:
            return Response({'error': 'Parâmetro os é obrigatório'}, status=400)
        
        from .models import ImportacaoChurn, ContratoM10
        
        # Normalizar O.S para busca (tentar variações)
        os_variants = [nr_ordem]
        if nr_ordem.isdigit():
            os_variants.append(nr_ordem.zfill(8))
            os_variants.append(nr_ordem.lstrip('0') or '0')
        if '-' in nr_ordem:
            part = nr_ordem.split('-', 1)[1].strip()
            if part:
                os_variants.append(part)
                if part.isdigit():
                    os_variants.append(part.zfill(8))
        
        # Buscar registros com a O.S (qualquer variação)
        from django.db.models import Q
        q_filter = Q()
        for variant in os_variants:
            q_filter |= Q(nr_ordem=variant) | Q(numero_pedido=variant)
        
        registros = ImportacaoChurn.objects.filter(q_filter).order_by('-id')
        
        dados = []
        for imp in registros:
            # Buscar ContratoM10 relacionado
            contrato_m10 = None
            try:
                # Tentar encontrar por ordem_servico (com variações)
                for variant in os_variants:
                    c = ContratoM10.objects.filter(ordem_servico=variant).first()
                    if c:
                        contrato_m10 = {
                            'id': c.id,
                            'numero_contrato': c.numero_contrato,
                            'cliente_nome': c.cliente_nome,
                            'status_contrato': c.status_contrato,
                            'data_instalacao': c.data_instalacao.isoformat() if c.data_instalacao else None,
                            'safra': c.safra,
                        }
                        break
            except Exception:
                pass
            
            dados.append({
                'id': imp.id,
                'nr_ordem': imp.nr_ordem,
                'numero_pedido': imp.numero_pedido,
                'uf': imp.uf,
                'municipio': imp.municipio,
                'produto': imp.produto,
                'dt_gross': imp.dt_gross.isoformat() if imp.dt_gross else None,
                'anomes_gross': imp.anomes_gross,
                'dt_retirada': imp.dt_retirada.isoformat() if imp.dt_retirada else None,
                'anomes_retirada': imp.anomes_retirada,
                'tipo_retirada': imp.tipo_retirada,
                'motivo_retirada': imp.motivo_retirada,
                'submotivo_retirada': imp.submotivo_retirada,
                'classificacao': imp.classificacao,
                'contrato_m10': contrato_m10,
            })
        
        return Response({
            'total': len(dados),
            'os': nr_ordem,
            'variantes_tentadas': list(set(os_variants)),
            'registros': dados,
        })

class ListarImportacoesFPDView(APIView):
    """Lista todas as importações FPD com filtros"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/importacoes-fpd/?status=PAGO&mes=2025-01"""
        from .models import ImportacaoFPD
        
        queryset = ImportacaoFPD.objects.all()
        
        # Filtro por status
        status = request.query_params.get('status')
        if status:
            queryset = queryset.filter(ds_status_fatura__icontains=status)
        
        # Filtro por mês de vencimento
        mes = request.query_params.get('mes')
        if mes:
            try:
                data_inicio = datetime.strptime(mes, '%Y-%m')
                data_fim = (data_inicio.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
                queryset = queryset.filter(dt_venc_orig__range=[data_inicio, data_fim])
            except ValueError:
                return Response({'error': 'Formato de mês inválido (use YYYY-MM)'}, status=400)
        
        # Estatísticas
        total_faturas = queryset.count()
        total_valor = queryset.aggregate(Sum('vl_fatura'))['vl_fatura__sum'] or 0
        
        # Paginação
        page = int(request.query_params.get('page', 1))
        limit = int(request.query_params.get('limit', 100))
        start = (page - 1) * limit
        end = start + limit
        
        dados = []
        for imp in queryset.order_by('-importada_em')[start:end]:
            dados.append({
                'nr_ordem': imp.nr_ordem,
                'id_contrato': imp.id_contrato,
                'nr_fatura': imp.nr_fatura,
                'dt_venc_orig': imp.dt_venc_orig.isoformat(),
                'dt_pagamento': imp.dt_pagamento.isoformat() if imp.dt_pagamento else None,
                'ds_status_fatura': imp.ds_status_fatura,
                'vl_fatura': str(imp.vl_fatura),
                'nr_dias_atraso': imp.nr_dias_atraso,
                'contrato_m10': f"{imp.contrato_m10.numero_contrato} - {imp.contrato_m10.cliente_nome}" if imp.contrato_m10 else None,
                'importada_em': imp.importada_em.isoformat(),
            })
        
        return Response({
            'total': total_faturas,
            'total_valor': str(total_valor),
            'pagina': page,
            'limit': limit,
            'dados': dados,
        })

class ListarLogsImportacaoFPDView(APIView):
    """Lista logs de importação FPD para monitoramento e debug"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/logs-importacao-fpd/?status=ERRO&page=1"""
        from .models import LogImportacaoFPD
        from django.db.models import Sum, Count, Avg, Q
        
        queryset = LogImportacaoFPD.objects.select_related('usuario').all()
        
        # Filtros
        status = request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        usuario_id = request.query_params.get('usuario_id')
        if usuario_id:
            queryset = queryset.filter(usuario_id=usuario_id)
        
        data_inicio = request.query_params.get('data_inicio')
        if data_inicio:
            queryset = queryset.filter(iniciado_em__gte=data_inicio)
        
        data_fim = request.query_params.get('data_fim')
        if data_fim:
            queryset = queryset.filter(iniciado_em__lte=data_fim)
        
        # Paginação
        page = int(request.query_params.get('page', 1))
        limit = int(request.query_params.get('limit', 50))
        start = (page - 1) * limit
        end = start + limit
        
        total = queryset.count()
        logs = queryset.order_by('-iniciado_em')[start:end]
        
        # Estatísticas gerais
        try:
            stats_geral = LogImportacaoFPD.objects.aggregate(
                total_importacoes=Count('id'),
                total_linhas_processadas=Sum('total_linhas'),
                total_sucesso=Count('id', filter=Q(status='SUCESSO')),
                total_erro=Count('id', filter=Q(status='ERRO')),
                total_parcial=Count('id', filter=Q(status='PARCIAL')),
                media_duracao=Avg('duracao_segundos'),
                total_valor=Sum('total_valor_importado')
            )
            
            total_importacoes = stats_geral['total_importacoes'] or 0
            total_sucesso = stats_geral['total_sucesso'] or 0
            
            resultado = {
                'total': total,
                'page': page,
                'limit': limit,
                'total_pages': (total + limit - 1) // limit if limit > 0 else 1,
                'estatisticas_gerais': {
                    'total_importacoes': total_importacoes,
                    'total_linhas_processadas': int(stats_geral['total_linhas_processadas'] or 0),
                    'total_sucesso': total_sucesso,
                    'total_erro': stats_geral['total_erro'] or 0,
                    'total_parcial': stats_geral['total_parcial'] or 0,
                    'media_duracao_segundos': float(stats_geral['media_duracao'] or 0),
                    'total_valor_importado': str(stats_geral['total_valor'] or 0),
                    'taxa_sucesso': round((total_sucesso / total_importacoes * 100) if total_importacoes > 0 else 0, 2)
                },
                'logs': []
            }
        except Exception as e:
            # Em caso de erro, retornar estrutura vazia mas válida
            resultado = {
                'total': 0,
                'page': page,
                'limit': limit,
                'total_pages': 1,
                'estatisticas_gerais': {
                    'total_importacoes': 0,
                    'total_linhas_processadas': 0,
                    'total_sucesso': 0,
                    'total_erro': 0,
                    'total_parcial': 0,
                    'media_duracao_segundos': 0.0,
                    'total_valor_importado': '0',
                    'taxa_sucesso': 0.0
                },
                'logs': []
            }
        
        for log in logs:
            try:
                log_data = {
                    'id': log.id,
                    'nome_arquivo': log.nome_arquivo or '',
                    'tamanho_arquivo': log.tamanho_arquivo or 0,
                    'usuario': {
                        'id': log.usuario.id if log.usuario else None,
                        'username': log.usuario.username if log.usuario else 'Sistema',
                        'nome_completo': log.usuario.get_full_name() if log.usuario else 'Sistema',
                    },
                    'status': log.status or 'DESCONHECIDO',
                    'iniciado_em': log.iniciado_em.isoformat() if log.iniciado_em else None,
                    'finalizado_em': log.finalizado_em.isoformat() if log.finalizado_em else None,
                    'duracao_segundos': log.duracao_segundos or 0,
                    'total_linhas': log.total_linhas or 0,
                    'total_processadas': log.total_processadas or 0,
                    'total_erros': log.total_erros or 0,
                    'total_contratos_nao_encontrados': log.total_contratos_nao_encontrados or 0,
                    'total_valor_importado': str(log.total_valor_importado) if log.total_valor_importado else '0',
                    'mensagem_erro': log.mensagem_erro or None,
                    'exemplos_nao_encontrados': log.exemplos_nao_encontrados or None,
                }
                
                # Adicionar detalhes completos se requisitado
                if request.query_params.get('detalhes') == 'true':
                    log_data['detalhes_json'] = log.detalhes_json
                
                resultado['logs'].append(log_data)
            except Exception as e:
                # Se houver erro ao processar um log específico, pular para o próximo
                print(f"Erro ao processar log {log.id}: {str(e)}")
                continue
        
        return Response(resultado)

class ListarLogsImportacaoChurnView(APIView):
    """Lista logs de importação CHURN para monitoramento e debug"""
    permission_classes = [permissions.IsAuthenticated]
    
    def get(self, request, *args, **kwargs):
        """GET /api/bonus-m10/logs-importacao-churn/?status=ERRO&page=1"""
        from .models import LogImportacaoChurn
        from django.db.models import Sum, Count, Avg, Q
        
        queryset = LogImportacaoChurn.objects.select_related('usuario').all()
        
        # Filtros
        status = request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        usuario_id = request.query_params.get('usuario_id')
        if usuario_id:
            queryset = queryset.filter(usuario_id=usuario_id)
        
        data_inicio = request.query_params.get('data_inicio')
        if data_inicio:
            queryset = queryset.filter(iniciado_em__gte=data_inicio)
        
        data_fim = request.query_params.get('data_fim')
        if data_fim:
            queryset = queryset.filter(iniciado_em__lte=data_fim)
        
        # Paginação
        page = int(request.query_params.get('page', 1))
        limit = int(request.query_params.get('limit', 50))
        start = (page - 1) * limit
        end = start + limit
        
        total = queryset.count()
        logs = queryset.order_by('-iniciado_em')[start:end]
        
        # Estatísticas gerais
        try:
            stats_geral = LogImportacaoChurn.objects.aggregate(
                total_importacoes=Count('id'),
                total_linhas_processadas=Sum('total_linhas'),
                total_sucesso=Count('id', filter=Q(status='SUCESSO')),
                total_erro=Count('id', filter=Q(status='ERRO')),
                total_parcial=Count('id', filter=Q(status='PARCIAL')),
                media_duracao=Avg('duracao_segundos'),
                total_cancelados=Sum('total_contratos_cancelados'),
                total_reativados=Sum('total_contratos_reativados')
            )
            
            total_importacoes = stats_geral['total_importacoes'] or 0
            total_sucesso = stats_geral['total_sucesso'] or 0
            
            resultado = {
                'total': total,
                'page': page,
                'limit': limit,
                'total_pages': (total + limit - 1) // limit if limit > 0 else 1,
                'estatisticas_gerais': {
                    'total_importacoes': total_importacoes,
                    'total_linhas_processadas': int(stats_geral['total_linhas_processadas'] or 0),
                    'total_sucesso': total_sucesso,
                    'total_erro': stats_geral['total_erro'] or 0,
                    'total_parcial': stats_geral['total_parcial'] or 0,
                    'media_duracao_segundos': float(stats_geral['media_duracao'] or 0),
                    'total_cancelados': int(stats_geral['total_cancelados'] or 0),
                    'total_reativados': int(stats_geral['total_reativados'] or 0),
                    'taxa_sucesso': round((total_sucesso / total_importacoes * 100) if total_importacoes > 0 else 0, 2)
                },
                'logs': []
            }
        except Exception as e:
            # Em caso de erro, retornar estrutura vazia mas válida
            resultado = {
                'total': 0,
                'page': page,
                'limit': limit,
                'total_pages': 1,
                'estatisticas_gerais': {
                    'total_importacoes': 0,
                    'total_linhas_processadas': 0,
                    'total_sucesso': 0,
                    'total_erro': 0,
                    'total_parcial': 0,
                    'media_duracao_segundos': 0.0,
                    'total_cancelados': 0,
                    'total_reativados': 0,
                    'taxa_sucesso': 0.0
                },
                'logs': []
            }
        
        for log in logs:
            try:
                log_data = {
                    'id': log.id,
                    'nome_arquivo': log.nome_arquivo or '',
                    'tamanho_arquivo': log.tamanho_arquivo or 0,
                    'usuario': {
                        'id': log.usuario.id if log.usuario else None,
                        'username': log.usuario.username if log.usuario else 'Sistema',
                        'nome_completo': log.usuario.get_full_name() if log.usuario else 'Sistema',
                    },
                    'status': log.status or 'DESCONHECIDO',
                    'iniciado_em': log.iniciado_em.isoformat() if log.iniciado_em else None,
                    'finalizado_em': log.finalizado_em.isoformat() if log.finalizado_em else None,
                    'duracao_segundos': log.duracao_segundos or 0,
                    'total_linhas': log.total_linhas or 0,
                    'total_processadas': log.total_processadas or 0,
                    'total_erros': log.total_erros or 0,
                    'total_contratos_cancelados': log.total_contratos_cancelados or 0,
                    'total_contratos_reativados': log.total_contratos_reativados or 0,
                    'total_nao_encontrados': log.total_nao_encontrados or 0,
                    'mensagem_erro': log.mensagem_erro or None,
                }
                
                # Adicionar detalhes completos se requisitado
                if request.query_params.get('detalhes') == 'true':
                    log_data['detalhes_json'] = log.detalhes_json
                
                resultado['logs'].append(log_data)
            except Exception as e:
                # Se houver erro ao processar um log específico, pular para o próximo
                print(f"Erro ao processar log {log.id}: {str(e)}")
                continue
        
        return Response(resultado)

class FaturaM10ListView(generics.ListCreateAPIView):
    """Lista e cria faturas de um contrato específico"""
    serializer_class = FaturaM10Serializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)
    
    def create(self, request, *args, **kwargs):
        """Override create para usar update_or_create e evitar erro de duplicação"""
        contrato_id = request.data.get('contrato')
        numero_fatura = request.data.get('numero_fatura')
        
        if not contrato_id or not numero_fatura:
            return Response({'error': 'contrato e numero_fatura são obrigatórios'}, status=400)
        
        try:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            contrato = filtrar_vendas_por_operadora(
                ContratoM10.objects.all(),
                request.user,
                campo_plano='venda__plano',
            ).get(id=contrato_id)
        except ContratoM10.DoesNotExist:
            return Response({'error': 'Contrato não encontrado'}, status=404)
        
        # Remove campos que não devem ser passados para update_or_create
        dados_fatura = {k: v for k, v in request.data.items() if k not in ['contrato', 'numero_fatura']}
        dados_fatura['contrato'] = contrato
        
        # Usa update_or_create para evitar duplicação
        fatura, created = FaturaM10.objects.update_or_create(
            contrato=contrato,
            numero_fatura=numero_fatura,
            defaults=dados_fatura
        )
        
        serializer = self.get_serializer(fatura)
        status_code = 201 if created else 200
        return Response(serializer.data, status=status_code)

    def _sincronizar_primeira_fatura_com_fpd(self, contrato_id: int):
        """Garante que a fatura 1 reflita os dados importados do FPD (prioridade)."""
        try:
            contrato = ContratoM10.objects.get(id=contrato_id)
        except ContratoM10.DoesNotExist:
            return

        tem_fpd = any([
            contrato.data_vencimento_fpd,
            contrato.status_fatura_fpd,
            contrato.valor_fatura_fpd,
            contrato.data_pagamento_fpd,
        ])
        if not tem_fpd:
            return

        status_fpd = (contrato.status_fatura_fpd or '').upper()
        if 'PAGA' in status_fpd:
            status_m10 = 'PAGO'
        elif 'AGUARDANDO' in status_fpd:
            status_m10 = 'AGUARDANDO'
        elif 'ATRASAD' in status_fpd or 'VENCID' in status_fpd:
            status_m10 = 'ATRASADO'
        else:
            status_m10 = 'NAO_PAGO'

        defaults = {
            'valor': contrato.valor_fatura_fpd or 0,
            'data_vencimento': contrato.data_vencimento_fpd or timezone.localdate(),
            'data_pagamento': contrato.data_pagamento_fpd,
            'status': status_m10,
        }
        fatura, _ = FaturaM10.objects.get_or_create(
            contrato=contrato,
            numero_fatura=1,
            defaults=defaults,
        )

        alterado = False
        if contrato.valor_fatura_fpd and fatura.valor != contrato.valor_fatura_fpd:
            fatura.valor = contrato.valor_fatura_fpd
            alterado = True
        if contrato.data_vencimento_fpd and fatura.data_vencimento != contrato.data_vencimento_fpd:
            fatura.data_vencimento = contrato.data_vencimento_fpd
            alterado = True
        if contrato.data_pagamento_fpd and fatura.data_pagamento != contrato.data_pagamento_fpd:
            fatura.data_pagamento = contrato.data_pagamento_fpd
            alterado = True
        if fatura.status != status_m10:
            fatura.status = status_m10
            alterado = True
        if alterado:
            fatura.save(update_fields=['valor', 'data_vencimento', 'data_pagamento', 'status', 'atualizado_em'])
    
    def get_queryset(self):
        contrato_id = self.request.query_params.get('contrato_id')
        if contrato_id:
            from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

            contrato_permitido = filtrar_vendas_por_operadora(
                ContratoM10.objects.filter(id=contrato_id),
                self.request.user,
                campo_plano='venda__plano',
            ).exists()
            if not contrato_permitido:
                return FaturaM10.objects.none()
            self._sincronizar_primeira_fatura_com_fpd(contrato_id)
            return FaturaM10.objects.filter(contrato_id=contrato_id).order_by('numero_fatura')
        return FaturaM10.objects.none()
    
    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

class FaturaM10DetailView(generics.RetrieveUpdateAPIView):
    """Detalhes e atualização de uma fatura específica (suporta link ou upload de PDF)"""
    queryset = FaturaM10.objects.all()
    serializer_class = FaturaM10Serializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    def get_queryset(self):
        from crm_app.services.escopo_operadora import filtrar_vendas_por_operadora

        return filtrar_vendas_por_operadora(
            FaturaM10.objects.select_related('contrato__venda__plano'),
            self.request.user,
            campo_plano='contrato__venda__plano',
        )
    
    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

class BuscarFaturaNioView(APIView):
    """Busca automática de fatura no site da Nio Internet"""
    permission_classes = [permissions.IsAuthenticated]
    
    def post(self, request):
        """
        Busca fatura automaticamente e retorna os dados
        
        Body: {
            "cpf": "12345678900",
            "contrato_id": 123,
            "numero_fatura": 1,
            "salvar": false  # Se true, salva automaticamente
        }
        """
        from datetime import date
        
        cpf = request.data.get('cpf')
        contrato_id = request.data.get('contrato_id')
        numero_fatura = request.data.get('numero_fatura')
        salvar = request.data.get('salvar', False)

        from crm_app.services.escopo_operadora import (
            filtrar_vendas_por_operadora,
            usuario_pode_acessar_operadora,
        )

        contratos_permitidos = filtrar_vendas_por_operadora(
            ContratoM10.objects.all(),
            request.user,
            campo_plano='venda__plano',
        )
        if contrato_id:
            try:
                contrato = contratos_permitidos.get(id=contrato_id)
            except ContratoM10.DoesNotExist:
                return Response({'error': 'Contrato não encontrado'}, status=404)
        else:
            nio_id = Operadora.objects.filter(
                nome__iexact='NIO',
                ativo=True,
            ).values_list('id', flat=True).first()
            if not usuario_pode_acessar_operadora(request.user, nio_id):
                return Response(
                    {'error': 'Você não possui acesso à operadora NIO.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
        
        if not cpf:
            return Response({'error': 'CPF não informado'}, status=400)
        
        # Verificar se a fatura já está disponível
        if contrato_id and numero_fatura:
            try:
                contrato = contratos_permitidos.get(id=contrato_id)
                fatura = FaturaM10.objects.filter(
                    contrato=contrato,
                    numero_fatura=numero_fatura
                ).first()
                
                if fatura and fatura.data_disponibilidade:
                    hoje = timezone.localdate()
                    if fatura.data_disponibilidade > hoje:
                        dias_faltam = (fatura.data_disponibilidade - hoje).days
                        return Response({
                            'error': f'Fatura ainda não disponível. Estará disponível em {dias_faltam} dia(s), a partir de {fatura.data_disponibilidade.strftime("%d/%m/%Y")}.',
                            'data_disponibilidade': fatura.data_disponibilidade,
                            'disponivel': False
                        }, status=400)
            except ContratoM10.DoesNotExist:
                return Response({'error': 'Contrato não encontrado'}, status=404)
        
        try:
            # Plano A = mesma consulta do WhatsApp: API Nio (consultar_dividas_nio). Sem Playwright.
            import re
            import requests
            from crm_app.nio_api import consultar_dividas_nio, get_invoice_pdf_url

            cpf_limpo = re.sub(r'\D', '', str(cpf))
            if not cpf_limpo or len(cpf_limpo) < 11:
                return Response({'error': 'CPF inválido'}, status=400)

            api_result = consultar_dividas_nio(cpf_limpo, offset=0, limit=50, headless=True)
            invoices = api_result.get('invoices') or []

            if not invoices:
                return Response({
                    'success': True,
                    'sem_dividas': True,
                    'mensagem': 'CPF sem dívidas no momento.'
                }, status=200)

            # Data de vencimento esperada: só preenchemos fatura que corresponda a esta data (evita pegar fatura errada)
            data_vencimento_esperada = None
            if contrato_id and numero_fatura:
                try:
                    contrato = contratos_permitidos.get(id=contrato_id)
                    fatura = FaturaM10.objects.filter(
                        contrato=contrato,
                        numero_fatura=numero_fatura
                    ).first()
                    if fatura and fatura.data_vencimento:
                        data_vencimento_esperada = fatura.data_vencimento
                    else:
                        data_vencimento_esperada = contrato.calcular_vencimento_fatura_n(numero_fatura)
                except ContratoM10.DoesNotExist:
                    return Response({'error': 'Contrato não encontrado'}, status=404)
            # Aceitar também do body (valor do formulário quando o usuário alterou a data)
            data_vencimento_form = request.data.get('data_vencimento_esperada')
            if data_vencimento_form:
                try:
                    from datetime import datetime as dt
                    if isinstance(data_vencimento_form, str) and len(data_vencimento_form) >= 10:
                        data_vencimento_esperada = dt.strptime(data_vencimento_form[:10], '%Y-%m-%d').date()
                except Exception:
                    pass

            def _parse_due(inv):
                due = inv.get('due_date_raw') or inv.get('data_vencimento')
                if not due:
                    return None
                if hasattr(due, 'strftime'):
                    return due
                if isinstance(due, str) and len(due) >= 8:
                    try:
                        from datetime import datetime as dt
                        s = due[:10].replace('/', '-')
                        if '-' in s:
                            return dt.strptime(s, '%Y-%m-%d').date()
                        if due[:8].isdigit():
                            return dt.strptime(due[:8], '%Y%m%d').date()
                    except Exception:
                        pass
                return None

            # Matching por data de vencimento: só aceitar fatura Nio cujo vencimento coincida com o esperado (±3 dias)
            TOLERANCIA_DIAS = 3
            inv = None
            data_vencimento = None
            if data_vencimento_esperada:
                melhor_diff = TOLERANCIA_DIAS + 1
                for i in invoices:
                    dv = _parse_due(i)
                    if not dv:
                        continue
                    diff = abs((dv - data_vencimento_esperada).days)
                    if diff <= TOLERANCIA_DIAS and diff < melhor_diff:
                        melhor_diff = diff
                        inv = i
                        data_vencimento = dv
                if inv is None:
                    datas_nio = []
                    for i in invoices:
                        dv = _parse_due(i)
                        if dv:
                            datas_nio.append(dv.strftime('%d/%m/%Y'))
                    return Response({
                        'error': (
                            f'Nenhuma fatura na Nio com vencimento em {data_vencimento_esperada.strftime("%d/%m/%Y")} (±{TOLERANCIA_DIAS} dias). '
                            f'Faturas encontradas na Nio: {", ".join(datas_nio[:10]) or "sem data"}. '
                            'Confira a data de vencimento no formulário ou se a fatura já está disponível na Nio.'
                        ),
                        'data_vencimento_esperada': data_vencimento_esperada.strftime('%Y-%m-%d'),
                        'datas_nio': datas_nio[:10],
                    }, status=400)
            else:
                # Sem data esperada (ex.: contrato não informado): usar primeira fatura e avisar
                inv = invoices[0]
                data_vencimento = _parse_due(inv)

            valor = inv.get('amount')
            codigo_pix = inv.get('pix') or inv.get('codigo_pix')
            codigo_barras = inv.get('barcode') or inv.get('codigo_barras')
            pdf_url = None
            if api_result.get('token') and api_result.get('api_base') and api_result.get('session_id'):
                sess = requests.Session()
                pdf_url = get_invoice_pdf_url(
                    api_result['api_base'],
                    api_result['token'],
                    api_result['session_id'],
                    inv.get('debt_id', ''),
                    str(inv.get('invoice_id', '')),
                    cpf_limpo,
                    inv.get('reference_month', '') or '',
                    sess,
                )

            dados = {
                'valor': valor,
                'codigo_pix': codigo_pix,
                'codigo_barras': codigo_barras,
                'data_vencimento': data_vencimento,
                'pdf_url': pdf_url,
            }

            if not any([dados.get('valor'), dados.get('codigo_pix'), dados.get('codigo_barras')]):
                return Response({
                    'error': 'Fatura encontrada mas sem dados disponíveis. Preencha manualmente.'
                }, status=404)
            
            # Se deve salvar automaticamente
            if salvar and contrato_id and numero_fatura:
                try:
                    contrato = contratos_permitidos.get(id=contrato_id)
                    fatura, created = FaturaM10.objects.get_or_create(
                        contrato=contrato,
                        numero_fatura=numero_fatura,
                        defaults={
                            'valor': dados['valor'] or 0,
                            'data_vencimento': dados['data_vencimento'] or timezone.localdate(),
                            'status': 'NAO_PAGO'
                        }
                    )
                    
                    # Atualiza campos
                    if dados['valor']:
                        fatura.valor = dados['valor']
                    if dados['data_vencimento']:
                        fatura.data_vencimento = dados['data_vencimento']
                    if dados['codigo_pix']:
                        fatura.codigo_pix = dados['codigo_pix']
                    if dados['codigo_barras']:
                        fatura.codigo_barras = dados['codigo_barras']
                    if dados['pdf_url']:
                        fatura.pdf_url = dados['pdf_url']
                    
                    fatura.save()
                    
                    return Response({
                        'success': True,
                        'message': '✅ Fatura preenchida automaticamente!',
                        'dados': {
                            'valor': float(fatura.valor),
                            'data_vencimento': fatura.data_vencimento.strftime('%Y-%m-%d'),
                            'codigo_pix': fatura.codigo_pix,
                            'codigo_barras': fatura.codigo_barras,
                            'tem_pdf': bool(fatura.pdf_url or fatura.arquivo_pdf),
                            'pdf_url': fatura.pdf_url,
                        }
                    })
                    
                except ContratoM10.DoesNotExist:
                    return Response({'error': 'Contrato não encontrado'}, status=404)
                except Exception as e:
                    return Response({'error': f'Erro ao salvar: {str(e)}'}, status=500)
            
            # Retorna apenas os dados sem salvar
            return Response({
                'success': True,
                'dados': dados
            })
            
        except Exception as e:
            import logging
            logging.getLogger(__name__).exception('BuscarFaturaNioView: erro ao buscar fatura (API Nio)')
            return Response({
                'error': f'Não foi possível buscar a fatura. Verifique o CPF ou tente novamente.'
            }, status=500)

def _run_buscar_faturas_safra_background(historico_id, param, numero_fatura_filtro):
    """
    Executa a busca de faturas da safra em background (thread).
    Atualiza HistoricoBuscaFatura ao final para não bloquear a requisição HTTP.
    """
    import re
    import requests
    from datetime import date, datetime as dt
    from django.utils import timezone
    from django.db.models import Q
    from crm_app.nio_api import consultar_dividas_nio, get_invoice_pdf_url
    from crm_app.models import HistoricoBuscaFatura

    def _api_to_faturas_nio(api_result, cpf_limpo, incluir_pdf=False):
        invoices = api_result.get('invoices') or []
        out = []
        sess = requests.Session() if incluir_pdf else None
        for inv in invoices:
            due = inv.get('due_date_raw') or inv.get('data_vencimento')
            data_vencimento = None
            if due:
                if hasattr(due, 'strftime'):
                    data_vencimento = due
                elif isinstance(due, str) and len(due) >= 8:
                    try:
                        s = due[:10].replace('/', '-')
                        if '-' in s:
                            data_vencimento = dt.strptime(s, '%Y-%m-%d').date()
                        elif due[:8].isdigit():
                            data_vencimento = dt.strptime(due[:8], '%Y%m%d').date()
                    except Exception:
                        pass
            valor = inv.get('amount')
            codigo_pix = inv.get('pix') or inv.get('codigo_pix')
            codigo_barras = inv.get('barcode') or inv.get('codigo_barras')
            pdf_url = None
            if incluir_pdf and api_result.get('token') and api_result.get('api_base') and api_result.get('session_id') and sess:
                pdf_url = get_invoice_pdf_url(
                    api_result['api_base'], api_result['token'], api_result['session_id'],
                    inv.get('debt_id', ''), str(inv.get('invoice_id', '')), cpf_limpo,
                    inv.get('reference_month', '') or '', sess)
            out.append({
                'data_vencimento': data_vencimento,
                'valor': valor,
                'codigo_pix': codigo_pix,
                'codigo_barras': codigo_barras,
                'pdf_url': pdf_url,
            })
        return out

    inicio = timezone.now()
    try:
        historico = HistoricoBuscaFatura.objects.get(id=historico_id)
        data_inicio, data_fim = _safra_to_data_range(param)
        if data_inicio is None or data_fim is None:
            historico.status = 'ERRO'
            historico.mensagem = 'Safra inválida'
            historico.termino_em = timezone.now()
            historico.save()
            return
        contratos = list(ContratoM10.objects.filter(
            data_instalacao__gte=data_inicio,
            data_instalacao__lt=data_fim,
            status_contrato='ATIVO'
        ))
        hoje = timezone.localdate()
        resultados = {
            'total_contratos': len(contratos),
            'processados': 0,
            'sucesso': 0,
            'erros': 0,
            'nao_disponiveis': 0,
            'sem_cpf': 0,
            'detalhes': []
        }
        total_contratos = len(contratos)

        def _persistir_progresso(contratos_feitos: int, ultimo: str = '') -> None:
            """Atualiza HistoricoBuscaFatura durante a execução (poll da UI)."""
            try:
                historico.refresh_from_db(fields=['status'])
                if historico.status != 'EM_ANDAMENTO':
                    return
                historico.total_faturas = resultados['processados']
                historico.faturas_sucesso = resultados['sucesso']
                historico.faturas_erro = resultados['erros']
                historico.mensagem = (
                    f"Processando {contratos_feitos}/{total_contratos} contratos"
                    + (f" · {ultimo}" if ultimo else "")
                )
                historico.logs = {
                    'progresso': {
                        'contratos_feitos': contratos_feitos,
                        'contratos_total': total_contratos,
                        'ultimo_contrato': ultimo,
                        'processados': resultados['processados'],
                        'sucesso': resultados['sucesso'],
                        'erros': resultados['erros'],
                    },
                    'detalhes': resultados['detalhes'][-80:],
                }
                historico.save(update_fields=[
                    'total_faturas', 'faturas_sucesso', 'faturas_erro',
                    'mensagem', 'logs',
                ])
            except Exception:
                pass

        for idx, contrato in enumerate(contratos, start=1):
            try:
                if not contrato.cpf_cliente:
                    resultados['sem_cpf'] += 1
                    resultados['detalhes'].append({
                        'contrato': contrato.numero_contrato,
                        'status': 'sem_cpf',
                        'mensagem': 'CPF não cadastrado'
                    })
                    continue
                
                # Busca faturas disponíveis
                from django.db.models import Q
                
                if numero_fatura_filtro:
                    # Busca apenas a fatura especificada
                    fatura = FaturaM10.objects.filter(
                        contrato=contrato,
                        numero_fatura=numero_fatura_filtro
                    ).first()
                    faturas_disponiveis = [fatura] if fatura else []
                else:
                    # Busca apenas faturas não pagas E que já estão disponíveis
                    faturas_disponiveis = FaturaM10.objects.filter(
                        contrato=contrato,
                        status__in=['NAO_PAGO', 'ATRASADO', 'AGUARDANDO']
                    ).filter(
                        Q(data_disponibilidade__isnull=True) | Q(data_disponibilidade__lte=hoje)
                    ).order_by('numero_fatura')
                
                if not faturas_disponiveis:
                    continue
                
                # Busca faturas no Nio via API (mesma do WhatsApp). Matching por vencimento.
                try:
                    cpf_limpo = re.sub(r'\D', '', str(contrato.cpf_cliente))
                    if not cpf_limpo or len(cpf_limpo) < 11:
                        resultados['erros'] += 1
                        resultados['detalhes'].append({
                            'contrato': contrato.numero_contrato,
                            'status': 'cpf_invalido',
                            'mensagem': 'CPF inválido'
                        })
                        continue
                    api_result = consultar_dividas_nio(cpf_limpo, offset=0, limit=50, headless=True)
                    if api_result.get('erro_400'):
                        resultados['erros'] += 1
                        msg = api_result.get('detail') or 'CPF não encontrado ou inválido na base Nio (API 400)'
                        if isinstance(msg, dict):
                            msg = msg.get('message') or msg.get('detail') or str(msg)[:150]
                        resultados['detalhes'].append({
                            'contrato': contrato.numero_contrato,
                            'status': 'erro_400_nio',
                            'mensagem': msg[:200] if isinstance(msg, str) else str(msg)[:200]
                        })
                        continue
                    # PDF desativado na safra: API Nio /invoices/.../download e /pdf retornam 500.
                    # Valor, PIX e código de barras seguem sendo atualizados.
                    faturas_nio = _api_to_faturas_nio(api_result, cpf_limpo, incluir_pdf=False)

                    if not faturas_nio:
                        resultados['detalhes'].append({
                            'contrato': contrato.numero_contrato,
                            'status': 'sem_dividas_nio',
                            'mensagem': 'CPF sem dívidas no Nio no momento'
                        })
                        continue
                    
                    # Faz matching por data de vencimento (com tolerância de ±3 dias)
                    for fatura in faturas_disponiveis:
                        resultados['processados'] += 1
                        match_encontrado = False
                        
                        for fatura_nio in faturas_nio:
                            if not fatura_nio.get('data_vencimento'):
                                continue
                            
                            # Compara datas com tolerância de 3 dias
                            diff_dias = abs((fatura.data_vencimento - fatura_nio['data_vencimento']).days)
                            
                            if diff_dias <= 3:  # Match encontrado!
                                match_encontrado = True
                                
                                # Atualiza a fatura com os dados do Nio
                                alteracoes = []
                                if fatura_nio.get('valor') and fatura.valor != fatura_nio['valor']:
                                    fatura.valor = fatura_nio['valor']
                                    alteracoes.append('valor')
                                
                                if fatura_nio.get('data_vencimento') and fatura.data_vencimento != fatura_nio['data_vencimento']:
                                    fatura.data_vencimento = fatura_nio['data_vencimento']
                                    alteracoes.append('vencimento')
                                
                                if fatura_nio.get('codigo_pix') and fatura.codigo_pix != fatura_nio['codigo_pix']:
                                    fatura.codigo_pix = fatura_nio['codigo_pix']
                                    alteracoes.append('pix')
                                
                                if fatura_nio.get('codigo_barras') and fatura.codigo_barras != fatura_nio['codigo_barras']:
                                    fatura.codigo_barras = fatura_nio['codigo_barras']
                                    alteracoes.append('barcode')
                                
                                if fatura_nio.get('pdf_url') and fatura.pdf_url != fatura_nio['pdf_url']:
                                    fatura.pdf_url = fatura_nio['pdf_url']
                                    alteracoes.append('pdf_url')
                                
                                if alteracoes:
                                    fatura.save()
                                    resultados['sucesso'] += 1
                                    resultados['detalhes'].append({
                                        'contrato': contrato.numero_contrato,
                                        'fatura': fatura.numero_fatura,
                                        'status': 'atualizado',
                                        'mensagem': f'Match por vencimento (diff: {diff_dias} dia(s))',
                                        'alteracoes': alteracoes,
                                        'vencimento_crm': fatura.data_vencimento.strftime('%d/%m/%Y'),
                                        'vencimento_nio': fatura_nio['data_vencimento'].strftime('%d/%m/%Y')
                                    })
                                else:
                                    resultados['detalhes'].append({
                                        'contrato': contrato.numero_contrato,
                                        'fatura': fatura.numero_fatura,
                                        'status': 'sem_alteracao',
                                        'mensagem': 'Match encontrado mas dados já estão atualizados'
                                    })
                                
                                # Remove fatura_nio da lista para não fazer match duplicado
                                faturas_nio.remove(fatura_nio)
                                break
                        
                        if not match_encontrado:
                            resultados['detalhes'].append({
                                'contrato': contrato.numero_contrato,
                                'fatura': fatura.numero_fatura,
                                'status': 'sem_match',
                                'mensagem': f'Fatura vencimento {fatura.data_vencimento.strftime("%d/%m/%Y")} não encontrada no Nio',
                                'vencimento_crm': fatura.data_vencimento.strftime('%d/%m/%Y')
                            })
                    
                except Exception as e:
                    resultados['erros'] += 1
                    resultados['detalhes'].append({
                        'contrato': contrato.numero_contrato,
                        'status': 'erro',
                        'mensagem': str(e)
                    })
            finally:
                if idx == 1 or idx % 3 == 0 or idx == total_contratos:
                    _persistir_progresso(idx, ultimo=str(contrato.numero_contrato or ''))

        # Atualiza histórico ao concluir
        termino = timezone.now()
        historico.termino_em = termino
        historico.duracao_segundos = (termino - inicio).total_seconds()
        historico.total_faturas = resultados['processados']
        historico.faturas_sucesso = resultados['sucesso']
        historico.faturas_erro = resultados['erros']
        historico.faturas_nao_disponiveis = resultados.get('nao_disponiveis', 0)
        historico.status = 'CONCLUIDA'
        historico.mensagem = (
            f"Processados {resultados['processados']}, "
            f"sucesso: {resultados['sucesso']}, erros: {resultados['erros']}"
        )
        historico.logs = {
            'progresso': {
                'contratos_feitos': total_contratos,
                'contratos_total': total_contratos,
                'ultimo_contrato': '',
                'processados': resultados['processados'],
                'sucesso': resultados['sucesso'],
                'erros': resultados['erros'],
            },
            'detalhes': resultados['detalhes'][:200],
        }
        historico.save()
    except Exception as e:
        try:
            historico = HistoricoBuscaFatura.objects.get(id=historico_id)
            historico.status = 'ERRO'
            historico.mensagem = str(e)[:500]
            historico.termino_em = timezone.now()
            historico.save()
        except Exception:
            pass

class BuscarFaturasSafraView(APIView):
    """Busca automática de todas as faturas disponíveis de uma safra (em background)."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        """
        Inicia busca de faturas em segundo plano. Retorna imediatamente com log_id.
        Body: { "safra": "2025-12" | "safra_id": 1, "numero_fatura": 1 opcional }
        """
        import threading
        from crm_app.models import HistoricoBuscaFatura
        safra_str = request.data.get('safra')
        safra_id = request.data.get('safra_id')
        numero_fatura_filtro = request.data.get('numero_fatura')
        if not safra_str and not safra_id:
            return Response({'error': 'Informe a safra (YYYY-MM) ou safra_id'}, status=400)
        param = safra_id or safra_str
        try:
            data_inicio, data_fim = _safra_to_data_range(param)
            if data_inicio is None or data_fim is None:
                return Response({'error': 'Safra inválida. Use safra_id ou safra (YYYY-MM).'}, status=400)
            contratos = ContratoM10.objects.filter(
                data_instalacao__gte=data_inicio,
                data_instalacao__lt=data_fim,
                status_contrato='ATIVO'
            )
            if not contratos.exists():
                return Response({'error': 'Nenhum contrato encontrado para esta safra'}, status=404)
            safra_display = f"{data_inicio.year}-{data_inicio.month:02d}" if data_inicio else str(param)
            historico = HistoricoBuscaFatura.objects.create(
                tipo_busca='SAFRA',
                safra=safra_display,
                usuario=request.user if getattr(request.user, 'is_authenticated', False) else None,
                status='EM_ANDAMENTO',
                total_contratos=contratos.count(),
                mensagem=f'Iniciando busca safra {safra_display}…',
                logs={
                    'progresso': {
                        'contratos_feitos': 0,
                        'contratos_total': contratos.count(),
                        'ultimo_contrato': '',
                    },
                    'detalhes': [],
                },
            )
            thread = threading.Thread(
                target=_run_buscar_faturas_safra_background,
                args=(historico.id, param, numero_fatura_filtro),
                daemon=True,
            )
            thread.start()
            return Response({
                'success': True,
                'message': 'Busca de faturas iniciada em segundo plano. Atualize a página em alguns minutos para ver os resultados.',
                'log_id': historico.id,
                'background': True,
            }, status=202)
        except Exception as e:
            return Response({'error': str(e)}, status=500)
