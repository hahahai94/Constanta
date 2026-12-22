from django.contrib.auth import get_user_model, logout
from django.core.cache import cache
from django.http import HttpResponseForbidden, JsonResponse
from django.conf import settings
from django.shortcuts import render
from django.utils.deprecation import MiddlewareMixin
from django.utils.html import escape

from users.api_keys import presented_api_key, user_for_api_key
from users.models import BannedIP
from users.utils import get_client_ip

User = get_user_model()


class ApiKeyMiddleware(MiddlewareMixin):
    """Узнаёт пользователя по ключу и пускает его в те же страницы, что и сессия.

    ``process_request`` стоит до проверки CSRF и снимает её только для
    запроса с действительным ключом: у программы нет куки. Пользователя
    подставляем в ``process_view``, уже после сессионной аутентификации,
    поэтому ключ важнее случайной куки.
    """

    def process_request(self, request):
        # Версионированный API сам проверяет Bearer-токены устройств/ботов
        # и отдаёт ошибки в едином формате контракта. Legacy-ключ
        # User.api_key_hash здесь не должен перехватывать запрос.
        path = getattr(request, 'path', '') or ''
        if path.startswith('/api/v1/') or path.startswith('/openapi/v1/'):
            return None
        token = presented_api_key(request)
        if token == '':
            return None
        user = None if token is None else user_for_api_key(token)
        if user is None:
            return JsonResponse(
                {'status': 'error', 'message': 'Неверный ключ'}, status=401)
        request.api_key_user = user
        request._dont_enforce_csrf_checks = True
        return None

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = getattr(request, 'api_key_user', None)
        if user is None:
            return None
        if not user.is_active or user.banned_at:
            return JsonResponse(
                {'status': 'error', 'message': 'Аккаунт заблокирован'},
                status=403,
            )
        request.user = user
        return None


class BannedUserMiddleware:
    """Не пускает забаненного пользователя даже с уже открытой сессией.

    Бэкенд отклоняет бан при входе, но сессия, открытая до бана, оставалась
    рабочей: ``banned_at`` не проверялся нигде. Здесь
    сессия сбрасывается, а пользователь видит ``banned.html`` с причиной.

    Идентификатор берётся прямо из сессии, а не из ``request.user``: слой
    аутентификации уже отбросил забаненного пользователя и вернул анонима,
    поэтому причину блокировки из ``request.user`` показать нельзя.
    """

    SESSION_USER_KEY = '_auth_user_id'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        banned = self._banned_session_user(request)
        if banned is not None:
            # Сначала рендерим ответ, потом разлогиниваем: шаблону нужен
            # объект пользователя, а `logout` его обнуляет.
            response = render(
                request, 'banned.html', {'banned_user': banned}, status=403,
            )
            logout(request)
            return response
        return self.get_response(request)

    @classmethod
    def _banned_session_user(cls, request):
        session = getattr(request, 'session', None)
        if session is None:
            return None
        user_id = session.get(cls.SESSION_USER_KEY)
        if not user_id:
            return None
        try:
            return User.objects.filter(pk=user_id, banned_at__isnull=False).first()
        except (TypeError, ValueError):
            return None


class IPBanMiddleware:
    """Блокирует запросы с забаненных адресов.

    Список банов кешируется: раньше проверка выполняла запрос в базу на
    каждом запросе, включая статику. Кеш сбрасывается
    сигналами при изменении `BannedIP`, поэтому бан действует сразу.
    """

    CACHE_KEY = 'banned_ips'
    GENERATION_KEY = 'banned_ips_generation'
    CACHE_TTL = 300
    GENERATION_TTL = 60 * 60 * 24 * 30

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def bump_generation(cls):
        """Сбрасывает список и двигает поколение, чтобы поздний set не ожил."""
        cache.delete(cls.CACHE_KEY)
        try:
            cache.incr(cls.GENERATION_KEY)
        except ValueError:
            cache.set(cls.GENERATION_KEY, 1, cls.GENERATION_TTL)

    @classmethod
    def banned_ips(cls):
        ips = cache.get(cls.CACHE_KEY)
        if ips is not None:
            return ips
        generation = cache.get(cls.GENERATION_KEY, 0)
        ips = set(BannedIP.objects.values_list('ip_address', flat=True))
        # Бан могли снять, пока мы читали базу. Старый набор тогда не пишем.
        if cache.get(cls.GENERATION_KEY, 0) == generation:
            cache.set(cls.CACHE_KEY, ips, cls.CACHE_TTL)
        return ips

    # В отладке эти адреса не баним: иначе локальный прогон не открывает сайт.
    LOCAL_DEV_IPS = frozenset({'127.0.0.1', '::1', '0.0.0.0'})

    @classmethod
    def is_ip_blocked(cls, ip):
        """Та же проверка, что у HTTP: список банов, кроме локальных при DEBUG."""
        if settings.DEBUG and ip in cls.LOCAL_DEV_IPS:
            return False
        return bool(ip) and ip in cls.banned_ips()

    def __call__(self, request):
        ip = get_client_ip(request)
        if self.is_ip_blocked(ip):
            return HttpResponseForbidden(
                "<h1>Доступ запрещён</h1>"
                "<p>Ваш IP-адрес заблокирован администрацией Constanta.</p>"
                f"<p><small>IP: {escape(ip)}</small></p>"
            )

        return self.get_response(request)
