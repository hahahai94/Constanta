"""Операции версионированного API для аккаунта, устройств и ботов.

Сервис отделён от HTTP-вьюх: возвращает данные либо бросает ``ApiError``.
Токены устройств и ключи ботов выдаются только здесь, чтобы будущая 2FA
могла перехватывать выдачу в одном месте (``issue_device_token``).
"""

import logging
import uuid

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from api.errors import ApiError
from api.serializers import serialize_bot, serialize_device, serialize_user
from chat.serializers import iso_utc
from users.api_keys import generate_api_key
from users.models import (
    DeviceToken,
    NICK_MAX_LENGTH,
    USERNAME_MAX_LENGTH,
    validate_nick,
)
from users.tokens import (
    DEFAULT_SCOPES,
    generate_device_token,
    validate_scopes,
)

User = get_user_model()
logger = logging.getLogger('api')

MAX_DEVICES_PER_USER = 50
MAX_BOTS_PER_USER = 50
MAX_TOKEN_DAYS = 3650


def _disconnect(*, token_hash='', user_id=0, code=4401, reason=''):
    """Просит Go realtime закрыть соединения отозванного токена/бота."""
    try:
        from chat import realtime_publish
        realtime_publish.publish_control_disconnect(
            token_hash=token_hash, user_id=user_id, code=code, reason=reason,
        )
    except Exception:
        logger.warning('Не удалось отправить WS control disconnect',
                       exc_info=True)


def _text(data, field, *, max_length, required=False):
    value = data.get(field, '')
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise ApiError(
            400, 'validation_error', f'{field} должен быть строкой',
            details={'field': field},
        )
    value = value.strip()
    if required and not value:
        raise ApiError(
            400, 'validation_error', f'{field} обязателен',
            details={'field': field},
        )
    if len(value) > max_length:
        raise ApiError(
            400, 'validation_error',
            f'{field}: не более {max_length} символов',
            details={'field': field, 'max_length': max_length},
        )
    return value


def _parse_expires_at(data, *, field='expires_in_days'):
    raw = data.get(field)
    if raw in (None, ''):
        return None
    if isinstance(raw, bool):
        raise ApiError(
            400, 'validation_error', f'{field} должен быть целым числом',
            details={'field': field},
        )
    try:
        days = int(raw)
    except (TypeError, ValueError):
        raise ApiError(
            400, 'validation_error', f'{field} должен быть целым числом',
            details={'field': field},
        )
    if isinstance(raw, float) and not raw.is_integer():
        raise ApiError(
            400, 'validation_error', f'{field} должен быть целым числом',
            details={'field': field},
        )
    if days < 1 or days > MAX_TOKEN_DAYS:
        raise ApiError(
            400, 'validation_error',
            f'{field}: от 1 до {MAX_TOKEN_DAYS}',
            details={'field': field, 'min': 1, 'max': MAX_TOKEN_DAYS},
        )
    return timezone.now() + timezone.timedelta(days=days)


def _scopes_from(data, field='scopes'):
    try:
        return validate_scopes(data.get(field))
    except ValueError as exc:
        raise ApiError(
            400, 'validation_error', str(exc), details={'field': field},
        )


def issue_device_token(
    user,
    *,
    name='',
    platform='',
    scopes=None,
    expires_at=None,
):
    """Создаёт устройство и возвращает ``(device, secret)``.

    Единственное место выпуска токена: сюда позже встанет проверка второго
    фактора, не меняя контракт клиента.
    """
    if getattr(user, 'is_bot', False):
        raise ApiError(
            403, 'bot_token_required',
            'Ботам выдаются только ключи открытого API',
        )
    if not user.is_active or user.banned_at is not None:
        raise ApiError(403, 'account_disabled', 'Аккаунт отключён или заблокирован')
    if DeviceToken.objects.filter(
        user=user, revoked_at__isnull=True,
    ).count() >= MAX_DEVICES_PER_USER:
        raise ApiError(
            409, 'device_limit_reached',
            f'Достигнут лимит устройств ({MAX_DEVICES_PER_USER})',
        )
    secret, digest, prefix = generate_device_token()
    device = DeviceToken.objects.create(
        user=user,
        name=name,
        platform=platform,
        token_hash=digest,
        token_prefix=prefix,
        scopes=list(DEFAULT_SCOPES if scopes is None else scopes),
        expires_at=expires_at,
    )
    return device, secret


def login_user(username, password, payload):
    """Проверяет пароль и выдаёт токен устройства.

    Боты и забаненные аккаунты не проходят: ``authenticate`` использует
    ``CustomAuthBackend.user_can_authenticate``, где бот запрещён. Пароль
    бота, даже если он когда-то был задан, не даёт сессию.
    """
    if not isinstance(username, str) or not isinstance(password, str):
        raise ApiError(
            400, 'validation_error',
            'username и password должны быть строками',
        )
    username = username.strip()
    if not username or not password:
        raise ApiError(
            400, 'validation_error', 'Укажите username и password',
        )
    if len(username) > 150 or len(password) > 256:
        raise ApiError(
            400, 'validation_error', 'Слишком длинный username или password',
        )
    user = authenticate(username=username, password=password)
    if user is None or getattr(user, 'is_bot', False):
        # Одинаковый ответ для несуществующего, забаненного и бота.
        raise ApiError(401, 'invalid_credentials', 'Неверный логин или пароль')

    scopes = _scopes_from(payload)
    expires_at = _parse_expires_at(payload)
    with transaction.atomic():
        device, secret = issue_device_token(
            user,
            name=_text(payload, 'device_name', max_length=100),
            platform=_text(payload, 'platform', max_length=32),
            scopes=scopes,
            expires_at=expires_at,
        )
        DeviceToken.objects.filter(pk=device.pk).update(
            last_used_at=timezone.now(),
        )
        device.last_used_at = timezone.now()
    return {
        'token': secret,
        'token_type': 'Bearer',
        'scopes': list(device.scopes),
        'expires_at': iso_utc(device.expires_at) or None,
        'device': serialize_device(device, current_id=device.id),
        'user': serialize_user(user),
    }


def list_devices(user, *, current_device_id=None):
    rows = list(
        DeviceToken.objects.filter(user=user)
        .order_by('-created_at')[:MAX_DEVICES_PER_USER]
    )
    return [serialize_device(row, current_id=current_device_id) for row in rows]


def create_device(user, payload):
    scopes = _scopes_from(payload)
    expires_at = _parse_expires_at(payload)
    device, secret = issue_device_token(
        user,
        name=_text(payload, 'name', max_length=100),
        platform=_text(payload, 'platform', max_length=32),
        scopes=scopes,
        expires_at=expires_at,
    )
    return {'device': serialize_device(device), 'token': secret}


def _parse_uuid(raw, code='not_found', message='Устройство не найдено'):
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(404, code, message)


def revoke_device(user, device_id, *, current_device_id=None):
    token_id = _parse_uuid(device_id)
    device = DeviceToken.objects.filter(pk=token_id, user=user).first()
    if device is None:
        raise ApiError(404, 'not_found', 'Устройство не найдено')
    if device.revoked_at is None:
        device.revoked_at = timezone.now()
        device.save(update_fields=['revoked_at'])
    _disconnect(token_hash=device.token_hash, reason='token_revoked')
    return serialize_device(device, current_id=current_device_id)


def logout_device(device):
    if device is None:
        return
    if device.revoked_at is None:
        device.revoked_at = timezone.now()
        device.save(update_fields=['revoked_at'])
    _disconnect(token_hash=device.token_hash, reason='token_revoked')


# --- Боты -----------------------------------------------------------------

def _validate_bot_username(raw):
    if not isinstance(raw, str):
        raise ApiError(
            400, 'validation_error', 'username должен быть строкой',
            details={'field': 'username'},
        )
    username = raw.strip()
    if len(username) < 5 or len(username) > USERNAME_MAX_LENGTH:
        raise ApiError(
            400, 'validation_error',
            f'username: от 5 до {USERNAME_MAX_LENGTH} символов',
            details={'field': 'username'},
        )
    try:
        UnicodeUsernameValidator()(username)
    except ValidationError as exc:
        raise ApiError(
            400, 'validation_error', exc.messages[0],
            details={'field': 'username'},
        )
    if User.objects.filter(username=username).exists():
        raise ApiError(
            409, 'username_taken', 'Это имя пользователя уже занято',
            details={'field': 'username'},
        )
    return username


def _validate_display_name(raw):
    if raw in (None, ''):
        return None
    if not isinstance(raw, str):
        raise ApiError(
            400, 'validation_error', 'display_name должен быть строкой',
            details={'field': 'display_name'},
        )
    nick = raw.strip()
    if not nick:
        return None
    if len(nick) > NICK_MAX_LENGTH:
        raise ApiError(
            400, 'validation_error',
            f'display_name: не более {NICK_MAX_LENGTH} символов',
            details={'field': 'display_name'},
        )
    try:
        validate_nick(nick)
    except ValidationError as exc:
        raise ApiError(
            400, 'validation_error', exc.messages[0],
            details={'field': 'display_name'},
        )
    if User.objects.filter(nick=nick).exists():
        raise ApiError(
            409, 'nick_taken', 'Этот ник уже занят',
            details={'field': 'display_name'},
        )
    return nick


def _parse_int_id(raw, code, message):
    if isinstance(raw, bool):
        raise ApiError(404, code, message)
    try:
        return int(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(404, code, message)


def _owned_bot(user, bot_id):
    bot_pk = _parse_int_id(bot_id, 'not_found', 'Бот не найден')
    bot = User.objects.filter(
        pk=bot_pk, is_bot=True, bot_owner=user,
    ).first()
    if bot is None:
        raise ApiError(404, 'not_found', 'Бот не найден')
    return bot


def list_bots(user):
    bots = User.objects.filter(
        is_bot=True, bot_owner=user,
    ).order_by('username')[:MAX_BOTS_PER_USER]
    return [serialize_bot(bot) for bot in bots]


def create_bot(user, payload):
    if getattr(user, 'is_bot', False):
        raise ApiError(403, 'forbidden', 'Бот не может создавать ботов')
    if User.objects.filter(is_bot=True, bot_owner=user).count() >= MAX_BOTS_PER_USER:
        raise ApiError(
            409, 'bot_limit_reached',
            f'Достигнут лимит ботов ({MAX_BOTS_PER_USER})',
        )
    username = _validate_bot_username(payload.get('username'))
    display_name = _validate_display_name(payload.get('display_name'))
    bio = _text(payload, 'bio', max_length=500)
    token, digest, prefix = generate_api_key()
    try:
        with transaction.atomic():
            bot = User(
                username=username,
                nick=display_name,
                bio=bio,
                is_bot=True,
                bot_owner=user,
                api_key_hash=digest,
                api_key_prefix=prefix,
            )
            bot.set_unusable_password()
            bot.save()
    except IntegrityError:
        raise ApiError(409, 'username_taken', 'Это имя пользователя уже занято')
    return {'bot': serialize_bot(bot), 'api_key': token}


def get_bot(user, bot_id):
    return serialize_bot(_owned_bot(user, bot_id))


def update_bot(user, bot_id, payload):
    bot = _owned_bot(user, bot_id)
    update_fields = []
    if 'display_name' in payload:
        bot.nick = _validate_display_name(payload.get('display_name'))
        update_fields.append('nick')
    if 'bio' in payload:
        bot.bio = _text(payload, 'bio', max_length=500)
        update_fields.append('bio')
    if 'is_active' in payload:
        value = payload.get('is_active')
        if not isinstance(value, bool):
            raise ApiError(
                400, 'validation_error', 'is_active должен быть boolean',
                details={'field': 'is_active'},
            )
        bot.is_active = value
        update_fields.append('is_active')
    if update_fields:
        bot.save(update_fields=update_fields)
    if 'is_active' in payload and not bot.is_active:
        _disconnect(user_id=bot.id, code=4403, reason='bot_disabled')
    return serialize_bot(bot)


def delete_bot(user, bot_id):
    bot = _owned_bot(user, bot_id)
    bot_pk = bot.pk
    bot.delete()
    _disconnect(user_id=bot_pk, code=4401, reason='bot_deleted')
    return {'deleted': True, 'id': str(bot_id)}


def rotate_bot_key(user, bot_id):
    bot = _owned_bot(user, bot_id)
    token, digest, prefix = generate_api_key()
    bot.api_key_hash = digest
    bot.api_key_prefix = prefix
    bot.save(update_fields=['api_key_hash', 'api_key_prefix'])
    _disconnect(user_id=bot.id, code=4401, reason='bot_key_rotated')
    return {'bot': serialize_bot(bot), 'api_key': token}
