"""Testes de regressão para bugs F821 (NameError) corrigidos na Onda 2."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from crm_app.auditoria_sem_slot_utils import destinatarios_gc_e_diretoria
from crm_app.models import AnteciparInstalacaoConfig, Cliente, Venda
from crm_app.services.whatsapp.evolution_provider import _evo_cfg
from crm_app.views import consultar_biometria_brpronto_view

User = get_user_model()


class F821RegressionsTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="audit_f821",
            password="test-password-123",
            is_staff=True,
            is_superuser=True,
        )

    def test_destinatarios_gc_e_diretoria_retorna_gc_e_diretoria_sem_nameerror(self):
        AnteciparInstalacaoConfig.objects.create(
            telefone_gc="11999990001",
            nome_gc="GC Teste",
        )
        grp, _ = Group.objects.get_or_create(name="Diretoria")
        diretor = User.objects.create_user(
            username="dir_f821",
            password="test-password-123",
            tel_whatsapp="11999990002",
        )
        diretor.groups.add(grp)

        tel_gc, diretoria_tels = destinatarios_gc_e_diretoria()
        self.assertEqual(tel_gc, "11999990001")
        self.assertEqual(diretoria_tels, ["11999990002"])

    def test_consultar_biometria_brpronto_view_com_venda_id_usa_request_user(self):
        cliente = Cliente.objects.create(
            nome_razao_social="Cliente Biometria F821",
            cpf_cnpj="12345678901",
        )
        venda = Venda.objects.create(cliente=cliente)

        factory = APIRequestFactory()
        request = factory.post(
            "/api/crm/biometria-brpronto/",
            {"venda_id": venda.pk},
            format="json",
        )
        force_authenticate(request, user=self.user)

        with patch(
            "crm_app.pool_brpronto.obter_login_brpronto",
            return_value=(None, "Pool ocupado teste"),
        ):
            response = consultar_biometria_brpronto_view(request)

        # Chegou ao pool sem estourar NameError('user') ao filtrar venda por operadora
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.data["ok"])
        self.assertIn("Pool ocupado teste", response.data["error"])

    def test_evolution_provider_evo_cfg_nao_estoura_nameerror(self):
        self.assertEqual(_evo_cfg("CHAVE_INEXISTENTE_F821_TEST", "padrao"), "padrao")
