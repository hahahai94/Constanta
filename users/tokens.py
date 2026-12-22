"""Авторизация версионированного API: токены устройств и ключи ботов.

Системное API ``/api/v1/`` принимает только Bearer токен устройства,
созданный через ``POST /api/v1/auth/login`` или ``POST /api/v1/me/devices``.
Открытое API ``/openapi/v1/`` принимает только Bearer ключ аккаунта с
``is_bot=True``. Старые сессии и ``User.api_key_hash`` продолжают работать
на legacy-ручках и в веб-интерфейсе до их отдельного переноса.
"""

import hashlib
import secrets
from datetime import timezone as dt_timezone

from django.utils import timezone

from users.models import DeviceToken

DEVICE_TOKEN_PREFIX = 'ctd_'
MAX_TOKEN_LENGTH = 200

SCOPE_PROFILE_READ = 'profile:read'
SCOPE_DEVICES_MANAGE = 'devices:manage'
SCOPE_BOTS_MANAGE = 'bots:manage'
SCOPE_MESSAGES_READ = 'messages:read'
SCOPE_MESSAGES_WRITE = 'messages:write'
SCOPE_GROUPS_READ = 'groups:read'
SCOPE_GROUPS_MANAGE = 'groups:manage'
SCOPE_CHANNELS_READ = 'channels:read'
SCOPE_CHANNELS_MANAGE = 'channels:manage'
SCOPE_NOTIFICATIONS_READ = 'notifications:read'

ALL_SCOPES = (
    SCOPE_PROFILE_READ,
    SCOPE_DEVICES_MANAGE,
    SCOPE_BOTS_MANAGE,
    SCOPE_MESSAGES_READ,
    SCOPE_MESSAGES_WRITE,
    SCOPE_GROUPS_READ,
    SCOPE_GROUPS_MANAGE,
    SCOPE_CHANNELS_READ,
    SCOPE_CHANNELS_MANAGE,
    SCOPE_NOTIFICATIONS_READ,
)
DEFAULT_SCOPES = list(ALL_SCOPES)


def hash_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def generate_device_token():
    """Возвращает ``(секрет, хеш, префикс)``."""
    token = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, hash_token(token), token[:12]


def validate_scopes(values):
    """Проверяет запрошенный набор scopes; ``None`` — все scopes по умолчанию."""
    if values is None:
        return list(DEFAULT_SCOPES)
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise ValueError('scopes должен быть списком строк')
    result = []
    for value in values:
        if not isinstance(value, str) or value not in ALL_SCOPES:
            raise ValueError('Неизвестный scope')
        if value not in result:
            result.append(value)
    if not result:
        raise ValueError('Список scopes не может быть пустым')
    return result


def presented_bearer_token(request):
    """Секрет из ``Authorization: Bearer ...``.

    Пустая строка — заголовок не передан; ``None`` — формат/длина неверны.
    """
    auth = request.META.get('HTTP_AUTHORIZATION', '')
    if auth[:7].lower() != 'bearer ':
        return ''
    token = auth[7:].strip()
    if not token:
        return None
    if len(token) > MAX_TOKEN_LENGTH or '\x00' in token:
        return None
    return token


def user_can_authenticate(user):
    return bool(
        user
        and user.is_active
        and user.banned_at is None
    )


def authenticate_device_token(raw_token, *, scopes=None, update_last_used=True):
    """Находит активный токен устройства.

    Возвращает ``(token_obj, None)`` при успехе или ``(None, code)``, где
    ``code`` — ``invalid_token``, ``token_revoked``, ``token_expired``,
    ``bot_token_forbidden`` или ``account_disabled``.
    """
    if not raw_token:
        return None, 'invalid_token'
    row = (
        DeviceToken.objects
        .select_related('user')
        .filter(token_hash=hash_token(raw_token))
        .first()
    )
    if row is None:
        return None, 'invalid_token'
    if row.user.is_bot:
        return None, 'bot_token_forbidden'
    if row.revoked_at is not None:
        return None, 'token_revoked'
    if row.expires_at is not None and row.expires_at <= timezone.now():
        return None, 'token_expired'
    if not user_can_authenticate(row.user):
        return None, 'account_disabled'
    if scopes is not None:
        required = {scopes} if isinstance(scopes, str) else set(scopes)
        granted = set(row.scopes or [])
        if not required.issubset(granted):
            return None, 'insufficient_scope'
    if update_last_used:
        now = timezone.now()
        DeviceToken.objects.filter(pk=row.pk).update(last_used_at=now)
        row.last_used_at = now
    return row, None


def authenticate_bot_token(raw_token):
    """Находит активного бота по его API-ключу.

    Возвращает ``(user, None)`` или ``(None, code)``.
    """
    if not raw_token:
        return None, 'invalid_token'
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.filter(
        api_key_hash=hash_token(raw_token),
    ).first()
    if user is None:
        return None, 'invalid_token'
    if not user.is_bot:
        return None, 'bot_token_required'
    if not user_can_authenticate(user):
        return None, 'account_disabled'
    return user, None


def serialize_device_token(token, current_id=None, include_id=True):
    data = {
        'id': str(token.id),
        'name': token.name or '',
        'platform': token.platform or '',
        'token_prefix': token.token_prefix,
        'scopes': list(token.scopes or []),
        'created_at': _iso_utc(token.created_at),
        'last_used_at': _iso_utc(token.last_used_at),
        'expires_at': _iso_utc(token.expires_at),
        'revoked_at': _iso_utc(token.revoked_at),
    }
    if include_id and current_id is not None:
        data['is_current'] = str(token.id) == str(current_id)
    return data


def _iso_utc(value):
    if not value:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, dt_timezone.utc)
    return value.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z')
