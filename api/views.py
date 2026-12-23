"""HTTP-вьюхи версионированного API: ``/api/v1/`` и ``/openapi/v1/``.

Вьюхи тонкие: разбирают запрос, вызывают сервис и возвращают JSON контракта.
Любая ошибка (включая 404/405/429/500) приходит как
``{"error": {"code", "message", "details"}}``.
"""

import logging
import mimetypes
import os

from django.http import FileResponse

from api import account_services, chat_services, services
from api.decorators import (
    api_endpoint,
    is_multipart,
    parse_json_body,
    parse_limit,
    parse_payload,
)
from api.errors import ApiError, json_response
from api.serializers import (
    serialize_api_message,
    serialize_bot,
    serialize_user,
)
from chat.models import Message
from chat.utils.cursors import format_poll_cursor
from chat.utils.uploads import image_preview_path
from chat.views.api import _content_disposition_header
from users.ratelimit import clear as clear_rate_limit
from users.ratelimit import hit as hit_rate_limit
from users.ratelimit import peek as peek_rate_limit
from users.tokens import (
    SCOPE_BOTS_MANAGE,
    SCOPE_CHANNELS_MANAGE,
    SCOPE_CHANNELS_READ,
    SCOPE_DEVICES_MANAGE,
    SCOPE_GROUPS_MANAGE,
    SCOPE_GROUPS_READ,
    SCOPE_MESSAGES_READ,
    SCOPE_MESSAGES_WRITE,
    SCOPE_NOTIFICATIONS_READ,
    SCOPE_PROFILE_READ,
)

logger = logging.getLogger('api')

SYSTEM_BASE = '/api/v1'
OPEN_BASE = '/openapi/v1'
LOGIN_USER_LIMIT = 5
LOGIN_USER_PERIOD = 900


def _base_path(request_path):
    return OPEN_BASE if request_path.startswith(OPEN_BASE) else SYSTEM_BASE


def _message_event_id(message, action='created'):
    return f'msg:{message.id}:{action}'


def _context_key(ctx):
    return ctx.key


def _pick_base(request):
    return _base_path(getattr(request, 'path', ''))


def _required_json_payload(request, *, allow_multipart=False):
    return parse_payload(
        request, allow_multipart=allow_multipart, allow_empty=True,
    )


def _conversation_key_from_query(request):
    raw = request.GET.get('conversation_key')
    if not raw:
        raise ApiError(
            400, 'validation_error',
            'Параметр conversation_key обязателен',
            details={'field': 'conversation_key'},
        )
    return raw


def _message_payload(message, viewer, base_path, *, replayed, ctx_key):
    return {
        'message': serialize_api_message(
            message, viewer, base_path=base_path),
        'message_id': str(message.id),
        'conversation_key': ctx_key,
        'cursor': format_poll_cursor(message),
        'event_id': _message_event_id(message, 'created'),
        'replayed': bool(replayed),
    }


# --- Аутентификация и аккаунт ---------------------------------------------

@api_endpoint(methods=['POST'], auth='public', limit=20, period=300)
def auth_login(request):
    payload = parse_json_body(request)
    username = payload.get('username')
    password = payload.get('password')
    normalized = (
        username.strip().lower()[:150]
        if isinstance(username, str) else ''
    )
    key = f'api_login_user:{normalized}'
    if normalized and not peek_rate_limit(key, LOGIN_USER_LIMIT):
        raise ApiError(
            429, 'rate_limited',
            'Слишком много попыток входа. Подождите и попробуйте снова.',
            details={'retry_after_seconds': LOGIN_USER_PERIOD},
            headers={'Retry-After': str(LOGIN_USER_PERIOD)},
        )
    try:
        data = account_services.login_user(username, password, payload)
    except ApiError as exc:
        if exc.code == 'invalid_credentials' and normalized:
            hit_rate_limit(key, LOGIN_USER_LIMIT, LOGIN_USER_PERIOD)
        raise
    if normalized:
        clear_rate_limit(key)
    return json_response(data)


@api_endpoint(
    methods=['POST'], scopes=[], limit=60, period=60, rate_key='api_logout',
)
def auth_logout(request):
    account_services.logout_device(request.api_auth.device)
    return json_response({'revoked': True})


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_PROFILE_READ], limit=120, period=60,
)
def me(request):
    auth = request.api_auth
    user = auth.user
    return json_response({
        'user': serialize_user(user),
        'auth': {
            'kind': auth.kind,
            'scopes': sorted(auth.scopes),
            'device_id': str(auth.device.id) if auth.device else None,
        },
    })


def _bot_me(request):
    user = request.api_auth.user
    owner = user.bot_owner
    return json_response({
        'bot': serialize_bot(user),
        'owner': serialize_user(owner) if owner is not None else None,
        'auth': {
            'kind': 'bot',
            'scopes': ['openapi'],
            'device_id': None,
        },
    })


@api_endpoint(methods=['GET'], auth='bot', limit=120, period=60)
def openapi_me(request):
    return _bot_me(request)


# --- Устройства -----------------------------------------------------------

@api_endpoint(
    methods=['GET', 'POST'],
    scopes=[SCOPE_DEVICES_MANAGE],
    limit=60,
    period=60,
    rate_key='api_devices',
)
def devices(request):
    auth = request.api_auth
    current_id = auth.device.id if auth.device else None
    if request.method == 'GET':
        return json_response({
            'devices': account_services.list_devices(
                auth.user, current_device_id=current_id),
        })
    payload = parse_json_body(request)
    created = account_services.create_device(auth.user, payload)
    return json_response(created, status=201)


@api_endpoint(
    methods=['DELETE'],
    scopes=[SCOPE_DEVICES_MANAGE],
    limit=30,
    period=60,
    rate_key='api_devices',
)
def device_detail(request, device_id):
    auth = request.api_auth
    current_id = auth.device.id if auth.device else None
    device = account_services.revoke_device(
        auth.user, device_id, current_device_id=current_id)
    return json_response({'device': device})


# --- Боты (управление владельцем) ----------------------------------------

@api_endpoint(
    methods=['GET', 'POST'],
    scopes=[SCOPE_BOTS_MANAGE],
    limit=60,
    period=60,
    rate_key='api_bots',
)
def bots(request):
    user = request.api_auth.user
    if request.method == 'GET':
        return json_response({'bots': account_services.list_bots(user)})
    payload = parse_json_body(request)
    created = account_services.create_bot(user, payload)
    return json_response(created, status=201)


@api_endpoint(
    methods=['GET', 'PATCH', 'DELETE'],
    scopes=[SCOPE_BOTS_MANAGE],
    limit=60,
    period=60,
    rate_key='api_bots',
)
def bot_detail(request, bot_id):
    user = request.api_auth.user
    if request.method == 'GET':
        return json_response({'bot': account_services.get_bot(user, bot_id)})
    if request.method == 'PATCH':
        payload = parse_json_body(request)
        bot = account_services.update_bot(user, bot_id, payload)
        return json_response({'bot': bot})
    return json_response(account_services.delete_bot(user, bot_id))


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_BOTS_MANAGE],
    limit=10,
    period=60,
    rate_key='api_bot_rotate_key',
)
def bot_rotate_key(request, bot_id):
    user = request.api_auth.user
    return json_response(account_services.rotate_bot_key(user, bot_id))


# --- Люди и список чатов --------------------------------------------------

def _users_response(request):
    query = request.GET.get('q', '')
    return json_response(chat_services.search_users(request.api_auth.user, query))


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_PROFILE_READ], limit=60, period=60,
)
def users(request):
    return _users_response(request)


@api_endpoint(methods=['GET'], auth='bot', limit=60, period=60)
def openapi_users(request):
    return _users_response(request)


def _conversations_response(request):
    active = request.GET.get('active_conversation_key') or None
    data = chat_services.list_conversations(
        request.api_auth.user, active_key=active)
    return json_response(data)


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_MESSAGES_READ], limit=120, period=60,
)
def conversations(request):
    return _conversations_response(request)


@api_endpoint(methods=['GET'], auth='bot', limit=120, period=60)
def openapi_conversations(request):
    return _conversations_response(request)


# --- Сообщения и вложения -------------------------------------------------

def _send_response(request, *, channel_id=None):
    base = _pick_base(request)
    user = request.api_auth.user
    payload, files = _required_json_payload(request, allow_multipart=True)
    if channel_id is not None:
        conversation_key = f'channel:{channel_id}'
    else:
        conversation_key = payload.get('conversation_key')
        if not isinstance(conversation_key, str) or not conversation_key.strip():
            raise ApiError(
                400, 'validation_error',
                'Поле conversation_key обязательно',
                details={'field': 'conversation_key'},
            )
    message, replayed = services.send_message(
        user, conversation_key, payload, files, base_path=base,
    )
    if message.group_id is not None:
        ctx_key = f'group:{message.group_id}'
    elif message.channel_id is not None:
        ctx_key = f'channel:{message.channel_id}'
    else:
        peer_id = (
            message.receiver_id
            if message.sender_id == user.id else message.sender_id
        )
        ctx_key = f'direct:{peer_id}'
    body = _message_payload(
        message, user, base, replayed=replayed, ctx_key=ctx_key,
    )
    return json_response(body, status=200 if replayed else 201)


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_MESSAGES_WRITE],
    limit=60,
    period=60,
    rate_key='api_send_message',
)
def messages_create(request):
    return _send_response(request)


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_MESSAGES_WRITE],
    limit=30,
    period=60,
    rate_key='api_channel_post',
)
def channel_posts_create(request, channel_id):
    return _send_response(request, channel_id=channel_id)


@api_endpoint(methods=['POST'], auth='bot', limit=60, period=60)
def openapi_messages_create(request):
    return _send_response(request)


@api_endpoint(methods=['POST'], auth='bot', limit=30, period=60)
def openapi_channel_posts_create(request, channel_id):
    return _send_response(request, channel_id=channel_id)


def _sync_response(request):
    base = _pick_base(request)
    user = request.api_auth.user
    conversation_key = _conversation_key_from_query(request)
    limit = parse_limit(request, default=30, maximum=100)
    result = services.sync_messages(
        user, conversation_key, after=request.GET.get('after'),
        limit=limit, base_path=base,
    )
    return json_response({
        'conversation_key': result['ctx'].key,
        'messages': [
            serialize_api_message(message, user, base_path=base)
            for message in result['messages']
        ],
        'cursor': result['cursor'],
        'has_more': result['has_more'],
    })


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_MESSAGES_READ], limit=300, period=60,
)
def messages_sync(request):
    return _sync_response(request)


@api_endpoint(methods=['GET'], auth='bot', limit=300, period=60)
def openapi_messages_sync(request):
    return _sync_response(request)


def _history_response(request):
    base = _pick_base(request)
    user = request.api_auth.user
    conversation_key = _conversation_key_from_query(request)
    limit = parse_limit(request, default=30, maximum=100)
    result = services.list_messages(
        user, conversation_key, before=request.GET.get('before'),
        limit=limit, base_path=base,
    )
    return json_response({
        'conversation_key': result['ctx'].key,
        'messages': [
            serialize_api_message(message, user, base_path=base)
            for message in result['messages']
        ],
        'has_earlier': result['has_earlier'],
        'earlier_cursor': result['earlier_cursor'],
        'latest_cursor': result['latest_cursor'],
    })


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_MESSAGES_READ], limit=120, period=60,
)
def messages_history(request):
    return _history_response(request)


@api_endpoint(methods=['GET'], auth='bot', limit=120, period=60)
def openapi_messages_history(request):
    return _history_response(request)


def _delete_message_response(request, message_id):
    user = request.api_auth.user
    message = services.delete_message(user, message_id)
    return json_response({
        'deleted': True,
        'message_id': str(message.id),
        'event_id': _message_event_id(message, 'deleted'),
    })


@api_endpoint(
    methods=['DELETE'],
    scopes=[SCOPE_MESSAGES_WRITE],
    limit=60,
    period=60,
    rate_key='api_delete_message',
)
def message_detail(request, message_id):
    return _delete_message_response(request, message_id)


@api_endpoint(methods=['DELETE'], auth='bot', limit=60, period=60)
def openapi_message_detail(request, message_id):
    return _delete_message_response(request, message_id)


def _attachment_response(request, message_id):
    user = request.api_auth.user
    try:
        import uuid
        msg_uuid = uuid.UUID(str(message_id))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(404, 'not_found', 'Сообщение не найдено')
    message = Message.objects.filter(
        pk=msg_uuid, is_deleted=False,
    ).select_related('sender', 'receiver').first()
    if message is None:
        raise ApiError(404, 'not_found', 'Сообщение не найдено')
    if not services.user_can_access_message(message, user):
        raise ApiError(403, 'forbidden', 'Нет доступа к вложению')
    if not message.attachment:
        raise ApiError(404, 'attachment_not_found', 'У сообщения нет вложения')

    file_path = (
        message.attachment.path
        if hasattr(message.attachment, 'path')
        else message.attachment.name
    )
    original_name = (
        message.attachment_original_name or os.path.basename(file_path)
    )
    inline = (
        request.GET.get('inline') == '1'
        and message.attachment_type in {'image', 'voice'}
    )
    content_type = None
    if inline:
        content_type, _ = mimetypes.guess_type(original_name)
        if not (content_type or '').startswith(('image/', 'audio/', 'video/')):
            inline = False
            content_type = None

    if inline and request.GET.get('thumb') == '1' and message.attachment_type == 'image':
        try:
            preview = image_preview_path(
                file_path, message.attachment_hash or message.id.hex)
            response = FileResponse(open(preview, 'rb'), content_type='image/jpeg')
            response['Content-Disposition'] = 'inline; filename="preview.jpg"'
            response['X-Content-Type-Options'] = 'nosniff'
            return response
        except (OSError, ValueError):
            logger.exception('Failed to build preview for message %s', message.id)
            raise ApiError(404, 'preview_unavailable', 'Превью недоступно')

    try:
        response = FileResponse(
            open(file_path, 'rb'),
            as_attachment=not inline,
            content_type=content_type,
        )
    except (FileNotFoundError, OSError):
        raise ApiError(404, 'attachment_not_found', 'Файл не найден')
    response['Content-Disposition'] = _content_disposition_header(
        original_name, 'inline' if inline else 'attachment')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@api_endpoint(
    methods=['GET'], scopes=[SCOPE_MESSAGES_READ], limit=120, period=60,
)
def attachment_detail(request, message_id):
    return _attachment_response(request, message_id)


@api_endpoint(methods=['GET'], auth='bot', limit=120, period=60)
def openapi_attachment_detail(request, message_id):
    return _attachment_response(request, message_id)


# --- Уведомления ----------------------------------------------------------

def _notifications_poll_response(request):
    user = request.api_auth.user
    result = services.sync_notifications(user, request.GET.get('since'))
    return json_response({
        'events': result['events'],
        'cursor': result['cursor'],
        **result['summary'],
    })


@api_endpoint(
    methods=['GET'],
    scopes=[SCOPE_NOTIFICATIONS_READ],
    limit=120,
    period=60,
    rate_key='api_notifications_poll',
)
def notifications_poll(request):
    return _notifications_poll_response(request)


@api_endpoint(methods=['GET'], auth='bot', limit=120, period=60)
def openapi_notifications_poll(request):
    return _notifications_poll_response(request)


def _notifications_read_all_response(request):
    result = services.mark_all_notifications_read(request.api_auth.user)
    return json_response(result)


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_NOTIFICATIONS_READ],
    limit=30,
    period=60,
    rate_key='api_notifications_read_all',
)
def notifications_read_all(request):
    return _notifications_read_all_response(request)


@api_endpoint(methods=['POST'], auth='bot', limit=30, period=60)
def openapi_notifications_read_all(request):
    return _notifications_read_all_response(request)


# --- Группы ---------------------------------------------------------------

@api_endpoint(
    methods=['GET', 'POST'],
    scopes=[],
    limit=60,
    period=60,
    rate_key='api_groups_list',
)
def groups(request):
    user = request.api_auth.user
    if request.method == 'GET':
        _require_scope(request, SCOPE_GROUPS_READ)
        return json_response(chat_services.list_groups(user))
    _require_scope(request, SCOPE_GROUPS_MANAGE)
    payload = parse_json_body(request)
    group = chat_services.create_group(user, payload)
    return json_response({'group': group}, status=201)


@api_endpoint(
    methods=['GET', 'PATCH', 'DELETE'],
    scopes=[],
    limit=60,
    period=60,
    rate_key='api_group_detail',
)
def group_detail(request, group_id):
    user = request.api_auth.user
    if request.method == 'GET':
        _require_scope(request, SCOPE_GROUPS_READ)
        return json_response({'group': chat_services.get_group(user, group_id)})
    _require_scope(request, SCOPE_GROUPS_MANAGE)
    if request.method == 'PATCH':
        payload = parse_json_body(request)
        group = chat_services.update_group(user, group_id, payload)
        return json_response({'group': group})
    return json_response(chat_services.delete_group(user, group_id))


def _has_scope(request, scope):
    auth = request.api_auth
    return auth is not None and (
        auth.kind == 'bot' or scope in auth.scopes
    )


def _raise_scope(scopes):
    raise ApiError(
        403, 'insufficient_scope', 'Недостаточно прав у токена',
        details={'required_scopes': sorted(scopes)},
    )


def _require_scope(request, scope):
    if not _has_scope(request, scope):
        _raise_scope([scope])


def _avatar_upload(request):
    if not is_multipart(request):
        raise ApiError(
            415, 'unsupported_media_type',
            'Ожидается Content-Type: multipart/form-data',
        )
    upload = request.FILES.get('avatar')
    if upload is None:
        raise ApiError(
            400, 'validation_error', 'Файл avatar обязателен',
            details={'field': 'avatar'},
        )
    return upload


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_GROUPS_MANAGE],
    limit=10,
    period=60,
    rate_key='api_group_avatar',
)
def group_avatar(request, group_id):
    upload = _avatar_upload(request)
    group = chat_services.set_group_avatar(
        request.api_auth.user, group_id, upload)
    return json_response({'group': group})


@api_endpoint(
    methods=['GET'],
    scopes=[SCOPE_GROUPS_READ],
    limit=120,
    period=60,
    rate_key='api_group_members',
)
def group_members(request, group_id):
    return json_response(chat_services.list_group_members(
        request.api_auth.user, group_id))


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_GROUPS_MANAGE],
    limit=30,
    period=60,
    rate_key='api_group_members_manage',
)
def group_members_add(request, group_id):
    payload = parse_json_body(request)
    member = chat_services.add_group_member(
        request.api_auth.user, group_id, payload)
    return json_response({'member': member}, status=201)


@api_endpoint(
    methods=['PATCH', 'DELETE'],
    scopes=[SCOPE_GROUPS_MANAGE],
    limit=30,
    period=60,
    rate_key='api_group_members_manage',
)
def group_member_detail(request, group_id, user_id):
    user = request.api_auth.user
    if request.method == 'PATCH':
        payload = parse_json_body(request)
        member = chat_services.update_group_member(
            user, group_id, user_id, payload)
        return json_response({'member': member})
    return json_response(chat_services.remove_group_member(
        user, group_id, user_id))


# --- Каналы ---------------------------------------------------------------

@api_endpoint(
    methods=['GET', 'POST'],
    scopes=[],
    limit=60,
    period=60,
    rate_key='api_channels_list',
)
def channels(request):
    user = request.api_auth.user
    if request.method == 'GET':
        _require_scope(request, SCOPE_CHANNELS_READ)
        return json_response(chat_services.list_channels(
            user, request=request))
    _require_scope(request, SCOPE_CHANNELS_MANAGE)
    payload = parse_json_body(request)
    channel = chat_services.create_channel(user, payload, request=request)
    return json_response({'channel': channel}, status=201)


@api_endpoint(
    methods=['GET', 'PATCH', 'DELETE'],
    scopes=[],
    limit=60,
    period=60,
    rate_key='api_channel_detail',
)
def channel_detail(request, channel_id):
    user = request.api_auth.user
    if request.method == 'GET':
        _require_scope(request, SCOPE_CHANNELS_READ)
        return json_response({'channel': chat_services.get_channel(
            user, channel_id, request=request)})
    _require_scope(request, SCOPE_CHANNELS_MANAGE)
    if request.method == 'PATCH':
        payload = parse_json_body(request)
        channel = chat_services.update_channel(
            user, channel_id, payload, request=request)
        return json_response({'channel': channel})
    return json_response(chat_services.delete_channel(user, channel_id))


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_CHANNELS_MANAGE],
    limit=10,
    period=60,
    rate_key='api_channel_avatar',
)
def channel_avatar(request, channel_id):
    upload = _avatar_upload(request)
    channel = chat_services.set_channel_avatar(
        request.api_auth.user, channel_id, upload, request=request)
    return json_response({'channel': channel})


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_CHANNELS_MANAGE],
    limit=30,
    period=60,
    rate_key='api_channel_join',
)
def channel_join(request, channel_id):
    return json_response(chat_services.join_channel(
        request.api_auth.user, channel_id, request=request))


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_CHANNELS_MANAGE],
    limit=30,
    period=60,
    rate_key='api_channel_leave',
)
def channel_leave(request, channel_id):
    return json_response(chat_services.leave_channel(
        request.api_auth.user, channel_id))


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_CHANNELS_MANAGE],
    limit=10,
    period=60,
    rate_key='api_channel_invite',
)
def channel_regenerate_invite(request, channel_id):
    return json_response({'channel': chat_services.regenerate_channel_invite(
        request.api_auth.user, channel_id, request=request)})


@api_endpoint(
    methods=['POST'],
    scopes=[SCOPE_CHANNELS_MANAGE],
    limit=30,
    period=60,
    rate_key='api_channel_join',
)
def channel_join_by_invite(request, token):
    return json_response(chat_services.join_channel_by_invite(
        request.api_auth.user, token, request=request))


@api_endpoint(
    methods=['GET'],
    scopes=[SCOPE_CHANNELS_READ],
    limit=120,
    period=60,
    rate_key='api_channel_members',
)
def channel_members(request, channel_id):
    return json_response(chat_services.list_channel_members(
        request.api_auth.user, channel_id))


# --- JSON-404 для неизвестных путей --------------------------------------

@api_endpoint(auth='public')
def api_not_found(request, rest=''):
    raise ApiError(404, 'not_found', 'Эндпоинт API не найден')
