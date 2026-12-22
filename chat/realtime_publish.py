"""Публикация событий WebSocket v1 в Redis для Go realtime-сервиса.

Django остаётся источником HTTP-мутаций и владельцем схемы БД: после
коммита изменения он собирает персонализированные конверты
``{event_id, type, ts, data}`` и отправляет их в Redis pub/sub
(``constanta:events``). Go-сервис проверяет подписки/токены и доставляет
события клиентам ``/ws/v1/``.

Для resume сообщений дополнительно ведётся короткий журнал на чат и
пользователя (Redis list с TTL). Ошибки Redis никогда не ломают HTTP:
клиенты догоняют состояние через ``messages/sync`` и ``notifications/poll``.
"""

import json
import logging

from django.conf import settings
from django.utils import timezone

from chat.realtime import (
    conversation_key_for_user,
    serialize_message_for_user,
)
from chat.serializers import iso_utc, serialize_notification_event
from chat.utils.cursors import format_poll_cursor

logger = logging.getLogger(__name__)

EVENTS_CHANNEL = 'constanta:events'
LOG_KEY_TEMPLATE = 'constanta:ws:log:{user_id}:{conversation_key}'
_redis_client = None
_redis_url = None


def _ws_redis_url():
    return getattr(settings, 'WS_REDIS_URL', 'redis://127.0.0.1:6379/0')


def get_redis():
    global _redis_client, _redis_url
    url = _ws_redis_url()
    if _redis_client is None or _redis_url != url:
        import redis

        _redis_client = redis.Redis.from_url(
            url, socket_timeout=2, socket_connect_timeout=2,
            decode_responses=True,
        )
        _redis_url = url
    return _redis_client


def reset_client():
    """Сбрасывает кэш клиента (используется в тестах/при смене URL)."""
    global _redis_client, _redis_url
    _redis_client = None
    _redis_url = None


def _events_enabled():
    return bool(getattr(settings, 'WS_EVENTS_ENABLED', False))


def _log_key(user_id, conversation_key):
    return LOG_KEY_TEMPLATE.format(
        user_id=int(user_id), conversation_key=conversation_key,
    )


def _publish_items(items):
    """Отправляет пачку ``(record, log_info)`` в Redis одним pipeline.

    ``log_info`` (необязательно) — ``dict(user_id, conversation_key,
    cursor)`` для журнала resume (только message.created/deleted).
    Никогда не бросает исключение наружу.
    """
    if not items or not _events_enabled():
        return 0
    max_len = int(getattr(settings, 'WS_EVENT_LOG_MAX', 200))
    ttl = int(getattr(settings, 'WS_EVENT_LOG_TTL', 86400))
    published = 0
    try:
        client = get_redis()
        pipe = client.pipeline(transaction=False)
        for record, log_info in items:
            payload = json.dumps(
                record, ensure_ascii=False, separators=(',', ':'),
            )
            pipe.publish(EVENTS_CHANNEL, payload)
            published += 1
            if log_info:
                key = _log_key(
                    log_info['user_id'], log_info['conversation_key'],
                )
                entry = json.dumps(
                    {
                        'event': record['event'],
                        'cursor': log_info.get('cursor') or '',
                    },
                    ensure_ascii=False, separators=(',', ':'),
                )
                pipe.lpush(key, entry)
                pipe.ltrim(key, 0, max_len - 1)
                pipe.expire(key, ttl)
        pipe.execute()
    except Exception:
        logger.warning('Не удалось опубликовать WS v1 события в Redis',
                       exc_info=True)
        return 0
    return published


def _reload_message(message):
    from chat.models import Message

    return (
        Message.objects
        .select_related(
            'sender', 'receiver', 'group', 'channel',
            'reply_to', 'reply_to__sender', 'reply_to__receiver',
        )
        .filter(pk=message.pk)
        .first()
    )


def _active_users(ids):
    from django.contrib.auth import get_user_model

    if not ids:
        return []
    User = get_user_model()
    return list(
        User.objects.filter(
            id__in=set(ids), is_active=True, banned_at__isnull=True,
        )
    )


def _message_recipient_users(message):
    from chat.models import ChannelMember, GroupMember

    if message.group_id is not None:
        ids = GroupMember.objects.filter(
            group_id=message.group_id,
        ).values_list('user_id', flat=True)
        return _active_users(ids)
    if message.channel_id is not None:
        ids = ChannelMember.objects.filter(
            channel_id=message.channel_id,
        ).values_list('user_id', flat=True)
        return _active_users(ids)
    ids = [pid for pid in (message.sender_id, message.receiver_id) if pid]
    return _active_users(ids)


def _api_base_path(user):
    return '/openapi/v1' if getattr(user, 'is_bot', False) else '/api/v1'


def _message_created_data(message, user, base_path=None):
    preview = message.preview_text
    peer_id = None
    if (
        user is not None
        and message.receiver_id is not None
        and message.sender_id is not None
    ):
        peer_id = (
            message.sender_id
            if message.sender_id != user.id
            else message.receiver_id
        )
    return {
        'conversation_key': conversation_key_for_user(message, user),
        'message_id': str(message.id),
        'cursor': format_poll_cursor(message),
        'preview': preview,
        'peer_id': peer_id,
        'sender_id': message.sender_id,
        'message': serialize_message_for_user(
            message, user, base_path=base_path,
        ),
    }


def _public_channel(message):
    if message.channel_id is None:
        return None
    from chat.models import Channel

    channel = message.channel
    if channel is None:
        channel = Channel.objects.filter(pk=message.channel_id).first()
    if channel is None or channel.is_private:
        return None
    return channel


def publish_message_created(message):
    """Вещает ``message.created`` по WS-контракту v1 (JSON-конверт)."""
    if not _events_enabled():
        return 0
    message = _reload_message(message)
    if message is None:
        return 0
    ts = iso_utc(timezone.now())
    items = []
    recipient_ids = []
    for user in _message_recipient_users(message):
        data = _message_created_data(
            message, user, base_path=_api_base_path(user),
        )
        event = {
            'event_id': f'msg:{message.id}:created',
            'type': 'message.created',
            'ts': ts,
            'data': data,
        }
        items.append((
            {
                'target_user_id': user.id,
                'audience': 'user',
                'event': event,
            },
            {
                'user_id': user.id,
                'conversation_key': data['conversation_key'],
                'cursor': data['cursor'],
            },
        ))
        recipient_ids.append(user.id)
    channel = _public_channel(message)
    if channel is not None:
        data = _message_created_data(
            message, None, base_path='/api/v1',
        )
        event = {
            'event_id': f'msg:{message.id}:created',
            'type': 'message.created',
            'ts': ts,
            'data': data,
        }
        items.append((
            {
                'target_user_id': 0,
                'audience': 'conversation',
                'event': event,
                'exclude_user_ids': recipient_ids,
            },
            None,
        ))
    return _publish_items(items)


def publish_message_deleted(message):
    """Вещает ``message.deleted`` тем, у кого есть доступ к чату."""
    if not _events_enabled():
        return 0
    message = _reload_message(message)
    if message is None:
        return 0
    now = timezone.now()
    ts = iso_utc(now)
    # Для журнала resume удаление упорядочивается по времени самого
    # удаления (а не создания сообщения): иначе событие удаления старого
    # сообщения ломало бы сравнение с клиентским курсором `after`.
    cursor = f'{iso_utc(now)}|{message.id}'
    items = []
    recipient_ids = []
    for user in _message_recipient_users(message):
        data = {
            'conversation_key': conversation_key_for_user(message, user),
            'message_id': str(message.id),
        }
        event = {
            'event_id': f'msg:{message.id}:deleted',
            'type': 'message.deleted',
            'ts': ts,
            'data': data,
        }
        items.append((
            {
                'target_user_id': user.id,
                'audience': 'user',
                'event': event,
            },
            {
                'user_id': user.id,
                'conversation_key': data['conversation_key'],
                'cursor': cursor,
            },
        ))
        recipient_ids.append(user.id)
    channel = _public_channel(message)
    if channel is not None:
        data = {
            'conversation_key': f'channel:{channel.id}',
            'message_id': str(message.id),
        }
        event = {
            'event_id': f'msg:{message.id}:deleted',
            'type': 'message.deleted',
            'ts': ts,
            'data': data,
        }
        items.append((
            {
                'target_user_id': 0,
                'audience': 'conversation',
                'event': event,
                'exclude_user_ids': recipient_ids,
            },
            None,
        ))
    return _publish_items(items)


def _notification_event(note, ts):
    latest_at = note.updated_at or note.created_at
    updated_iso = iso_utc(latest_at)
    data = serialize_notification_event({
        'id': note.id,
        'notification_type': note.notification_type,
        'conversation_key': note.conversation_key or '',
        'title': note.title,
        'message': note.message,
        'url': note.url or '',
        'icon': note.get_icon(),
        'latest_at': latest_at,
        'unread_count': note.unread_count or 1,
    })
    return {
        'event_id': f'notification:{note.id}:{updated_iso}',
        'type': 'notification.created',
        'ts': ts,
        'data': data,
    }


def publish_notifications(notifications):
    """Публикует ``notification.created`` адресно каждому получателю."""
    if not _events_enabled():
        return 0
    ts = iso_utc(timezone.now())
    items = []
    for note in notifications:
        event = _notification_event(note, ts)
        items.append((
            {
                'target_user_id': note.user_id,
                'audience': 'user',
                'event': event,
            },
            None,
        ))
    return _publish_items(items)


def publish_notifications_by_ids(ids):
    from users.models import Notification

    ids = list(ids or [])
    if not ids:
        return 0
    notes = list(Notification.objects.filter(id__in=ids))
    return publish_notifications(notes)


def publish_notifications_query(**filters):
    """Повторно читает подходящие уведомления и публикует их (on_commit)."""
    from users.models import Notification

    notes = list(Notification.objects.filter(**filters))
    return publish_notifications(notes)


def publish_control_disconnect(*, token_hash='', user_id=0, code=4401,
                               reason=''):
    """Просит Go-сервис закрыть соединения отозванного токена/аккаунта."""
    control = {
        'action': 'disconnect',
        'token_hash': token_hash or '',
        'user_id': int(user_id or 0),
        'code': int(code),
        'reason': reason or '',
    }
    record = {'control': control}
    return _publish_items([(record, None)])
