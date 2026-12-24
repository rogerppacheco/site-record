from django.contrib.auth.models import Group, Permission
from rest_framework import status
from rest_framework.test import APITestCase

from crm_app.models import Cliente, Venda
from usuarios.models import Usuario


class ExcluirDefinitivoSoftDeleteLGPDTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = Usuario.objects.create_superuser(
            username="admin_lgpd",
            password="SenhaForte#123",
            email="admin@example.com",
        )
        cls.comum = Usuario.objects.create_user(
            username="operador_comum",
            password="SenhaForte#123",
            email="operador@example.com",
            is_staff=True,
            is_superuser=False,
        )
        cls.grupo = Group.objects.create(name="VendedorLGPD")

    def _criar_usuario_completo(self, username: str, cpf: str) -> Usuario:
        user = Usuario.objects.create_user(
            username=username,
            password="SenhaOriginal#123",
            first_name="Maria",
            last_name="Souza",
            email=f"{username}@example.com",
            cpf=cpf,
            is_active=True,
            is_staff=True,
            is_superuser=False,
            tel_whatsapp="31999990001",
            tel_whatsapp_2="31999990002",
            tel_whatsapp_3="31999990003",
            chave_pix="maria@pix.com",
            nome_da_conta="Maria Souza",
            matricula_pap="PAP12345",
            senha_pap="SegredoPap!",
            brpronto_login="TT99999",
            brpronto_senha="SegredoBr!",
            brpronto_dominio="BrPronto",
            autorizar_venda_sem_auditoria=True,
            autorizar_venda_automatica=True,
            autorizar_analise_credito_wpp=True,
            autorizar_inclusao_wpp=True,
            autorizado_chamar_no_bot=True,
            autorizar_historico_pap=True,
            autorizar_consulta_bio_wpp=True,
            login_pap_disponivel_para_automacao=True,
            pap_automacao_vender=True,
            pap_automacao_credito=True,
            pap_automacao_pedido=True,
            pap_automacao_status=True,
            brpronto_disponivel_para_automacao=True,
            pode_gestao_acessos=True,
            pode_importar_nio_terceiros=True,
            participa_controle_presenca=True,
            vendedor_solo=True,
            recebe_selfie_presenca=True,
            recebe_adiantamento_cnpj=True,
            recebe_adiantamento_sabado=True,
            obriga_troca_senha=True,
        )
        user.groups.add(self.grupo)
        perm = Permission.objects.first()
        if perm:
            user.user_permissions.add(perm)
        return user

    def test_nao_superuser_recebe_403(self):
        alvo = self._criar_usuario_completo("alvo_403", "111.111.111-11")
        self.client.force_authenticate(user=self.comum)

        resp = self.client.delete(f"/api/usuarios/{alvo.id}/excluir-definitivo/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        alvo.refresh_from_db()
        self.assertTrue(alvo.is_active)
        self.assertEqual(alvo.username, "alvo_403")

    def test_autoexclusao_recebe_400(self):
        self.client.force_authenticate(user=self.superuser)

        resp = self.client.delete(f"/api/usuarios/{self.superuser.id}/excluir-definitivo/")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        self.assertTrue(self.superuser.is_superuser)

    def test_anonimizacao_completa_preserva_vendas_e_historico(self):
        alvo = self._criar_usuario_completo("vendedor_lgpd", "222.222.222-22")
        cliente = Cliente.objects.create(
            nome_razao_social="Cliente Historico",
            cpf_cnpj="12345678901",
        )
        venda = Venda.objects.create(
            vendedor=alvo,
            cliente=cliente,
            editado_por=alvo,
        )

        self.client.force_authenticate(user=self.superuser)
        resp = self.client.delete(f"/api/usuarios/{alvo.id}/excluir-definitivo/")

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(
            resp.data,
            {
                "status": "anonimizado",
                "usuario_id": alvo.id,
                "vendas_preservadas": True,
                "registros_relacionados_removidos": 0,
            },
        )

        alvo.refresh_from_db()
        # Acesso e credenciais
        self.assertFalse(alvo.is_active)
        self.assertFalse(alvo.is_staff)
        self.assertFalse(alvo.is_superuser)
        self.assertFalse(alvo.has_usable_password())
        self.assertEqual(alvo.groups.count(), 0)
        self.assertEqual(alvo.user_permissions.count(), 0)

        # Identificadores e PII
        self.assertRegex(alvo.username, rf"^anonimizado_{alvo.id}_[0-9a-f]{{6}}$")
        self.assertIsNone(alvo.cpf)
        self.assertEqual(alvo.first_name, "Usuário")
        self.assertEqual(alvo.last_name, f"Removido #{alvo.id}")
        self.assertEqual(alvo.email, "")

        # Contatos, financeiro e credenciais externas
        for campo in (
            "tel_whatsapp",
            "tel_whatsapp_2",
            "tel_whatsapp_3",
            "chave_pix",
            "nome_da_conta",
            "matricula_pap",
            "senha_pap",
            "brpronto_login",
            "brpronto_senha",
            "brpronto_dominio",
        ):
            self.assertIsNone(getattr(alvo, campo), f"Campo {campo} deveria ser None")

        # Todas as flags zeradas
        for flag in (
            "autorizar_venda_sem_auditoria",
            "autorizar_venda_automatica",
            "autorizar_analise_credito_wpp",
            "autorizar_inclusao_wpp",
            "autorizado_chamar_no_bot",
            "autorizar_historico_pap",
            "autorizar_consulta_bio_wpp",
            "login_pap_disponivel_para_automacao",
            "pap_automacao_vender",
            "pap_automacao_credito",
            "pap_automacao_pedido",
            "pap_automacao_status",
            "brpronto_disponivel_para_automacao",
            "pode_gestao_acessos",
            "pode_importar_nio_terceiros",
            "participa_controle_presenca",
            "vendedor_solo",
            "recebe_selfie_presenca",
            "recebe_adiantamento_cnpj",
            "recebe_adiantamento_sabado",
            "obriga_troca_senha",
        ):
            self.assertFalse(getattr(alvo, flag), f"Flag {flag} deveria ser False")

        # Venda e vínculos preservados intactos
        venda.refresh_from_db()
        self.assertEqual(venda.vendedor_id, alvo.id)
        self.assertEqual(venda.editado_por_id, alvo.id)

    def test_dois_usuarios_anonimizados_seguidos_sem_colisao_unique(self):
        u1 = self._criar_usuario_completo("vend_seq_1", "333.333.333-33")
        u2 = self._criar_usuario_completo("vend_seq_2", "444.444.444-44")

        self.client.force_authenticate(user=self.superuser)
        r1 = self.client.delete(f"/api/usuarios/{u1.id}/excluir-definitivo/")
        r2 = self.client.delete(f"/api/usuarios/{u2.id}/excluir-definitivo/")

        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertEqual(r2.status_code, status.HTTP_200_OK)

        u1.refresh_from_db()
        u2.refresh_from_db()
        self.assertIsNone(u1.cpf)
        self.assertIsNone(u2.cpf)
        self.assertNotEqual(u1.username, u2.username)
        self.assertTrue(u1.username.startswith(f"anonimizado_{u1.id}_"))
        self.assertTrue(u2.username.startswith(f"anonimizado_{u2.id}_"))
