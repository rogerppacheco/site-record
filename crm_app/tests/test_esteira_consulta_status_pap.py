"""Testes da consulta STATUS PAP da Esteira."""
from __future__ import annotations

import threading
from datetime import timedelta
from unittest import mock

from django.core.exceptions import SynchronousOnlyOperation
from django.db.utils import OperationalError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from crm_app.esteira_consulta_status_pap_service import (
    _recarregar_venda_elegivel,
    _run_django_sync,
    ids_fila_consulta_aba,
    mensagem_erro_consulta_pap_para_usuario,
    normalizar_filtros_consulta,
    queryset_vendas_consulta_aba,
)
from crm_app.esteira_sync_status_pap_service import (
    encerrar_execucoes_orfas,
    execucao_em_andamento,
)
from crm_app.models import Cliente, Operadora, Plano, StatusCRM, SyncStatusEsteiraExecucao, Venda
from crm_app.utils import _esteira_permite_sync_status_pap
from usuarios.models import Usuario


class ConsultaStatusPapFilaTodosTests(TestCase):
    def setUp(self) -> None:
        self.usuario = Usuario.objects.create_user(username='filatodos', password='teste')
        self.cliente = Cliente.objects.create(nome_razao_social='Cliente', cpf_cnpj='52998224725')
        nio = Operadora.objects.create(nome='NIO', usa_pap_nio=True)
        vero = Operadora.objects.create(nome='Vero', usa_pap_nio=False)
        self.plano_nio = Plano.objects.create(nome='NIO 600', valor=100, operadora=nio)
        self.plano_vero = Plano.objects.create(nome='VERO 700', valor=120, operadora=vero)
        self.st_agendado = StatusCRM.objects.create(nome='AGENDADO', tipo='Esteira', estado='ABERTO')
        self.st_pend = StatusCRM.objects.create(nome='PENDENCIADA', tipo='Esteira', estado='ABERTO')
        self.st_outro = StatusCRM.objects.create(nome='NÃO CONSTA NA OSAB', tipo='Esteira', estado='ABERTO')
        self.st_cancelada = StatusCRM.objects.create(nome='CANCELADA', tipo='Esteira', estado='ABERTO')
        self.st_instalada = StatusCRM.objects.create(nome='INSTALADA', tipo='Esteira', estado='FECHADO')

    def _venda(self, status, os_num='', **extra) -> Venda:
        extra.setdefault('plano', self.plano_nio)
        return Venda.objects.create(
            vendedor=self.usuario,
            cliente=self.cliente,
            status_esteira=status,
            ordem_servico=os_num,
            **extra,
        )

    def test_fila_so_pega_operadora_com_pap_nio(self) -> None:
        nio = self._venda(self.st_outro, 'OS1')
        self._venda(self.st_outro, 'OS2', plano=self.plano_vero)
        self._venda(self.st_outro, 'OS3', plano=None)
        ids = set(queryset_vendas_consulta_aba({'aba': 'TODOS'}).values_list('id', flat=True))
        self.assertEqual(ids, {nio.id})

    def test_sync_pap_atualiza_qualquer_status_aberto(self) -> None:
        self.assertTrue(_esteira_permite_sync_status_pap(self._venda(self.st_outro, 'A1')))
        self.assertTrue(_esteira_permite_sync_status_pap(self._venda(self.st_agendado, 'A2')))
        self.assertTrue(_esteira_permite_sync_status_pap(self._venda(self.st_pend, 'A3')))
        self.assertFalse(_esteira_permite_sync_status_pap(self._venda(self.st_instalada, 'A4')))
        self.assertFalse(_esteira_permite_sync_status_pap(self._venda(self.st_cancelada, 'A5')))

    def test_todos_pega_tudo_com_os_sem_filtrar_status(self) -> None:
        ag = self._venda(self.st_agendado, 'OS1')
        pend = self._venda(self.st_pend, 'OS2')
        outro = self._venda(self.st_outro, 'OS3')
        self._venda(self.st_outro, '')
        self._venda(self.st_outro, '   ')
        self._venda(self.st_cancelada, 'OS4')
        self._venda(self.st_instalada, 'OS5')
        self._venda(self.st_agendado, 'OS6', ativo=False)

        ids = set(queryset_vendas_consulta_aba({'aba': 'TODOS'}).values_list('id', flat=True))
        self.assertEqual(ids, {ag.id, pend.id, outro.id})

    def test_todos_respeita_filtro_de_status(self) -> None:
        self._venda(self.st_agendado, 'OS1')
        outro = self._venda(self.st_outro, 'OS2')
        filtros = normalizar_filtros_consulta({'aba': 'TODOS', 'status_esteira_id': str(self.st_outro.id)})
        ids = set(queryset_vendas_consulta_aba(filtros).values_list('id', flat=True))
        self.assertEqual(ids, {outro.id})
        self.assertEqual(ids_fila_consulta_aba(filtros), [outro.id])

    def test_filtro_de_status_so_vale_na_aba_todos(self) -> None:
        ag = self._venda(self.st_agendado, 'OS1')
        filtros = {'aba': 'AGENDADO', 'status_esteira_id': str(self.st_outro.id)}
        ids = set(queryset_vendas_consulta_aba(filtros).values_list('id', flat=True))
        self.assertEqual(ids, {ag.id})

    def test_respeita_busca_e_retorno_cliente(self) -> None:
        alvo = self._venda(self.st_outro, 'OS-ALVO', cliente_reagendar_status='NAO')
        self._venda(self.st_outro, 'OS-OUTRA', cliente_reagendar_status='NAO')
        self._venda(self.st_outro, 'OS-ALVO2')
        filtros = normalizar_filtros_consulta({'aba': 'TODOS', 'busca': 'OS-ALVO', 'reagendar_cliente': 'NAO'})
        ids = set(queryset_vendas_consulta_aba(filtros).values_list('id', flat=True))
        self.assertEqual(ids, {alvo.id})

    def test_normalizar_descarta_colunas_e_vazios(self) -> None:
        filtros = normalizar_filtros_consulta({
            'aba': 'todos',
            'busca': '  ',
            'status_esteira_id': 7,
            'colunas': {'vendedor': 'x'},
        })
        self.assertEqual(filtros, {'aba': 'TODOS', 'status_esteira_id': '7'})

    def _sync(self, venda, **detalhe):
        from crm_app.utils import sincronizar_venda_crm_apos_status_pap

        sincronizar_venda_crm_apos_status_pap(
            self.cliente.cpf_cnpj,
            [{'numero_os': venda.ordem_servico, **detalhe}],
            os_filtro=venda.ordem_servico,
        )
        venda.refresh_from_db()
        return venda

    def test_sync_pap_cancelado_vira_cancelada(self) -> None:
        venda = self._sync(self._venda(self.st_outro, '11637556'), status='Cancelado')
        self.assertEqual(venda.status_esteira_id, self.st_cancelada.id)

    def test_sync_pap_agendamento_cancelado_nao_cancela_pedido(self) -> None:
        venda = self._sync(
            self._venda(self.st_outro, '11637557'),
            status='Em Aprovisionamento',
            status_agendamento='Agendamento Cancelado',
        )
        self.assertEqual(venda.status_esteira_id, self.st_outro.id)

    def test_sync_pap_em_cancelamento_e_fraude_viram_cancelada(self) -> None:
        for os_num, status in (
            ('11700001', 'Em Cancelamento'),
            ('11700002', 'Reprovado Analise de Fraude-PAYMENT_NOT_AUTHORIZED_RULE'),
            ('11700003', 'Reprovado Analise de Fraude-SESSION_DATA_INVALID'),
        ):
            venda = self._sync(self._venda(self.st_outro, os_num), status=status)
            self.assertEqual(venda.status_esteira_id, self.st_cancelada.id, status)

    def test_sync_pap_draft_vira_draft(self) -> None:
        st_draft = StatusCRM.objects.create(nome='DRAFT', tipo='Esteira', estado='FECHADO')
        for os_num, status in (
            ('11644585', 'Draft'),
            ('11644586', 'Draft-PAYMENT_STATUS_FAILED'),
            ('11644587', 'Draft-INVALID_SESSION_DATA'),
        ):
            venda = self._sync(
                self._venda(self.st_outro, os_num),
                status=status,
                agendamento='12/10/2026 - 08:00 às 12:00',
                status_agendamento='Concluído com sucesso',
            )
            self.assertEqual(venda.status_esteira_id, st_draft.id, status)

    def test_data_inicio_busca_pap_usa_criacao_do_pedido(self) -> None:
        from datetime import date, datetime, timezone

        from crm_app.utils import data_inicio_busca_pap

        venda = self._venda(self.st_outro, 'OS-DATA')
        Venda.objects.filter(pk=venda.pk).update(data_criacao=datetime(2026, 5, 20, 15, tzinfo=timezone.utc))
        venda.refresh_from_db()
        self.assertEqual(data_inicio_busca_pap(venda), date(2026, 5, 17))

    def test_venda_que_muda_de_status_durante_lote_e_pulada(self) -> None:
        venda = self._venda(self.st_outro, 'OS1')
        filtros = {'aba': 'TODOS', 'status_esteira_id': str(self.st_outro.id)}
        self.assertIsNotNone(_recarregar_venda_elegivel(venda.id, filtros))
        venda.status_esteira = self.st_agendado
        venda.save(update_fields=['status_esteira'])
        self.assertIsNone(_recarregar_venda_elegivel(venda.id, filtros))

    def test_abas_especificas_continuam_restritas(self) -> None:
        ag = self._venda(self.st_agendado, 'OS1')
        pend = self._venda(self.st_pend, 'OS2')
        self._venda(self.st_outro, 'OS3')
        self.assertEqual(
            list(queryset_vendas_consulta_aba({'aba': 'AGENDADO'}).values_list('id', flat=True)),
            [ag.id],
        )
        self.assertEqual(
            list(queryset_vendas_consulta_aba({'aba': 'PENDEN'}).values_list('id', flat=True)),
            [pend.id],
        )
        self.assertFalse(queryset_vendas_consulta_aba({'aba': 'INSTALADAS'}).exists())

    def test_fila_nao_repete_mesma_os(self) -> None:
        self._venda(self.st_agendado, '0012345')
        self._venda(self.st_pend, '12345')
        self._venda(self.st_outro, 'OS9')
        self.assertEqual(len(ids_fila_consulta_aba({'aba': 'TODOS'})), 2)

    def test_venda_que_sai_da_aba_durante_lote_e_pulada(self) -> None:
        venda = self._venda(self.st_outro, 'OS1')
        filtros = {'aba': 'TODOS'}
        self.assertIsNotNone(_recarregar_venda_elegivel(venda.id, filtros))
        venda.status_esteira = self.st_cancelada
        venda.save(update_fields=['status_esteira'])
        self.assertIsNone(_recarregar_venda_elegivel(venda.id, filtros))


class ConsultaStatusPapMensagemTests(SimpleTestCase):
    def test_mensagem_erro_too_many_clients(self) -> None:
        msg = mensagem_erro_consulta_pap_para_usuario(
            'FATAL:  sorry, too many clients already'
        )
        self.assertIn('sem conexões livres', msg)
        self.assertNotIn('too many clients', msg.lower())

    def test_mensagem_erro_preserva_texto_desconhecido(self) -> None:
        self.assertEqual(
            mensagem_erro_consulta_pap_para_usuario('login inválido'),
            'login inválido',
        )

    def test_run_django_sync_reutiliza_thread_atual(self) -> None:
        main = threading.get_ident()
        seen = {'ident': None}

        def fn() -> str:
            seen['ident'] = threading.get_ident()
            return 'ok'

        self.assertEqual(_run_django_sync(fn), 'ok')
        self.assertEqual(seen['ident'], main)

    def test_run_django_sync_cai_para_thread_apos_async_unsafe(self) -> None:
        main = threading.get_ident()
        seen: list[int] = []

        def fn() -> str:
            ident = threading.get_ident()
            seen.append(ident)
            if ident == main:
                raise SynchronousOnlyOperation('unsafe')
            return 'ok'

        self.assertEqual(_run_django_sync(fn), 'ok')
        self.assertNotEqual(seen[-1], main)

    def test_run_django_sync_retenta_too_many_clients(self) -> None:
        calls = {'n': 0}

        def flaky() -> str:
            calls['n'] += 1
            if calls['n'] < 3:
                raise OperationalError('FATAL: sorry, too many clients already')
            return 'ok'

        with mock.patch('crm_app.db_resilience.time.sleep'):
            self.assertEqual(_run_django_sync(flaky), 'ok')
        self.assertEqual(calls['n'], 3)


class ConsultaStatusPapExecucaoTests(TestCase):
    def test_pendente_recente_conta_como_em_andamento(self) -> None:
        execucao = SyncStatusEsteiraExecucao.objects.create(
            modo=SyncStatusEsteiraExecucao.MODO_CONSULTA_ABA,
            status=SyncStatusEsteiraExecucao.STATUS_PENDENTE,
            total_pedidos=10,
        )
        atual = execucao_em_andamento()
        self.assertIsNotNone(atual)
        self.assertEqual(atual.id, execucao.id)

    def test_pendente_antigo_e_encerrado_como_erro(self) -> None:
        execucao = SyncStatusEsteiraExecucao.objects.create(
            modo=SyncStatusEsteiraExecucao.MODO_CONSULTA_ABA,
            status=SyncStatusEsteiraExecucao.STATUS_PENDENTE,
            total_pedidos=10,
        )
        SyncStatusEsteiraExecucao.objects.filter(pk=execucao.pk).update(
            iniciado_em=timezone.now() - timedelta(minutes=10),
        )
        encerradas = encerrar_execucoes_orfas()
        execucao.refresh_from_db()
        self.assertGreaterEqual(encerradas, 1)
        self.assertEqual(execucao.status, SyncStatusEsteiraExecucao.STATUS_ERRO)
        self.assertIsNone(execucao_em_andamento())

    def test_cancelamento_cooperativo_nao_fecha_sessao_cross_thread_e_preserva_interrompido(self) -> None:
        from crm_app.esteira_consulta_status_pap_service import (
            _sessoes_ativas,
            cancelar_consulta_aba,
            executar_job_consulta_aba,
        )

        usuario = Usuario.objects.create_user(username='cancel_coop', password='teste')
        cliente = Cliente.objects.create(nome_razao_social='Cli Coop', cpf_cnpj='52998224725')
        nio = Operadora.objects.create(nome='NIO_COOP', usa_pap_nio=True)
        plano = Plano.objects.create(nome='NIO 600', valor=100, operadora=nio)
        st = StatusCRM.objects.create(nome='AGENDADO_COOP', tipo='Esteira', estado='ABERTO')
        v1 = Venda.objects.create(vendedor=usuario, cliente=cliente, plano=plano, status_esteira=st, ordem_servico='OS-C1')
        v2 = Venda.objects.create(vendedor=usuario, cliente=cliente, plano=plano, status_esteira=st, ordem_servico='OS-C2')

        execucao = SyncStatusEsteiraExecucao.objects.create(
            modo=SyncStatusEsteiraExecucao.MODO_CONSULTA_ABA,
            status=SyncStatusEsteiraExecucao.STATUS_PENDENTE,
            iniciado_por=usuario,
            total_pedidos=2,
            relatorio_json={'filtros': {'aba': 'TODOS'}, 'detalhes': []},
        )

        fechar_threads: list[int] = []
        dona_tid = threading.get_ident()
        http_cancel_res: dict[str, object] = {}

        class FakeSessao:
            def __init__(self, _u):
                self.matricula = 'MAT-TEST'

            def fechar(self):
                fechar_threads.append(threading.get_ident())

        def fake_processar(venda, *, sessao):
            # Simula requisicao HTTP de cancelamento chegando em OUTRA thread
            # enquanto a thread dona (main) esta no meio do Playwright.
            def _http_cancel():
                http_cancel_res['tid'] = threading.get_ident()
                ok, err = cancelar_consulta_aba(execucao.id, usuario=usuario)
                http_cancel_res['ok'] = ok
                http_cancel_res['err'] = err
                http_cancel_res['fechar_chamado_no_cancel'] = list(fechar_threads)

            t_cancel = threading.Thread(target=_http_cancel, daemon=True)
            t_cancel.start()
            t_cancel.join(timeout=5)
            self.assertFalse(t_cancel.is_alive())
            # Marca no banco (na thread dona, evitando lock SQLite :memory:)
            SyncStatusEsteiraExecucao.objects.filter(pk=execucao.id).update(
                status=SyncStatusEsteiraExecucao.STATUS_INTERROMPIDO,
                mensagem_erro='Cancelado por operador.',
            )
            return {'venda_id': venda.id, 'os': venda.ordem_servico, 'alterou': False}

        with (
            mock.patch('crm_app.esteira_consulta_status_pap_service._run_django_sync', side_effect=lambda fn, **kw: fn()),
            mock.patch('crm_app.esteira_consulta_status_pap_service._validar_credenciais_pap', return_value=(True, '')),
            mock.patch('crm_app.esteira_consulta_status_pap_service._SessaoPapUsuarioHolder', FakeSessao),
            mock.patch('crm_app.esteira_consulta_status_pap_service.ids_fila_consulta_aba', return_value=[v1.id, v2.id]),
            mock.patch('crm_app.esteira_consulta_status_pap_service._recarregar_venda_elegivel', side_effect=lambda vid, _f: Venda.objects.get(pk=vid)),
            mock.patch('crm_app.esteira_consulta_status_pap_service._processar_um_pedido', side_effect=fake_processar) as mock_proc,
            mock.patch('crm_app.esteira_consulta_status_pap_service._enviar_relatorio_operador'),
            mock.patch('crm_app.esteira_sync_status_pap_service.encerrar_execucoes_orfas', return_value=0),
            mock.patch('crm_app.esteira_sync_status_pap_service.cancelar_execucao', return_value=(True, '')),
        ):
            executar_job_consulta_aba(execucao.id)

        self.assertTrue(http_cancel_res.get('ok'))
        self.assertNotEqual(http_cancel_res.get('tid'), dona_tid)
        self.assertEqual(
            http_cancel_res.get('fechar_chamado_no_cancel'),
            [],
            'cancelar_consulta_aba nao pode chamar sessao.fechar() cross-thread',
        )
        # Deve ter parado apos o 1o pedido sem iniciar o 2o.
        self.assertEqual(mock_proc.call_count, 1)
        # Somente a thread dona fechou a sessao no seu finally.
        self.assertEqual(fechar_threads, [dona_tid])
        self.assertNotIn(execucao.id, _sessoes_ativas)
        execucao.refresh_from_db()
        self.assertEqual(execucao.status, SyncStatusEsteiraExecucao.STATUS_INTERROMPIDO)

    def test_pausa_interruptivel_sai_imediatamente_com_cancel_event(self) -> None:
        from crm_app.esteira_consulta_status_pap_service import _pausa_interruptivel

        ev = threading.Event()
        ev.set()
        self.assertFalse(_pausa_interruptivel(999999, cancel_event=ev))
