"""Декораторы и разбор запросов версионированного API.

Здесь живут три вещи, общие для всех ручек:
- проверка Bearer-токена (устройства для ``/api/v1/``, бота для
  ``/openapi/v1/``) и scope;
- лимит частоты с ответом ``429`` в формате контракта;
- строгий разбор JSON/multipart и преобразование исключений в
  ``{error: {code, message, details}}``.
"""

import json
import logging
from functools import wraps

from django.http import HttpResponseBase
from django.utils.cache import add_never_cache_headers
from django.views.decorators.csrf import csrf_exempt

from api.errors import ApiError, handle_api_exception
from users.ratelimit import hit
from users.tokens import (
    authenticate_bot_token,
    authenticate_device_token,
    presented_bearer_token,
)
from users.utils import get_client_ip

logger = logging.getLogger('api')

DEVICE_AUTH_ERRORS = {
    'invalid_token': (401, 'Неверный или отсутствующий токен устройства'),
    'token_revoked': (401, 'Токен устройства отозван'),
    'token_expired': (401, 'Срок действия токена истёк'),
    'bot_token_forbidden': (403, 'Ключ бота не подходит для системного API'),
    'account_disabled': (403, 'Аккаунт отключён или заблокирован'),
    'insufficient_scope': (403, 'Недостаточно прав у токена'),
}

BOT_AUTH_ERRORS = {
    'invalid_token': (401, 'Неверный или отсутствующий ключ бота'),
    'bot_token_required': (401, 'Ключ не принадлежит аккаунту бота'),
    'account_disabled': (403, 'Аккаунт бота отключён или заблокирован'),
}


class ApiAuth:
    __slots__ = ('user', 'device', 'kind', 'scopes')

    def __init__(self, user, kind='device', device=None, scopes=None):
        self.user = user
        self.kind = kind
        self.device = device
        self.scopes = set(scopes or [])


def _authenticate(kind, request, scopes):
    raw = presented_bearer_token(request)
    if not raw:
        raise ApiError(
            401, 'unauthorized',
            'Требуется заголовок Authorization: Bearer <токен>',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    if kind == 'bot':
        user, code = authenticate_bot_token(raw)
        if user is None:
            status, message = BOT_AUTH_ERRORS.get(
                code, (401, 'Неверный ключ бота'))
            raise ApiError(
                status, code or 'invalid_token', message,
                headers={'WWW-Authenticate': 'Bearer'},
            )
        return ApiAuth(user, kind='bot', scopes={'openapi'})

    token, code = authenticate_device_token(
        raw, scopes=scopes or None,
    )
    if token is None:
        status, message = DEVICE_AUTH_ERRORS.get(
            code, (401, 'Неверный токен устройства'))
        details = {}
        if code == 'insufficient_scope':
            details = {'required_scopes': sorted(
                [scopes] if isinstance(scopes, str) else (scopes or []))}
        raise ApiError(
            status, code or 'invalid_token', message, details=details,
            headers={'WWW-Authenticate': 'Bearer'},
        )
    return ApiAuth(
        token.user, kind='device', device=token, scopes=token.scopes or [],
    )


def api_endpoint(
    methods=None,
    *,
    auth='device',
    scopes=None,
    limit=None,
    period=60,
    rate_key=None,
):
    """Декоратор ручки API.

    ``auth``: ``'device'`` (Bearer устройства), ``'bot'`` (Bearer бота) или
    ``'public'``. Вьюха получает ``request.api_auth`` (``None`` для public).
    Все исключения превращаются в JSON-ошибку контракта.
    """
    allowed = tuple(m.upper() for m in methods) if methods else None

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            try:
                context = None
                if auth != 'public':
                    context = _authenticate(auth, request, scopes)
                    request.api_auth = context
                    request.user = context.user
                else:
                    request.api_auth = None

                if allowed is not None and request.method not in allowed:
                    raise ApiError(
                        405, 'method_not_allowed',
                        f'Метод {request.method} не поддерживается',
                        details={'allowed': list(allowed)},
                        headers={'Allow': ', '.join(allowed)},
                    )

                if limit is not None:
                    who = (
                        f'user:{context.user.pk}'
                        if context is not None
                        else f'ip:{get_client_ip(request) or "unknown"}'
                    )
                    key = f'{rate_key or view_func.__name__}:{who}'
                    ok, _ = hit(key, limit, period)
                    if not ok:
                        raise ApiError(
                            429, 'rate_limited',
                            'Слишком много запросов. Попробуйте позже.',
                            details={'retry_after_seconds': period},
                            headers={'Retry-After': str(period)},
                        )

                response = view_func(request, *args, **kwargs)
                if not isinstance(response, HttpResponseBase):
                    raise ValueError('API view must return HttpResponse')
                add_never_cache_headers(response)
                return response
            except Exception as exc:  # noqa: BLE001 - граница API
                response = handle_api_exception(exc)
                if response is not None:
                    add_never_cache_headers(response)
                    return response
                logger.exception(
                    'Unhandled API error in %s %s',
                    request.method, getattr(request, 'path', ''),
                )
                response = handle_api_exception(ApiError(
                    500, 'internal_error', 'Внутренняя ошибка сервера',
                ))
                add_never_cache_headers(response)
                return response

        return csrf_exempt(wrapper)
    return decorator


def is_multipart(request):
    content_type = (request.META.get('CONTENT_TYPE') or '').split(';', 1)[0]
    return content_type.strip().lower() == 'multipart/form-data'


def parse_json_body(request, *, allow_empty=True):
    """Строго разбирает JSON-тело в ``dict``."""
    content_type = (request.META.get('CONTENT_TYPE') or '').split(';', 1)[0]
    content_type = content_type.strip().lower()
    if content_type != 'application/json':
        raise ApiError(
            415, 'unsupported_media_type',
            'Ожидается Content-Type: application/json',
            details={'content_type': content_type or None},
        )
    raw = request.body
    if not raw:
        if allow_empty:
            return {}
        raise ApiError(400, 'invalid_json', 'Тело запроса не может быть пустым')
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, 'invalid_json', 'Некорректный JSON')
    if not isinstance(data, dict):
        raise ApiError(
            400, 'invalid_json', 'Корень JSON-документа должен быть объектом')
    return data


def parse_payload(request, *, allow_multipart=False, allow_empty=True):
    """Тело запроса как словарь: JSON или (где разрешено) multipart/form.

    Возвращает ``(data, files)``. Для multipart значения — строки из
    ``request.POST``; файлы отдельно в ``files``.
    """
    if is_multipart(request):
        if not allow_multipart:
            raise ApiError(
                415, 'unsupported_media_type',
                'Для этой ручки multipart/form-data не поддерживается',
            )
        return request.POST, request.FILES
    if (request.META.get('CONTENT_TYPE') or '').split(';', 1)[0].strip().lower() == 'application/x-www-form-urlencoded':
        raise ApiError(
            415, 'unsupported_media_type',
            'Ожидается Content-Type: application/json или multipart/form-data',
        )
    return parse_json_body(request, allow_empty=allow_empty), {}


def parse_limit(request, default=30, maximum=100):
    raw = request.GET.get('limit')
    if raw in (None, ''):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ApiError(
            400, 'validation_error', 'limit должен быть целым числом',
            details={'field': 'limit'},
        )
    if value < 1 or value > maximum:
        raise ApiError(
            400, 'validation_error',
            f'limit должен быть от 1 до {maximum}',
            details={'field': 'limit', 'min': 1, 'max': maximum},
        )
    return value
