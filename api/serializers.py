"""JSON-модели версионированного API.

Базовые формы сообщений/уведомлений переиспользуют общие сериализаторы
приложения ``chat``, а здесь добавляются только ресурсы API: пользователь,
бот, устройство, группа, канал, участники.
"""

from django.urls import reverse

from chat.serializers import (
    iso_utc,
    rewrite_attachment_urls,
    serialize_channel_post,
    serialize_chat_list,
    serialize_message,
    serialize_notification_event,
    serialize_user_brief,
)
from chat.utils.group_permissions import group_permissions_for_user
from chat.utils.notifications import message_unread_counts
from users.tokens import serialize_device_token


def serialize_user(user):
    """Публичная карточка пользователя/бота (без email)."""
    if user is None:
        return None
    return {
        'id': user.id,
        'username': user.username,
        'display_name': user.get_display_name(),
        'nick': user.nick or '',
        'avatar_url': user.get_avatar_url(),
        'bio': user.bio or '',
        'is_bot': bool(getattr(user, 'is_bot', False)),
        'bot_owner_id': getattr(user, 'bot_owner_id', None),
        'is_online': bool(user.is_online),
        'last_seen': iso_utc(user.last_seen) or None,
        'created_at': iso_utc(user.date_joined),
    }


def serialize_bot(bot, *, owner_id=None):
    return {
        'id': bot.id,
        'username': bot.username,
        'display_name': bot.get_display_name(),
        'nick': bot.nick or '',
        'avatar_url': bot.get_avatar_url(),
        'is_bot': True,
        'is_active': bool(bot.is_active),
        'bot_owner_id': bot.bot_owner_id,
        'api_key_prefix': bot.api_key_prefix or '',
        'has_api_key': bool(bot.api_key_hash),
        'created_at': iso_utc(bot.date_joined),
    }


def serialize_api_message(message, viewer, base_path='/api/v1'):
    data = serialize_message(message, viewer)
    data['attachment'] = rewrite_attachment_urls(
        data.get('attachment'), base_path)
    return data


def serialize_api_channel_post(post, viewer, base_path='/api/v1'):
    data = serialize_channel_post(post, viewer)
    data['attachment'] = rewrite_attachment_urls(
        data.get('attachment'), base_path)
    return data


def serialize_sync_notification_event(group):
    return serialize_notification_event(group)


def serialize_chat_items(chats, active_chat_id=None):
    return serialize_chat_list(chats, active_chat_id)


def serialize_group(group, user, membership=None, permissions=None,
                    unread_count=0, member_count=None):
    if permissions is None:
        permissions = group_permissions_for_user(
            user, group.id, membership=membership,
            owner_id=group.owner_id if hasattr(group, 'owner_id') else None,
        )
    members = (
        member_count if member_count is not None
        else group.members.count()
    )
    return {
        'id': str(group.id),
        'name': group.name,
        'description': group.description or '',
        'owner_id': group.owner_id,
        'avatar_url': group.get_avatar_url(),
        'role': membership.role if membership is not None else None,
        'permissions': sorted(permissions),
        'unread_count': unread_count,
        'member_count': members,
        'created_at': iso_utc(group.created_at),
        'updated_at': iso_utc(group.updated_at),
    }


def serialize_group_member(member, flags=None):
    flags = flags or {}
    return {
        'user': serialize_user_brief(member.user),
        'role': member.role,
        'permissions': sorted(
            set(member.permissions or [])
            & set(getattr(member, 'PERMISSION_KEYS', ()) or ())
        ) if member.role == 'admin' else [],
        'joined_at': iso_utc(member.joined_at),
        'can_manage_role': bool(flags.get('role', False)),
        'can_mute': bool(flags.get('mute', False)),
        'can_remove': bool(flags.get('remove', False)),
    }


def serialize_channel(channel, user, membership=None, unread_count=0,
                      invite_url=None):
    role = membership.role if membership is not None else None
    return {
        'id': str(channel.id),
        'name': channel.name,
        'description': channel.description or '',
        'owner_id': channel.owner_id,
        'avatar_url': channel.get_avatar_url(),
        'is_private': bool(channel.is_private),
        'is_subscribed': membership is not None,
        'role': role,
        'unread_count': unread_count,
        'invite_url': invite_url if role in ('owner', 'admin') else None,
        'created_at': iso_utc(channel.created_at),
        'updated_at': iso_utc(channel.updated_at),
    }


def channel_invite_url(request, channel):
    return request.build_absolute_uri(
        reverse('channel_invite', args=[channel.invite_token]))


def serialize_device(token, current_id=None):
    return serialize_device_token(token, current_id=current_id)


def unread_for(user):
    return message_unread_counts(user)
