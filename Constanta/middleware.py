from django.conf import settings
from django.utils.deprecation import MiddlewareMixin

from users.utils import normalize_ip, trusted_proxies


class TrustedProxyProtoMiddleware:
    """Принимает X-Forwarded-Proto/Host только от доверенных прокси.

    `SECURE_PROXY_SSL_HEADER` в Django доверяет заголовку от любого клиента.
    Если приложение доступно напрямую, запрос с `X-Forwarded-Proto: https`
    считается защищённым и обходит `SECURE_SSL_REDIRECT`. Поэтому заголовок
    снимается, если адрес клиента не входит в `TRUSTED_PROXIES`.
    """

    PROXY_HEADERS = ('HTTP_X_FORWARDED_PROTO', 'HTTP_X_FORWARDED_HOST')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, 'USE_X_FORWARDED_PROTO', False) or getattr(
                settings, 'USE_X_FORWARDED_HOST', False):
            meta = request.META
            remote = normalize_ip(meta.get('REMOTE_ADDR')) or meta.get('REMOTE_ADDR')
            if remote not in trusted_proxies():
                for header in self.PROXY_HEADERS:
                    meta.pop(header, None)
        return self.get_response(request)


class CSPMiddleware(MiddlewareMixin):
    def process_response(self, request, response):
        host = request.get_host()
        response['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' https://cdn.jsdelivr.net; "
            "worker-src 'self'; "
            "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
            f"connect-src 'self' ws://{host} wss://{host}; "
            "form-action 'self'; "
            "frame-ancestors 'none'"
        )
        return response
