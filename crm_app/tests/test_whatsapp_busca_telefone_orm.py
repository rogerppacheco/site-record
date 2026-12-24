# -*- coding: utf-8 -*-
"""Testes ORM puro para busca de usuário por telefone (sem .extra())."""
from django.test import TestCase

from crm_app.whatsapp_webhook_handler import (
    _buscar_usuario_por_telefone,
    _tel_whatsapp_normalizado_expr,
)
from usuarios.models import Usuario


class BuscaUsuarioTelefoneOrmTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.u_formatado = Usuario.objects.create_user(
            username="u_tel_fmt",
            password="Senha#123",
            is_active=True,
            tel_whatsapp="(31) 99999-8888",
        )
        cls.u_espaco = Usuario.objects.create_user(
            username="u_tel_esp",
            password="Senha#123",
            is_active=True,
            tel_whatsapp="31 988887777",
        )
        cls.u_null = Usuario.objects.create_user(
            username="u_tel_null",
            password="Senha#123",
            is_active=True,
            tel_whatsapp=None,
        )
        cls.u_secundario = Usuario.objects.create_user(
            username="u_tel_sec",
            password="Senha#123",
            is_active=True,
            tel_whatsapp=None,
            tel_whatsapp_2="31977776666",
        )
        cls.u_inativo = Usuario.objects.create_user(
            username="u_tel_inat",
            password="Senha#123",
            is_active=False,
            tel_whatsapp="(31) 96666-5555",
        )
        cls.u_wildcard = Usuario.objects.create_user(
            username="u_tel_wild",
            password="Senha#123",
            is_active=True,
            tel_whatsapp="31955554444",
        )

    def test_encontra_telefone_com_parenteses_e_hifen(self):
        self.assertEqual(_buscar_usuario_por_telefone("5531999998888"), self.u_formatado)
        self.assertEqual(_buscar_usuario_por_telefone("(31) 99999-8888"), self.u_formatado)

    def test_encontra_telefone_com_espaco(self):
        self.assertEqual(_buscar_usuario_por_telefone("31 988887777"), self.u_espaco)
        self.assertEqual(_buscar_usuario_por_telefone("5531988887777"), self.u_espaco)

    def test_ignora_null_e_usuario_inativo(self):
        self.assertIsNone(_buscar_usuario_por_telefone(""))
        self.assertIsNone(_buscar_usuario_por_telefone("5531966665555"))

    def test_parametro_incluir_secundarios(self):
        self.assertEqual(
            _buscar_usuario_por_telefone("5531977776666", incluir_secundarios=True),
            self.u_secundario,
        )
        self.assertIsNone(
            _buscar_usuario_por_telefone("5531977776666", incluir_secundarios=False)
        )

    def test_caracteres_wildcard_literais_nao_casam_indevidamente(self):
        """'%' e '_' literais no filtro contains devem ser escapados pelo ORM."""
        qs = Usuario.objects.filter(is_active=True).annotate(
            tel_norm=_tel_whatsapp_normalizado_expr()
        )
        self.assertFalse(qs.filter(tel_norm__contains="%").exists())
        self.assertFalse(qs.filter(tel_norm__contains="_").exists())
        self.assertIsNone(_buscar_usuario_por_telefone("%_"))
