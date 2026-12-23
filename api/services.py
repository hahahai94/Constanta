"""Бизнес-операции версионированного API.

Сервисный слой не знает про HTTP-ответы: он возвращает данные или бросает
``ApiError``. Благодаря этому одинаковые операции используют и системное
API ``/api/v1/``, и открытое API ботов ``/openapi/v1/``.
"""

import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from api.errors import ApiError
from chat.models import (
    Channel,
    ChannelMember,
    Group,
    GroupMember,
    Message,
    MessageClientRequest,
)
from chat.realtime import (
    broadcast_message_created,
    broadcast_message_deleted,
)
from chat.serializers import iso_utc, serialize_notification_event
from chat.utils import (
    create_notifications,
    parse_mentions,
)
from chat.utils.cursors import format_poll_cursor, parse_poll_cursor
from chat.utils.group_permissions import (
    annotate_message_deletions,
    can_delete_message,
    group_permissions_for_user,
)
from chat.utils.history import _apply_before
from chat.utils.notifications import (
    adjust_notifications_after_message_delete,
    conversation_key_for_message,
    mark_conversation_read,
    notification_groups,
    notify_message_recipients,
    unread_summary,
)
from chat.utils.peers import visible_direct_peer
from chat.utils.uploads import normalize_upload
from users.models import Notification

logger = logging.getLogger('api')
User = get_user_model()

CLIENT_KEY_RE = re.compile(r'^[A-Za-z0-9._:-]{8,64}$')
CLIENT_KEY_TTL_HOURS = 24
CLIENT_KEY_MAX_PER_USER = 200
MESSAGE_RELATED_FIELDS = ('sender', 'receiver', 'reply_to', 'reply_to__sender')


@dataclass
class ConversationContext:
    kind: str
    key: str
    target_id: object
    peer: object = None
    group: object = None
    channel: object = None
    membership: object = None
    permissions: frozenset = frozenset()


def parse_conversation_key(raw):
    if not isinstance(raw, str) or ':' not in raw:
        raise ApiError(
            400, 'invalid_conversation_key',
            'conversation_key должен иметь вид direct:<id>, group:<uuid> '
            'или channel:<uuid>',
        )
    kind, value = raw.split(':', 1)
    kind = kind.strip().lower()
    value = value.strip()
    if kind == 'direct':
        try:
            peer_id = int(value)
        except (TypeError, ValueError):
            raise ApiError(
                400, 'invalid_conversation_key',
                'Некорректный идентификатор собеседника',
            )
        if peer_id <= 0:
            raise ApiError(
                400, 'invalid_conversation_key',
                'Некорректный идентификатор собеседника',
            )
        return 'direct', peer_id
    if kind in ('group', 'channel'):
        try:
            target_id = uuid.UUID(value)
        except (TypeError, ValueError, AttributeError):
            raise ApiError(
                400, 'invalid_conversation_key',
                f'Некорректный идентификатор {kind}',
            )
        return kind, target_id
    raise ApiError(
        400, 'invalid_conversation_key', 'Неизвестный тип чата')


def resolve_conversation(user, raw_key, *, for_write=False):
    kind, target_id = parse_conversation_key(raw_key)
    if kind == 'direct':
        peer = visible_direct_peer(user, target_id)
        if peer is None:
            raise ApiError(404, 'not_found', 'Собеседник не найден')
        return ConversationContext(
            kind='direct', key=f'direct:{peer.id}', target_id=peer.id,
            peer=peer,
        )

    if kind == 'group':
        group = Group.objects.filter(id=target_id).first()
        if group is None:
            raise ApiError(404, 'not_found', 'Группа не найдена')
        membership = GroupMember.objects.filter(
            group=group, user=user,
        ).first()
        if membership is None:
            raise ApiError(403, 'forbidden', 'Вы не участник этой группы')
        if for_write and membership.role == 'muted':
            raise ApiError(
                403, 'forbidden', 'Вы заблокированы в этой группе')
        permissions = frozenset(group_permissions_for_user(
            user, group.id, membership=membership,
            owner_id=group.owner_id,
        ))
        return ConversationContext(
            kind='group', key=f'group:{group.id}', target_id=group.id,
            group=group, membership=membership,
            permissions=permissions,
        )

    channel = Channel.objects.filter(id=target_id).first()
    if channel is None:
        raise ApiError(404, 'not_found', 'Канал не найден')
    membership = ChannelMember.objects.filter(
        channel=channel, user=user,
    ).first()
    if channel.is_private and membership is None:
        raise ApiError(403, 'forbidden', 'Это приватный канал')
    if for_write and (
        membership is None or membership.role not in ('owner', 'admin')
    ):
        raise ApiError(403, 'forbidden', 'Нет прав на публикацию в канале')
    return ConversationContext(
        kind='channel', key=f'channel:{channel.id}', target_id=channel.id,
        channel=channel, membership=membership,
    )


def parse_client_key(raw):
    if raw is None:
        return ''
    if not isinstance(raw, str):
        return None
    key = raw.strip()
    if not key:
        return ''
    if not CLIENT_KEY_RE.match(key):
        return None
    return key


def _replay_client_message(user, client_key, ctx):
    if not client_key:
        return None
    row = (
        MessageClientRequest.objects
        .select_related(
            'message', 'message__sender', 'message__receiver',
            'message__reply_to', 'message__reply_to__sender',
        )
        .filter(user=user, client_key=client_key)
        .first()
    )
    if row is None:
        return None
    message = row.message
    if message.is_deleted:
        raise ApiError(
            409, 'client_key_conflict',
            'client_key уже использован для удалённого сообщения',
        )
    if ctx.kind == 'direct':
        matches = (
            message.sender_id == user.id
            and message.receiver_id == ctx.peer.id
            and message.group_id is None
            and message.channel_id is None
        )
    elif ctx.kind == 'group':
        matches = message.group_id == ctx.group.id
    else:
        matches = message.channel_id == ctx.channel.id
    if not matches:
        raise ApiError(
            409, 'client_key_conflict',
            'client_key уже использован для другого чата',
        )
    return message


def _remember_client_message(user, client_key, message):
    if not client_key:
        return
    MessageClientRequest.objects.create(
        user=user, client_key=client_key, message=message,
    )
    cutoff = timezone.now() - timezone.timedelta(hours=CLIENT_KEY_TTL_HOURS)
    MessageClientRequest.objects.filter(created_at__lt=cutoff).delete()
    extra_ids = list(
        MessageClientRequest.objects.filter(user=user)
        .order_by('-created_at')
        .values_list('id', flat=True)[CLIENT_KEY_MAX_PER_USER:]
    )
    if extra_ids:
        MessageClientRequest.objects.filter(id__in=extra_ids).delete()


def _validate_attachment(attachment):
    original_name = attachment.name
    try:
        attachment_type, extension = normalize_upload(attachment)
    except ValidationError as exc:
        message = exc.messages[0] if exc.messages else 'Недопустимый файл'
        raise ApiError(400, 'invalid_attachment', message)
    attachment.name = f'upload{extension}'
    return attachment_type, original_name


def _parse_reply(message_id, ctx, user):
    if message_id in (None, ''):
        return None
    try:
        reply_uuid = uuid.UUID(str(message_id))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(
            400, 'invalid_reply_to', 'reply_to_id должен быть UUID')
    reply = (
        Message.objects
        .select_related(*MESSAGE_RELATED_FIELDS)
        .filter(id=reply_uuid, is_deleted=False)
        .first()
    )
    if reply is None:
        raise ApiError(400, 'invalid_reply_to', 'Сообщение для ответа не найдено')
    if ctx.kind == 'direct':
        ids = {user.id, ctx.peer.id}
        belongs = (
            reply.group_id is None
            and reply.channel_id is None
            and reply.sender_id in ids
            and reply.receiver_id in ids
        )
    elif ctx.kind == 'group':
        belongs = (
            reply.group_id == ctx.group.id and reply.channel_id is None)
    else:
        belongs = reply.channel_id == ctx.channel.id
    if not belongs:
        raise ApiError(
            400, 'invalid_reply_to', 'Сообщение для ответа из другого чата')
    return reply


def _process_mentions(msg, actor, content, ctx, receiver):
    if ctx.kind == 'direct':
        mentioned_ids = parse_mentions(content, group=None, receiver=receiver)
        mention_title = 'Упоминание'
        mention_text = f'{actor.username} упомянул вас: {content[:50]}'
        mention_url = f'/ ?user_id={actor.id}'.replace('/ ', '/')
    elif ctx.kind == 'group':
        mentioned_ids = parse_mentions(content, group=ctx.group)
        mention_title = 'Упоминание'
        mention_text = f'{actor.username} упомянул вас: {content[:50]}'
        mention_url = f'/group/{ctx.group.id}/'
    else:
        mentioned_ids = parse_mentions(content, channel=ctx.channel)
        mention_title = 'Упоминание в канале'
        mention_text = (
            f'{actor.username} упомянул вас в канале: {content[:50]}')
        mention_url = f'/channel/{ctx.channel.id}/'
    if not mentioned_ids:
        return
    msg.mentions = json.dumps(mentioned_ids)
    msg.save(update_fields=['mentions'])
    recipients = list(
        User.objects.filter(id__in=mentioned_ids).exclude(pk=actor.pk)
    )
    create_notifications(
        recipients,
        'mention',
        mention_title,
        mention_text,
        url=mention_url,
        related_message=msg,
        conversation_key=lambda mentioned_user: conversation_key_for_message(
            msg, mentioned_user),
    )


def send_message(user, raw_conversation_key, payload, files=None, *,
                 base_path='/api/v1'):
    """Отправляет сообщение/пост. Возвращает ``(message, replayed)``."""
    ctx = resolve_conversation(user, raw_conversation_key, for_write=True)
    content = payload.get('content', '')
    if content is None:
        content = ''
    if not isinstance(content, str):
        raise ApiError(
            400, 'validation_error', 'content должен быть строкой',
            details={'field': 'content'},
        )
    content = content.strip()

    client_key = parse_client_key(payload.get('client_key'))
    if client_key is None:
        raise ApiError(
            400, 'invalid_client_key',
            'client_key: 8–64 символов [A-Za-z0-9._:-]',
        )
    replayed = _replay_client_message(user, client_key, ctx)
    if replayed is not None:
        return replayed, True

    max_chars = settings.MAX_MESSAGE_LENGTH
    if len(content) > max_chars:
        raise ApiError(
            400, 'message_too_long',
            f'Слишком длинное сообщение (макс. {max_chars})',
            details={'max_length': max_chars},
        )

    files = files or {}
    attachment = files.get('attachment') if hasattr(files, 'get') else None
    if not content and not attachment:
        raise ApiError(400, 'empty_message', 'Пустое сообщение')

    attachment_type = 'none'
    attachment_original_name = ''
    if attachment is not None:
        attachment_type, attachment_original_name = _validate_attachment(
            attachment)

    reply_msg = _parse_reply(payload.get('reply_to_id'), ctx, user)

    receiver = ctx.peer if ctx.kind == 'direct' else None
    group_obj = ctx.group if ctx.kind == 'group' else None
    channel_obj = ctx.channel if ctx.kind == 'channel' else None

    try:
        with transaction.atomic():
            msg = Message.objects.create(
                sender=user,
                receiver=receiver,
                group=group_obj,
                channel=channel_obj,
                content=content,
                attachment=attachment,
                attachment_type=attachment_type,
                attachment_original_name=attachment_original_name,
                reply_to=reply_msg,
            )
            if content:
                try:
                    with transaction.atomic():
                        _process_mentions(
                            msg, user, content, ctx, receiver)
                except ApiError:
                    raise
                except Exception:
                    logger.exception(
                        'Failed to process mentions for message %s', msg.id)

            if ctx.kind == 'direct':
                recipient_ids = [receiver.id]
            elif ctx.kind == 'group':
                recipient_ids = list(
                    GroupMember.objects.filter(group=group_obj)
                    .values_list('user_id', flat=True)
                )
            else:
                recipient_ids = list(
                    ChannelMember.objects.filter(channel=channel_obj)
                    .values_list('user_id', flat=True)
                )
            notify_message_recipients(msg, recipient_ids)
            _remember_client_message(user, client_key, msg)
            transaction.on_commit(
                lambda message=msg: broadcast_message_created(message))
        return msg, False
    except ApiError:
        raise
    except IntegrityError:
        replayed = _replay_client_message(user, client_key, ctx)
        if replayed is not None:
            return replayed, True
        logger.exception('Failed to create message')
        raise ApiError(500, 'internal_error', 'Ошибка сервера')
    except Exception:
        logger.exception('Failed to create message')
        raise ApiError(500, 'internal_error', 'Ошибка сервера')


def _message_queryset_for(ctx, user):
    queryset = Message.objects.filter(is_deleted=False)
    if ctx.kind == 'direct':
        queryset = queryset.filter(
            Q(sender=user, receiver=ctx.peer)
            | Q(sender=ctx.peer, receiver=user)
        ).filter(group__isnull=True, channel__isnull=True)
    elif ctx.kind == 'group':
        queryset = queryset.filter(group=ctx.group)
    else:
        queryset = queryset.filter(channel=ctx.channel)
    return queryset


def _annotate_messages(messages, ctx, user):
    messages = list(messages)
    if ctx.kind == 'group':
        annotate_message_deletions(
            messages, user, ctx.group,
            actor_membership=ctx.membership,
            actor_perms=set(ctx.permissions),
        )
    return messages


def _cursor_or_error(raw, field='cursor'):
    if raw in (None, ''):
        return None
    try:
        return parse_poll_cursor(raw)
    except ValueError:
        raise ApiError(
            400, 'invalid_cursor', 'Некорректный курсор',
            details={'field': field},
        )


def _after_filter(queryset, cursor):
    dt, msg_id = cursor
    if msg_id is not None:
        return queryset.filter(
            Q(created_at__gt=dt) | Q(created_at=dt, id__gt=msg_id))
    return queryset.filter(created_at__gt=dt)


def _before_filter(queryset, cursor):
    dt, msg_id = cursor
    if msg_id is not None:
        return queryset.filter(
            Q(created_at__lt=dt) | Q(created_at=dt, id__lt=msg_id))
    return queryset.filter(created_at__lt=dt)


def _mark_read_if_needed(user, ctx):
    if ctx.kind == 'channel' and ctx.membership is None:
        return
    try:
        mark_conversation_read(user, ctx.key)
    except Exception:
        logger.exception('Failed to mark conversation %s read', ctx.key)


def list_messages(user, raw_conversation_key, *, before=None, limit=30,
                  base_path='/api/v1'):
    """Страница истории: старые сообщения до ``before``, по возрастанию."""
    ctx = resolve_conversation(user, raw_conversation_key)
    before_cursor = _cursor_or_error(before, 'before')
    queryset = _message_queryset_for(ctx, user).select_related(
        *MESSAGE_RELATED_FIELDS)
    if before_cursor is not None:
        queryset = _before_filter(queryset, before_cursor)
    rows = list(queryset.order_by('-created_at', '-id')[:limit + 1])
    has_earlier = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    rows = _annotate_messages(rows, ctx, user)
    if rows:
        _mark_read_if_needed(user, ctx)
    earlier_cursor = (
        format_poll_cursor(rows[0]) if has_earlier and rows else None
    )
    latest_cursor = format_poll_cursor(rows[-1]) if rows else None
    return {
        'ctx': ctx,
        'messages': rows,
        'has_earlier': has_earlier,
        'earlier_cursor': earlier_cursor,
        'latest_cursor': latest_cursor,
    }


def sync_messages(user, raw_conversation_key, *, after=None, limit=30,
                  base_path='/api/v1'):
    """Delta-sync сообщений новее ``after``. Без ``after`` — хвост чата."""
    ctx = resolve_conversation(user, raw_conversation_key)
    after_cursor = _cursor_or_error(after, 'after')
    queryset = _message_queryset_for(ctx, user).select_related(
        *MESSAGE_RELATED_FIELDS)
    if after_cursor is not None:
        queryset = _after_filter(queryset, after_cursor)
        rows = list(queryset.order_by('created_at', 'id')[:limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
    else:
        rows = list(
            queryset.order_by('-created_at', '-id')[:limit]
        )
        rows.reverse()
        has_more = False
    rows = _annotate_messages(rows, ctx, user)
    if rows:
        _mark_read_if_needed(user, ctx)
    cursor = format_poll_cursor(rows[-1]) if rows else (after or '')
    return {
        'ctx': ctx,
        'messages': rows,
        'cursor': cursor,
        'has_more': has_more,
    }


def delete_message(user, message_id):
    try:
        msg_uuid = uuid.UUID(str(message_id))
    except (TypeError, ValueError, AttributeError):
        raise ApiError(400, 'validation_error', 'message_id должен быть UUID')
    msg = Message.objects.filter(id=msg_uuid, is_deleted=False).first()
    if msg is None:
        raise ApiError(404, 'not_found', 'Сообщение не найдено')
    group = None
    membership = None
    perms = None
    if msg.group_id is not None:
        group = Group.objects.filter(id=msg.group_id).first()
        if group is None:
            raise ApiError(404, 'not_found', 'Сообщение не найдено')
        membership = GroupMember.objects.filter(
            group=group, user=user).first()
        if membership is None:
            raise ApiError(403, 'forbidden', 'Нет доступа к сообщению')
        perms = group_permissions_for_user(
            user, group.id, membership=membership, owner_id=group.owner_id)
    if not can_delete_message(
        msg, user, group=group, actor_membership=membership,
        actor_perms=perms,
    ):
        raise ApiError(403, 'forbidden', 'Нет прав на удаление этого сообщения')
    with transaction.atomic():
        msg.is_deleted = True
        msg.save(update_fields=['is_deleted', 'updated_at'])
        adjust_notifications_after_message_delete(msg)
        transaction.on_commit(
            lambda message=msg: broadcast_message_deleted(message))
    return msg


def user_can_access_message(msg, user):
    if msg.is_deleted:
        return False
    if msg.sender_id == user.id or msg.receiver_id == user.id:
        return True
    if msg.group_id and GroupMember.objects.filter(
        group_id=msg.group_id, user=user,
    ).exists():
        return True
    if msg.channel_id:
        if Channel.objects.filter(
            id=msg.channel_id, is_private=False,
        ).exists():
            return True
        if ChannelMember.objects.filter(
            channel_id=msg.channel_id, user=user,
        ).exists():
            return True
    return False


def sync_notifications(user, since_raw):
    cursor = timezone.now()
    since = None
    if since_raw:
        try:
            since = parse_datetime(since_raw)
        except ValueError:
            since = None
        if since is None:
            raise ApiError(
                400, 'invalid_cursor',
                'since должен быть ISO-8601 датой-временем',
                details={'field': 'since'},
            )
        if timezone.is_naive(since):
            since = timezone.make_aware(since, dt_timezone.utc)
    events = []
    if since is not None:
        notes = list(
            Notification.objects.filter(
                user=user,
                is_read=False,
                updated_at__gt=since,
                updated_at__lte=cursor,
            ).order_by('-updated_at')[:20]
        )
        for group in notification_groups(notes):
            events.append(serialize_notification_event(group))
    summary = unread_summary(user)
    return {
        'events': events,
        'cursor': iso_utc(cursor),
        'summary': summary,
    }


def mark_all_notifications_read(user):
    now = timezone.now()
    with transaction.atomic():
        notes_updated = Notification.objects.filter(
            user=user, is_read=False,
        ).update(is_read=True, unread_slot=None, updated_at=now)
        messages_updated = Message.objects.filter(
            receiver=user, is_read=False, is_deleted=False,
        ).update(is_read=True)
    return {
        'notifications_updated': notes_updated,
        'messages_updated': messages_updated,
        'cursor': iso_utc(now),
    }
