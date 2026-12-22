"""JSON-представление чатов для API и WebSocket.

Ответы API больше не содержат готового HTML: веб-клиент строит разметку сам
из этих данных, а сторонние клиенты получают стабильные поля без привязки
к шаблонам Django.
"""

import json
from datetime import timezone as dt_timezone

from django.urls import reverse
from django.utils import timezone

from chat.utils.cursors import format_poll_cursor


def iso_utc(value):
    """ISO-8601 в UTC с суффиксом ``Z``; пустая строка/None для пустого."""
    if not value:
        return ''
    if timezone.is_naive(value):
        value = timezone.make_aware(value, dt_timezone.utc)
    return value.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z')


def _mention_ids(raw):
    """Список id упомянутых пользователей из поля ``Message.mentions``."""
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(values, (list, tuple)):
        return []
    result = []
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number not in result:
            result.append(number)
    return result


def serialize_user_brief(user):
    """Короткая карточка пользователя для сообщений и списков."""
    if user is None:
        return None
    return {
        'id': user.id,
        'username': user.username,
        'display_name': user.get_display_name(),
        'avatar_url': user.get_avatar_url(),
    }


def message_kind(message):
    if message.group_id is not None:
        return 'group'
    if message.channel_id is not None:
        return 'channel'
    return 'direct'


def _serialize_reply(message):
    reply = message.reply_to
    if reply is None:
        return None
    sender = reply.sender
    return {
        'id': str(reply.id),
        'sender_username': sender.username if sender is not None else '',
        'preview': reply.preview_text or '',
        'content': reply.content or '',
        'is_deleted': bool(reply.is_deleted),
    }


def _serialize_attachment(message):
    if not message.attachment:
        return None
    url = reverse('download_attachment', args=[message.id])
    return {
        'type': message.attachment_type or 'none',
        'url': url,
        'download_url': url,
        'inline_url': f'{url}?inline=1',
        'thumb_url': f'{url}?inline=1&thumb=1',
        'original_name': message.attachment_original_name or '',
        'name': message.get_attachment_name() or '',
        'size': message.attachment_size or 0,
    }


def rewrite_attachment_urls(attachment, base_path):
    """Переписывает legacy-ссылки вложения на путь версионированного API."""
    if attachment is None:
        return None
    tail = attachment.get('url') or ''
    marker = '/download/'
    if tail.startswith(marker):
        message_id = tail[len(marker):].strip('/')
        url = f'{base_path}/attachments/{message_id}/'
        return {
            **attachment,
            'url': url,
            'download_url': url,
            'inline_url': f'{url}?inline=1',
            'thumb_url': f'{url}?inline=1&thumb=1',
        }
    return attachment


def _created_labels(message):
    """Метки времени в том же формате, что и шаблоны страницы.

    Клиент не зависит от часового пояса браузера: время уже приведено
    к часовому поясу проекта, как это делает фильтр ``date`` Django.
    """
    if not message.created_at:
        return '', ''
    local = timezone.localtime(message.created_at)
    return local.strftime('%H:%M'), local.strftime('%d.%m.%Y %H:%M')


def serialize_message(message, viewer):
    """Одно сообщение/пост с точки зрения ``viewer``.

    Персональные признаки (своё сообщение, право удалить, упоминание)
    считаются под конкретного получателя, поэтому одни и те же данные
    безопасно рассылать каждому участнику отдельно.
    """
    kind = message_kind(message)
    created_time, created_label = _created_labels(message)
    is_own = bool(viewer is not None and message.sender_id == getattr(viewer, 'id', None))
    mentions = _mention_ids(message.mentions)
    is_mentioned = bool(
        viewer is not None and getattr(viewer, 'id', None) in mentions
    )
    can_delete = kind != 'channel' and (
        bool(getattr(message, 'can_delete', False)) or is_own
    )
    return {
        'id': str(message.id),
        'kind': kind,
        'cursor': format_poll_cursor(message),
        'sender': serialize_user_brief(message.sender),
        'content': message.content or '',
        'created_at': iso_utc(message.created_at),
        'created_time': created_time,
        'created_label': created_label,
        'mentions': mentions,
        'is_mentioned': is_mentioned,
        'is_own': is_own,
        'show_sender': kind == 'group' and not is_own,
        'can_delete': bool(can_delete),
        'preview': message.preview_text or '',
        'reply_to': _serialize_reply(message) if message.reply_to_id else None,
        'attachment': _serialize_attachment(message),
    }


def serialize_channel_post(post, viewer):
    """Пост канала — та же форма сообщения с ``kind='channel'``."""
    return serialize_message(post, viewer)


def serialize_chat_list_item(chat, active_chat_id=None):
    user = chat['user']
    last_message = chat.get('last_message')
    return {
        'user': serialize_user_brief(user),
        'href': f'?user_id={user.id}',
        'conversation_key': f'direct:{user.id}',
        'unread_count': chat.get('unread_count', 0),
        'preview': last_message.preview_text if last_message is not None else '',
        'last_message_id': str(last_message.id) if last_message is not None else None,
        'last_message_at': (
            iso_utc(last_message.created_at) if last_message is not None else None
        ),
        'is_active': (
            active_chat_id not in (None, '') and
            str(active_chat_id) == str(user.id)
        ),
    }


def serialize_chat_list(chats, active_chat_id=None):
    return [
        serialize_chat_list_item(chat, active_chat_id)
        for chat in chats
    ]


def serialize_notification_event(group):
    """Запись уведомления для тостов и обновления счётчиков."""
    count = group.get('unread_count', 0)
    latest_at = group.get('latest_at')
    updated_at = iso_utc(latest_at) if latest_at else ''
    return {
        'id': str(group['id']),
        'event_id': f"{group['id']}:{updated_at or 'initial'}",
        'type': group['notification_type'],
        'conversation_key': group.get('conversation_key', ''),
        'title': group.get('title', ''),
        'message': group.get('message', ''),
        'url': group.get('url', ''),
        'icon': group.get('icon', ''),
        'count': count,
        'unread_count': count,
        'updated_at': updated_at or None,
    }
