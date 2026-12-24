"""
Middleware customizado para desabilitar CSRF em APIs autenticadas por token JWT
"""
from django.utils.decorators import decorator_from_middleware
from django.middleware.csrf import CsrfViewMiddleware
from rest_framework_simplejwt.authentication import JWTAuthentication


class DisableCsrfForJWT(CsrfViewMiddleware):
    """
    Desabilita CSRF para requisições com autenticação JWT em rotas /api/.
    Permite que APIs REST com token Bearer funcionem sem CSRF token,
    sem enfraquecer a proteção CSRF em rotas fora de /api/.
    """
    
    def process_view(self, request, view_func, view_args, view_kwargs):
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        path = request.path_info or request.path or ''
        
        if path.startswith('/api/') and auth_header.startswith('Bearer '):
            # Marca a view como CSRF-exempt para requisições com JWT em rotas /api/
            request.csrf_processing_done = True
            return None
        
        # Para outras requisições, aplica o CSRF normal
        return super().process_view(request, view_func, view_args, view_kwargs)
