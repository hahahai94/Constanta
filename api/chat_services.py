"""Операции версионированного API для чатов, групп и каналов."""

import logging
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.urls import reverse

from api.errors import ApiError
from api.serializers import (
    channel_invite_url,
    serialize_channel,
    serialize_group,
    serialize_group_member,
    serialize_user,
)
from chat.models import (
    Channel,
    ChannelMember,
    DirectConversation,
    Group,
    GroupMember,
)
from chat.serializers import iso_utc, serialize_user_brief
from chat.utils import normalize_conversation_name, normalize_description
from chat.utils.group_permissions import (
    group_permissions_for_user,
    member_action_flags,
    normalize_permissions,
)
from chat.utils.notifications import (
    mark_conversation_read,
    message_unread_counts,
)
from chat.utils.peers import visible_direct_peer
from chat.utils.uploads import normalize_avatar

logger = logging.getLogger('api')
User = get_user_model()

CHAT_LIST_LIMIT = 100
DISCOVER_LIST_LIMIT = 100


def _parse_uuid(raw, *, code='not_found', message='Ресурс не найден'):
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(404, code, message)


def _validation_message(exc, fallback='Некорректные данные'):
    messages = getattr(exc, 'messages', None)
    return messages[0] if messages else fallback


def _bool_field(data, field, default=None):
    if field not in data:
        return default
    value = data.get(field)
    if not isinstance(value, bool):
        raise ApiError(
            400, 'validation_error', f'{field} должен быть boolean',
            details={'field': field},
        )
    return value


def _str_field(data, field, *, max_length, default=''):
    value = data.get(field, default)
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise ApiError(
            400, 'validation_error', f'{field} должен быть строкой',
            details={'field': field},
        )
    value = value.strip()
    if len(value) > max_length:
        raise ApiError(
            400, 'validation_error',
            f'{field}: не более {max_length} символов',
            details={'field': field},
        )
    return value


# --- Список чатов ----------------------------------------------------------

def _conversation_item(
    *, kind, target_id, key, title, avatar_url, unread_count,
    last_message, peer=None, role=None, permissions=None,
    active_key=None,
):
    return {
        'conversation_key': key,
        'kind': kind,
        'id': str(target_id),
        'title': title,
        'avatar_url': avatar_url,
        'direct_peer': serialize_user_brief(peer) if peer is not None else None,
        'role': role,
        'permissions': sorted(permissions) if permissions else [],
        'unread_count': unread_count,
        'last_message_id': str(last_message.id) if last_message else None,
        'last_message_preview': (
            last_message.preview_text if last_message is not None else ''
        ),
        'last_message_at': (
            iso_utc(last_message.created_at) if last_message is not None else None
        ),
        'is_active': bool(active_key and active_key == key),
        '_last_at': last_message.created_at if last_message is not None else None,
    }


def list_conversations(user, *, active_key=None):
    """Единый список доступных чатов: личные, группы и каналы."""
    unread = message_unread_counts(user)
    items = []

    direct_rows = list(
        DirectConversation.objects.filter(
            Q(user_low=user) | Q(user_high=user),
            last_message__isnull=False,
            last_at__isnull=False,
        )
        .select_related('last_message', 'last_message__sender', 'user_low', 'user_high')
        .order_by('-last_at', '-last_message_id')[:CHAT_LIST_LIMIT]
    )
    for row in direct_rows:
        peer = row.user_high if row.user_low_id == user.id else row.user_low
        key = f'direct:{peer.id}'
        items.append(_conversation_item(
            kind='direct', target_id=peer.id, key=key,
            title=peer.get_display_name(), avatar_url=peer.get_avatar_url(),
            unread_count=unread.get(key, 0), last_message=row.last_message,
            peer=peer, active_key=active_key,
        ))

    memberships = list(
        GroupMember.objects.filter(user=user)
        .select_related('group')
        .order_by('group__name')[:CHAT_LIST_LIMIT]
    )
    for membership in memberships:
        group = membership.group
        last_message = (
            group.messages.filter(is_deleted=False)
            .order_by('-created_at', '-id').first()
        )
        key = f'group:{group.id}'
        items.append(_conversation_item(
            kind='group', target_id=group.id, key=key,
            title=group.name, avatar_url=group.get_avatar_url(),
            unread_count=unread.get(key, 0), last_message=last_message,
            role=membership.role,
            permissions=group_permissions_for_user(
                user, group.id, membership=membership, owner_id=group.owner_id,
            ),
            active_key=active_key,
        ))

    channel_memberships = list(
        ChannelMember.objects.filter(user=user)
        .select_related('channel')
        .order_by('channel__name')[:CHAT_LIST_LIMIT]
    )
    for membership in channel_memberships:
        channel = membership.channel
        last_message = (
            channel.messages.filter(is_deleted=False)
            .order_by('-created_at', '-id').first()
        )
        key = f'channel:{channel.id}'
        items.append(_conversation_item(
            kind='channel', target_id=channel.id, key=key,
            title=channel.name, avatar_url=channel.get_avatar_url(),
            unread_count=unread.get(key, 0), last_message=last_message,
            role=membership.role, active_key=active_key,
        ))

    items.sort(key=lambda item: (
        item['_last_at'] is not None,
        item['_last_at'].timestamp() if item['_last_at'] is not None else 0,
        item['title'].lower(),
    ), reverse=True)
    for item in items:
        item.pop('_last_at', None)
    return {
        'items': items,
        'unread_total': sum(item['unread_count'] for item in items),
    }


def search_users(user, query):
    q = (query or '').strip()[:100]
    base = User.objects.filter(
        is_active=True, banned_at__isnull=True,
    ).exclude(pk=getattr(user, 'pk', None))
    if q:
        base = base.filter(Q(username__icontains=q) | Q(nick__icontains=q))
    rows = list(base.order_by('username')[:50])
    return {
        'users': [serialize_user(row) for row in rows],
    }


# --- Группы ----------------------------------------------------------------

def _group_or_404(group_id):
    group_uuid = _parse_uuid(group_id, message='Группа не найдена')
    group = Group.objects.filter(pk=group_uuid).first()
    if group is None:
        raise ApiError(404, 'not_found', 'Группа не найдена')
    return group


def _group_membership(group, user):
    return GroupMember.objects.filter(group=group, user=user).first()


def _require_group_member(group, user):
    membership = _group_membership(group, user)
    if membership is None:
        raise ApiError(403, 'forbidden', 'Вы не участник этой группы')
    return membership


def _group_perms(group, user, membership=None):
    return group_permissions_for_user(
        user, group.id, membership=membership, owner_id=group.owner_id,
    )


def _group_payload(group, user, membership=None, *, member_count=None):
    membership = membership or _group_membership(group, user)
    unread = message_unread_counts(user).get(f'group:{group.id}', 0)
    return serialize_group(
        group, user, membership=membership,
        unread_count=unread, member_count=member_count,
    )


def list_groups(user):
    memberships = list(
        GroupMember.objects.filter(user=user)
        .select_related('group')
        .annotate(members_count=Count('group__members'))
        .order_by('group__name')[:CHAT_LIST_LIMIT]
    )
    unread = message_unread_counts(user)
    items = []
    for membership in memberships:
        items.append(serialize_group(
            membership.group, user, membership=membership,
            unread_count=unread.get(f'group:{membership.group_id}', 0),
            member_count=getattr(membership, 'members_count', None),
        ))
    return {'groups': items}


def get_group(user, group_id):
    group = _group_or_404(group_id)
    membership = _require_group_member(group, user)
    return _group_payload(group, user, membership)


def create_group(user, payload):
    name_raw = payload.get('name', '')
    if not isinstance(name_raw, str):
        raise ApiError(
            400, 'validation_error', 'name должен быть строкой',
            details={'field': 'name'},
        )
    description_raw = payload.get('description', '')
    if not isinstance(description_raw, str):
        raise ApiError(
            400, 'validation_error', 'description должен быть строкой',
            details={'field': 'description'},
        )
    try:
        name = normalize_conversation_name(name_raw)
        description = normalize_description(description_raw)
    except ValidationError as exc:
        raise ApiError(400, 'validation_error', _validation_message(exc))
    if Group.objects.filter(owner=user).count() >= settings.MAX_GROUPS_PER_USER:
        raise ApiError(
            409, 'group_limit_reached',
            f'Достигнут лимит групп ({settings.MAX_GROUPS_PER_USER})',
        )
    with transaction.atomic():
        group = Group.objects.create(
            name=name, description=description, owner=user,
        )
        membership = GroupMember.objects.create(
            group=group, user=user, role='owner',
        )
    return _group_payload(group, user, membership, member_count=1)


def update_group(user, group_id, payload):
    group = _group_or_404(group_id)
    membership = _require_group_member(group, user)
    perms = _group_perms(group, user, membership)
    if 'edit_group' not in perms:
        raise ApiError(403, 'forbidden', 'Нет прав на изменение группы')
    updates = []
    if 'name' in payload:
        raw = payload.get('name')
        if not isinstance(raw, str):
            raise ApiError(
                400, 'validation_error', 'name должен быть строкой',
                details={'field': 'name'},
            )
        try:
            group.name = normalize_conversation_name(raw)
        except ValidationError as exc:
            raise ApiError(400, 'validation_error', _validation_message(exc))
        updates.append('name')
    if 'description' in payload:
        raw = payload.get('description', '')
        if raw is None:
            raw = ''
        if not isinstance(raw, str):
            raise ApiError(
                400, 'validation_error', 'description должен быть строкой',
                details={'field': 'description'},
            )
        try:
            group.description = normalize_description(raw)
        except ValidationError as exc:
            raise ApiError(400, 'validation_error', _validation_message(exc))
        updates.append('description')
    remove_avatar = _bool_field(payload, 'remove_avatar', False)
    if remove_avatar and group.avatar:
        old = group.avatar
        old_name = old.name
        old_storage = old.storage
        group.avatar = None
        updates.extend(['avatar', 'updated_at'])
        group.save(update_fields=updates)
        try:
            old_storage.delete(old_name)
        except Exception:
            logger.exception('Failed to delete old group avatar %s', old_name)
    elif updates:
        updates.append('updated_at')
        group.save(update_fields=updates)
    else:
        group.save(update_fields=['updated_at'])
    return _group_payload(group, user, membership)


def _store_avatar(instance, upload):
    try:
        normalize_avatar(upload)
    except ValidationError as exc:
        raise ApiError(400, 'invalid_avatar', _validation_message(exc))
    old = instance.avatar
    old_name = old.name if old else ''
    old_storage = old.storage if old else None
    instance.avatar = upload
    instance.save(update_fields=['avatar', 'updated_at'])
    current_name = instance.avatar.name if instance.avatar else ''
    if old_name and old_name != current_name and old_storage is not None:
        try:
            old_storage.delete(old_name)
        except Exception:
            logger.exception('Failed to delete old avatar %s', old_name)


def set_group_avatar(user, group_id, upload):
    group = _group_or_404(group_id)
    membership = _require_group_member(group, user)
    if 'edit_group' not in _group_perms(group, user, membership):
        raise ApiError(403, 'forbidden', 'Нет прав на изменение группы')
    if upload is None:
        raise ApiError(400, 'validation_error', 'Файл avatar обязателен')
    _store_avatar(group, upload)
    return _group_payload(group, user, membership)


def delete_group(user, group_id):
    group = _group_or_404(group_id)
    if group.owner_id != user.id:
        raise ApiError(403, 'forbidden', 'Удалить группу может только владелец')
    group.delete()
    return {'deleted': True, 'id': str(group_id)}


def _flag_map(user, group, actor_perms, member):
    return member_action_flags(user, group, actor_perms, member)


def list_group_members(user, group_id):
    group = _group_or_404(group_id)
    membership = _require_group_member(group, user)
    actor_perms = _group_perms(group, user, membership)
    members = list(
        GroupMember.objects.filter(group=group)
        .select_related('user')
        .order_by('-role', 'user__username')
    )
    return {
        'members': [
            serialize_group_member(
                member, _flag_map(user, group, actor_perms, member),
            )
            for member in members
        ],
    }


def _resolve_target_user(payload):
    user_id = payload.get('user_id')
    username = payload.get('username')
    if user_id not in (None, ''):
        if isinstance(user_id, bool):
            raise ApiError(400, 'validation_error', 'user_id должен быть числом')
        try:
            pk = int(user_id)
        except (TypeError, ValueError):
            raise ApiError(400, 'validation_error', 'user_id должен быть числом')
        target = User.objects.filter(pk=pk).first()
    elif isinstance(username, str) and username.strip():
        target = User.objects.filter(username=username.strip()).first()
    else:
        raise ApiError(
            400, 'validation_error', 'Укажите user_id или username',
        )
    if target is None or not target.is_active or target.banned_at is not None:
        raise ApiError(404, 'not_found', 'Пользователь не найден или заблокирован')
    return target


def add_group_member(user, group_id, payload):
    group = _group_or_404(group_id)
    actor_membership = _require_group_member(group, user)
    actor_perms = _group_perms(group, user, actor_membership)
    if 'add_members' not in actor_perms:
        raise ApiError(403, 'forbidden', 'Нет прав добавлять участников')
    target = _resolve_target_user(payload)
    with transaction.atomic():
        locked = Group.objects.select_for_update().filter(pk=group.pk).first()
        if locked is None:
            raise ApiError(404, 'not_found', 'Группа не найдена')
        max_members = getattr(settings, 'MAX_GROUP_MEMBERS', 500)
        if GroupMember.objects.filter(group=locked).count() >= max_members:
            raise ApiError(
                409, 'group_full',
                f'Достигнут лимит участников группы ({max_members})',
            )
        if GroupMember.objects.filter(group=locked, user=target).exists():
            raise ApiError(409, 'already_member', 'Пользователь уже в группе')
        member = GroupMember.objects.create(
            group=locked, user=target, role='member',
        )
    member = GroupMember.objects.select_related('user').get(pk=member.pk)
    return serialize_group_member(
        member, _flag_map(user, locked, actor_perms, member),
    )


def _target_group_member(group, user_id):
    try:
        pk = int(user_id)
    except (TypeError, ValueError):
        raise ApiError(404, 'not_found', 'Участник не найден')
    target_user = User.objects.filter(pk=pk).first()
    if target_user is None:
        raise ApiError(404, 'not_found', 'Участник не найден')
    member = GroupMember.objects.filter(
        group=group, user=target_user,
    ).select_related('user').first()
    return target_user, member


def remove_group_member(user, group_id, target_user_id):
    group = _group_or_404(group_id)
    actor_membership = _require_group_member(group, user)
    actor_perms = _group_perms(group, user, actor_membership)
    if 'remove_members' not in actor_perms:
        raise ApiError(403, 'forbidden', 'Нет прав исключать участников')
    target_user, target_membership = _target_group_member(
        group, target_user_id)
    if target_membership is None:
        raise ApiError(404, 'not_found', 'Участник не найден в группе')
    if target_user.id == group.owner_id:
        raise ApiError(400, 'validation_error', 'Владельца нельзя исключить')
    if actor_membership.role != 'owner' and target_membership.role not in (
        'member', 'muted',
    ):
        raise ApiError(403, 'forbidden', 'Нельзя исключить администратора')
    mark_conversation_read(target_user, f'group:{group.id}')
    target_membership.delete()
    return {'removed': True, 'user_id': target_user.id}


def update_group_member(user, group_id, target_user_id, payload):
    group = _group_or_404(group_id)
    actor_membership = _require_group_member(group, user)
    actor_perms = _group_perms(group, user, actor_membership)
    if 'manage_roles' not in actor_perms:
        raise ApiError(403, 'forbidden', 'Нет прав управлять ролями')
    target_user, membership = _target_group_member(group, target_user_id)
    if membership is None:
        raise ApiError(404, 'not_found', 'Участник не найден в группе')
    if target_user.id == group.owner_id:
        raise ApiError(
            400, 'validation_error', 'Нельзя менять роль владельца')
    if target_user.id == user.id:
        raise ApiError(400, 'validation_error', 'Нельзя менять свою роль')

    new_role = payload.get('role', membership.role)
    allowed_roles = [
        value for value, _ in GroupMember.ROLE_CHOICES if value != 'owner'
    ]
    if new_role not in allowed_roles:
        raise ApiError(400, 'validation_error', 'Недопустимая роль')

    requested_perms = None
    if 'permissions' in payload:
        try:
            requested_perms = normalize_permissions(payload.get('permissions'))
        except ValueError as exc:
            raise ApiError(400, 'validation_error', str(exc))

    actor_is_owner = group.owner_id == user.id
    target_perms = (
        set(membership.permissions or []) & set(GroupMember.PERMISSION_KEYS)
    )
    if not actor_is_owner:
        if membership.role == 'admin' and not (target_perms <= actor_perms):
            raise ApiError(
                403, 'forbidden',
                'Недостаточно прав для изменения этого администратора',
            )
        if new_role == 'admin':
            wanted = (
                set(requested_perms)
                if requested_perms is not None else set(actor_perms)
            )
            if not (wanted <= actor_perms):
                raise ApiError(
                    403, 'forbidden',
                    'Нельзя выдать права, которых нет у вас',
                )
        if (
            membership.role == 'muted'
            and new_role != 'muted'
            and 'mute_members' not in actor_perms
        ):
            raise ApiError(
                403, 'forbidden', 'Нет прав разблокировать участника')
        if new_role == 'muted' and 'mute_members' not in actor_perms:
            raise ApiError(
                403, 'forbidden', 'Нет прав блокировать участников')

    if new_role == 'admin':
        if requested_perms is None:
            if actor_is_owner:
                membership.permissions = list(GroupMember.PERMISSION_KEYS)
            else:
                membership.permissions = sorted(
                    set(actor_perms) & set(GroupMember.PERMISSION_KEYS))
        else:
            membership.permissions = requested_perms
    else:
        membership.permissions = []
    membership.role = new_role
    membership.save(update_fields=['role', 'permissions'])
    return serialize_group_member(
        membership, _flag_map(user, group, actor_perms, membership),
    )


# --- Каналы ----------------------------------------------------------------

def _channel_or_404(channel_id):
    channel_uuid = _parse_uuid(channel_id, message='Канал не найден')
    channel = Channel.objects.filter(pk=channel_uuid).first()
    if channel is None:
        raise ApiError(404, 'not_found', 'Канал не найден')
    return channel


def _channel_membership(channel, user):
    return ChannelMember.objects.filter(channel=channel, user=user).first()


def _channel_invite(request, channel, membership):
    if request is None or membership is None:
        return None
    if membership.role not in ('owner', 'admin'):
        return None
    return channel_invite_url(request, channel)


def _channel_payload(channel, user, membership, *, request=None):
    unread = message_unread_counts(user).get(f'channel:{channel.id}', 0)
    return serialize_channel(
        channel, user, membership=membership, unread_count=unread,
        invite_url=_channel_invite(request, channel, membership),
    )


def list_channels(user, *, request=None):
    memberships = list(
        ChannelMember.objects.filter(user=user)
        .select_related('channel')
        .order_by('channel__name')[:CHAT_LIST_LIMIT]
    )
    unread = message_unread_counts(user)
    subscribed = []
    subscribed_ids = set()
    for membership in memberships:
        subscribed_ids.add(membership.channel_id)
        subscribed.append(serialize_channel(
            membership.channel, user, membership=membership,
            unread_count=unread.get(f'channel:{membership.channel_id}', 0),
            invite_url=_channel_invite(request, membership.channel, membership),
        ))
    discover_rows = list(
        Channel.objects.filter(is_private=False)
        .exclude(id__in=subscribed_ids)
        .order_by('name')[:DISCOVER_LIST_LIMIT]
    )
    discover = [
        serialize_channel(channel, user, membership=None)
        for channel in discover_rows
    ]
    return {'subscribed': subscribed, 'discover': discover}


def get_channel(user, channel_id, *, request=None):
    channel = _channel_or_404(channel_id)
    membership = _channel_membership(channel, user)
    if channel.is_private and membership is None:
        raise ApiError(403, 'forbidden', 'Это приватный канал')
    return _channel_payload(channel, user, membership, request=request)


def create_channel(user, payload, *, request=None):
    name_raw = payload.get('name', '')
    if not isinstance(name_raw, str):
        raise ApiError(
            400, 'validation_error', 'name должен быть строкой',
            details={'field': 'name'},
        )
    desc_raw = payload.get('description', '')
    if desc_raw is None:
        desc_raw = ''
    if not isinstance(desc_raw, str):
        raise ApiError(
            400, 'validation_error', 'description должен быть строкой',
            details={'field': 'description'},
        )
    is_private = _bool_field(payload, 'is_private', False)
    try:
        name = normalize_conversation_name(name_raw)
        description = normalize_description(desc_raw)
    except ValidationError as exc:
        raise ApiError(400, 'validation_error', _validation_message(exc))
    if Channel.objects.filter(owner=user).count() >= settings.MAX_CHANNELS_PER_USER:
        raise ApiError(
            409, 'channel_limit_reached',
            f'Достигнут лимит каналов ({settings.MAX_CHANNELS_PER_USER})',
        )
    with transaction.atomic():
        channel = Channel.objects.create(
            name=name, description=description, owner=user,
            is_private=is_private,
        )
        membership = ChannelMember.objects.create(
            channel=channel, user=user, role='owner',
        )
    return _channel_payload(channel, user, membership, request=request)


def update_channel(user, channel_id, payload, *, request=None):
    channel = _channel_or_404(channel_id)
    membership = _channel_membership(channel, user)
    if membership is None or membership.role not in ('owner', 'admin'):
        raise ApiError(403, 'forbidden', 'Нет прав на изменение канала')
    updates = []
    if 'name' in payload:
        raw = payload.get('name')
        if not isinstance(raw, str):
            raise ApiError(
                400, 'validation_error', 'name должен быть строкой',
                details={'field': 'name'},
            )
        try:
            channel.name = normalize_conversation_name(raw)
        except ValidationError as exc:
            raise ApiError(400, 'validation_error', _validation_message(exc))
        updates.append('name')
    if 'description' in payload:
        raw = payload.get('description', '')
        if raw is None:
            raw = ''
        if not isinstance(raw, str):
            raise ApiError(
                400, 'validation_error', 'description должен быть строкой',
                details={'field': 'description'},
            )
        try:
            channel.description = normalize_description(raw)
        except ValidationError as exc:
            raise ApiError(400, 'validation_error', _validation_message(exc))
        updates.append('description')
    if 'is_private' in payload:
        channel.is_private = _bool_field(payload, 'is_private')
        updates.append('is_private')
    remove_avatar = _bool_field(payload, 'remove_avatar', False)
    if remove_avatar and channel.avatar:
        old = channel.avatar
        old_name = old.name
        old_storage = old.storage
        channel.avatar = None
        updates.extend(['avatar', 'updated_at'])
        channel.save(update_fields=updates)
        try:
            old_storage.delete(old_name)
        except Exception:
            logger.exception('Failed to delete old channel avatar %s', old_name)
    elif updates:
        updates.append('updated_at')
        channel.save(update_fields=updates)
    else:
        channel.save(update_fields=['updated_at'])
    return _channel_payload(channel, user, membership, request=request)


def set_channel_avatar(user, channel_id, upload, *, request=None):
    channel = _channel_or_404(channel_id)
    membership = _channel_membership(channel, user)
    if membership is None or membership.role not in ('owner', 'admin'):
        raise ApiError(403, 'forbidden', 'Нет прав на изменение канала')
    if upload is None:
        raise ApiError(400, 'validation_error', 'Файл avatar обязателен')
    _store_avatar(channel, upload)
    return _channel_payload(channel, user, membership, request=request)


def delete_channel(user, channel_id):
    channel = _channel_or_404(channel_id)
    if channel.owner_id != user.id:
        raise ApiError(403, 'forbidden', 'Удалить канал может только владелец')
    channel.delete()
    return {'deleted': True, 'id': str(channel_id)}


def join_channel(user, channel_id, *, request=None):
    channel = _channel_or_404(channel_id)
    if channel.is_private:
        raise ApiError(
            403, 'invite_required', 'Это приватный канал — нужно приглашение')
    membership, created = ChannelMember.objects.get_or_create(
        channel=channel, user=user, defaults={'role': 'subscriber'},
    )
    return {
        'joined': created,
        'channel': _channel_payload(channel, user, membership, request=request),
    }


def join_channel_by_invite(user, token, *, request=None):
    token_uuid = _parse_uuid(token, message='Приглашение не найдено')
    channel = Channel.objects.filter(invite_token=token_uuid).first()
    if channel is None:
        raise ApiError(404, 'not_found', 'Приглашение не найдено')
    membership, created = ChannelMember.objects.get_or_create(
        channel=channel, user=user, defaults={'role': 'subscriber'},
    )
    return {
        'joined': created,
        'channel': _channel_payload(channel, user, membership, request=request),
    }


def leave_channel(user, channel_id):
    channel = _channel_or_404(channel_id)
    if channel.owner_id == user.id:
        raise ApiError(
            400, 'validation_error', 'Владелец не может покинуть канал')
    membership = _channel_membership(channel, user)
    if membership is not None:
        mark_conversation_read(user, f'channel:{channel.id}')
        membership.delete()
    return {'left': True, 'channel_id': str(channel.id)}


def regenerate_channel_invite(user, channel_id, *, request=None):
    channel = _channel_or_404(channel_id)
    if channel.owner_id != user.id:
        raise ApiError(
            403, 'forbidden', 'Перевыпустить приглашение может только владелец')
    channel.invite_token = uuid.uuid4()
    channel.save(update_fields=['invite_token', 'updated_at'])
    membership = _channel_membership(channel, user)
    return _channel_payload(channel, user, membership, request=request)


def list_channel_members(user, channel_id):
    channel = _channel_or_404(channel_id)
    membership = _channel_membership(channel, user)
    if channel.is_private and membership is None:
        raise ApiError(403, 'forbidden', 'Это приватный канал')
    members = list(
        ChannelMember.objects.filter(channel=channel)
        .select_related('user')
        .order_by('-role', 'user__username')
    )
    return {
        'members': [
            {
                'user': serialize_user_brief(item.user),
                'role': item.role,
                'joined_at': iso_utc(item.joined_at) or None,
                'is_self': item.user_id == user.id,
            }
            for item in members
        ],
    }
