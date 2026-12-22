"""Служебные HTTP-ручки для внутренних сервисов (не публичный API).

``/internal/ws-auth/`` вызывает Go realtime-сервис, когда клиент
подключается к ``/ws/v1/`` с cookie сессии Django (режим миграции).
Проверка сессии и метки пароля целиком остаётся в Django, поэтому смена
пароля/выход/бан действуют так же, как в legacy WebSocket.
"""

import hmac
import json
from importlib import import_module

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.http import JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

User = get_user_model()


def _error(status, code, message):
    return JsonResponse(
        {'error': {'code': code, 'message': message, 'details': {}}},
        status=status,
    )


@csrf_exempt
@require_POST
def ws_auth(request):
    expected = str(getattr(settings, 'WS_INTERNAL_SECRET', '') or '')
    supplied = request.headers.get('X-Internal-Token', '')
    if not expected or not supplied or not hmac.compare_digest(
            supplied.encode('utf-8'), expected.encode('utf-8')):
        return _error(403, 'forbidden', 'Нет доступа')

    try:
        payload = json.loads((request.body or b'{}').decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return _error(400, 'invalid_json', 'Некорректный JSON')
    if not isinstance(payload, dict):
        return _error(400, 'invalid_json', 'Ожидался JSON-объект')

    session_key = payload.get('sessionid')
    if not isinstance(session_key, str) or not session_key:
        return _error(401, 'unauthorized', 'Нет сессии')

    try:
        store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
        data = store.load()
    except Exception:
        data = None
    if not isinstance(data, dict) or not data:
        return _error(401, 'unauthorized', 'Сессия недействительна')

    try:
        user = User.objects.filter(pk=data.get(SESSION_KEY)).first()
    except (TypeError, ValueError):
        user = None
    if user is None or getattr(user, 'is_bot', False):
        return _error(401, 'unauthorized', 'Сессия недействительна')
    if not user.is_active or user.banned_at is not None:
        return _error(403, 'forbidden', 'Аккаунт отключён или заблокирован')

    session_hash = data.get(HASH_SESSION_KEY) or ''
    if not session_hash or not constant_time_compare(
            str(session_hash), user.get_session_auth_hash()):
        return _error(401, 'unauthorized', 'Сессия недействительна')

    return JsonResponse({
        'user_id': user.id,
        'display_name': user.get_display_name(),
        'is_bot': False,
    })
