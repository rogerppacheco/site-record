"""Consulta do aviso de MFA do PAP para quem está logado no CRM."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .pap_mfa_aviso import listar_avisos_mfa, usuario_ve_aviso_mfa


class PapMfaPendenteView(APIView):
    """A esteira e o restante do CRM usam JWT, não a sessão do Django."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not usuario_ve_aviso_mfa(request.user):
            return Response({"pendentes": []})
        return Response({"pendentes": listar_avisos_mfa()})


pap_mfa_pendente_view = PapMfaPendenteView.as_view()
