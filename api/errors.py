"""Единый формат ошибок API: ``{error: {code, message, details}}``.

Любая ошибка версионированного API (``/api/v1/`` и ``/openapi/v1/``)
проходит через эти классы, поэтому клиент никогда не получает HTML и не
разбирает разные формы ответа для разных ручек.
"""

import logging

from django.core.exceptions import ValidationError
from django.http import Http404, JsonResponse
from django.core.exceptions import PermissionDenied

logger = logging.getLogger('api')


class ApiError(Exception):
    def __init__(self, status, code, message, details=None, headers=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details if details is not None else {}
        self.headers = headers or {}


def error_payload(code, message, details=None):
    return {
        'error': {
            'code': str(code),
            'message': str(message),
            'details': details or {},
        }
    }


def error_response(status, code, message, details=None, headers=None):
    response = JsonResponse(
        error_payload(code, message, details), status=status,
    )
    for name, value in (headers or {}).items():
        response[name] = value
    return response


def json_response(data, status=200, headers=None):
    response = JsonResponse(data, status=status)
    for name, value in (headers or {}).items():
        response[name] = value
    return response


def handle_api_exception(exc):
    if isinstance(exc, ApiError):
        return error_response(
            exc.status, exc.code, exc.message, exc.details, exc.headers,
        )
    if isinstance(exc, Http404):
        return error_response(404, 'not_found', 'Ресурс не найден')
    if isinstance(exc, PermissionDenied):
        return error_response(403, 'forbidden', 'Нет прав')
    if isinstance(exc, ValidationError):
        messages = getattr(exc, 'messages', None) or [str(exc)]
        return error_response(
            400, 'validation_error', messages[0],
            {'fields': list(messages)},
        )
    return None
