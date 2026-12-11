"""Presentation mode for the external computer; backend capabilities stay intact."""
from django.conf import settings
from django.shortcuts import redirect
from django.utils.cache import add_never_cache_headers


def context(request):
    return {'mes_only_ui': settings.MES_ONLY_UI}


class ExternalPresentationMiddleware:
    """Keep external HTML navigation on MES, including old saved URLs."""
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if settings.MES_ONLY_UI and response.get('Content-Type', '').startswith('text/html'):
            if not request.path.startswith('/mes/'):
                response = redirect('mes:record_list')
            add_never_cache_headers(response)
            response['X-AutomaticOrder-UI'] = 'external-mes-only-v2'
        return response
