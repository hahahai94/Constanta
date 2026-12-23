"""WebSocket-слой чатов: имена групп, JSON-события и рассылка.

Сообщения создаются и удаляются обычными HTTP-эндпоинтами. После изменения
слой channels получает только идентификатор сообщения, а каждый consumer
сам загружает его из БД, проверяет права и сериализует JSON под конкретного
получателя. Так персональные данные (своё сообщение, кнопка удаления,
упоминания) не утекают другим участникам, а HTML в события не попадает.
"""

import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from chat.serializers import rewrite_attachment_urls, serialize_message
from chat.utils.cursors import format_poll_cursor

logger = logging.getLogger(__name__)


def direct_chat_group_name(user_a_id, user_b_id):
    low, high = sorted((int(user_a_id), int(user_b_id)))
    return f'chat_direct_{low}_{high}'


def group_chat_group_name(group_id):
    return f'chat_group_{str(group_id).replace("-", "")}'


def channel_chat_group_name(channel_id):
    return f'chat_channel_{str(channel_id).replace("-", "")}'


def conversation_group_name_for_message(message):
    if message.group_id is not None:
        return group_chat_group_name(message.group_id)
    if message.channel_id is not None:
        return channel_chat_group_name(message.channel_id)
    if message.sender_id is not None and message.receiver_id is not None:
        return direct_chat_group_name(message.sender_id, message.receiver_id)
    return ''


def message_belongs_to_user(message, user):
    """Проверяет актуальный доступ пользователя к сообщению."""
    from chat.models import ChannelMember, GroupMember

    if not getattr(user, 'is_authenticated', False):
        return False
    if message.group_id is not None:
        return GroupMember.objects.filter(
            group_id=message.group_id, user_id=user.id,
        ).exists()
    if message.channel_id is not None:
        return ChannelMember.objects.filter(
            channel_id=message.channel_id, user_id=user.id,
        ).exists()
    return message.sender_id == user.id or message.receiver_id == user.id


def serialize_message_for_user(message, user, base_path=None):
    """Сериализует одно сообщение/пост так, как его должен видеть ``user``.

    ``base_path`` (например, ``/api/v1``) переписывает ссылки вложений на
    версионированный API; без него остаются legacy-ссылки ``/download/...``.
    """
    if message.group_id is not None:
        from chat.models import Group, GroupMember
        from chat.utils.group_permissions import (
            annotate_message_deletions,
            group_permissions_for_user,
        )

        membership = getattr(message, '_viewer_membership', None)
        if membership is None:
            membership = GroupMember.objects.filter(
                group_id=message.group_id, user=user).first()
        group = message.group if message.group_id else None
        if group is None:
            group = Group.objects.filter(
                id=message.group_id).only('owner_id').first()
        perms = group_permissions_for_user(
            user, message.group_id, membership=membership,
            owner_id=group.owner_id if group else None,
        )
        if group:
            annotate_message_deletions(
                [message], user, group,
                actor_membership=membership, actor_perms=perms,
            )
    data = serialize_message(message, user)
    if base_path:
        data['attachment'] = rewrite_attachment_urls(
            data.get('attachment'), base_path)
    return data


def build_message_event(message, user):
    """Собирает JSON-событие нового сообщения для конкретного получателя."""
    preview = message.preview_text
    peer_id = None
    if message.receiver_id is not None and message.sender_id is not None:
        peer_id = (
            message.sender_id
            if message.sender_id != user.id
            else message.receiver_id
        )
    return {
        'type': 'message.created',
        'message_id': str(message.id),
        'conversation_key': conversation_key_for_user(message, user),
        'cursor': format_poll_cursor(message),
        'preview': preview,
        'peer_id': peer_id,
        'sender_id': message.sender_id,
        'message': serialize_message_for_user(message, user),
    }


def conversation_key_for_user(message, user):
    if message.group_id is not None:
        return f'group:{message.group_id}'
    if message.channel_id is not None:
        return f'channel:{message.channel_id}'
    if message.sender_id is not None and message.receiver_id is not None:
        peer_id = (
            message.sender_id
            if message.sender_id != user.id
            else message.receiver_id
        )
        return f'direct:{peer_id}'
    return ''


def _group_send(group_name, event):
    if not group_name:
        return
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(group_name, event)
    except Exception:
        # Ошибка транспорта (например, недоступен Redis) не должна ломать
        # отправку сообщения: клиент всё равно получит его через HTTP/polling.
        logger.exception('Failed to broadcast WebSocket event to %s', group_name)


def broadcast_message_created(message):
    _group_send(conversation_group_name_for_message(message), {
        'type': 'chat.message',
        'message_id': str(message.id),
    })
    try:
        from chat import realtime_publish
        realtime_publish.publish_message_created(message)
    except Exception:
        logger.exception(
            'Failed to publish WS v1 message.created for %s', message.id)


def broadcast_message_deleted(message):
    _group_send(conversation_group_name_for_message(message), {
        'type': 'chat.message_deleted',
        'message_id': str(message.id),
    })
    try:
        from chat import realtime_publish
        realtime_publish.publish_message_deleted(message)
    except Exception:
        logger.exception(
            'Failed to publish WS v1 message.deleted for %s', message.id)
