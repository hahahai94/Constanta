from django.db import transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone


def create_notification(
    user,
    notification_type,
    title,
    message,
    url='',
    related_message=None,
    conversation_key='',
):
    from users.models import Notification

    transaction.on_commit(lambda: Notification.objects.create(
        user=user,
        notification_type=notification_type,
        title=title,
        message=message,
        url=url,
        related_message=related_message,
        conversation_key=conversation_key,
    ))


def conversation_key_for_message(message, user):
    """Ключ чата с точки зрения конкретного пользователя."""
    if message.group_id is not None:
        return f'group:{message.group_id}'
    if message.channel_id is not None:
        return f'channel:{message.channel_id}'
    if message.sender_id and message.receiver_id:
        peer_id = (
            message.receiver_id
            if message.sender_id == user.id
            else message.sender_id
        )
        return f'direct:{peer_id}'
    return ''


def _message_payload(message):
    """Заголовок/ссылка/ключ уведомления о сообщении."""
    if message.group_id is not None:
        return (
            f'group:{message.group_id}',
            f'Новое сообщение в группе «{message.group.name}»',
            reverse('group_chat', args=[message.group_id]),
        )
    if message.channel_id is not None:
        return (
            f'channel:{message.channel_id}',
            f'Новый пост в канале «{message.channel.name}»',
            reverse('channel_view', args=[message.channel_id]),
        )
    return (
        f'direct:{message.sender_id}',
        'Новое сообщение',
        f'/?user_id={message.sender_id}',
    )


def _notification_text(message):
    preview = message.preview_text or 'вложение'
    return f'{message.sender.username}: {preview}'


def notify_message_recipients(message, recipient_ids):
    """Создаёт/обновляет по одной непрочитанной записи на чат (атомарно, П-66)."""
    from users.models import Notification

    recipient_ids = {
        int(recipient_id)
        for recipient_id in recipient_ids
        if recipient_id and int(recipient_id) != message.sender_id
    }
    if not recipient_ids:
        return

    def _run():
        now = timezone.now()
        key, title, url = _message_payload(message)
        text = _notification_text(message)

        existing_qs = Notification.objects.filter(
            user_id__in=recipient_ids,
            notification_type='message',
            is_read=False,
            conversation_key=key,
        )
        existing_user_ids = set(existing_qs.values_list('user_id', flat=True))

        if existing_user_ids:
            existing_qs.update(
                unread_count=F('unread_count') + 1,
                title=title,
                message=text,
                url=url,
                related_message=message,
                updated_at=now,
            )

        to_create = [
            Notification(
                user_id=recipient_id,
                notification_type='message',
                title=title,
                message=text,
                url=url,
                related_message=message,
                conversation_key=key,
                unread_count=1,
                created_at=now,
                updated_at=now,
            )
            for recipient_id in recipient_ids
            if recipient_id not in existing_user_ids
        ]

        if to_create:
            Notification.objects.bulk_create(to_create, ignore_conflicts=True)

    transaction.on_commit(_run)


def mark_conversation_read(user, conversation_key):
    """Убирает непрочитанные уведомления открытого чата."""
    if not conversation_key:
        return 0

    from chat.models import Message
    from users.models import Notification

    updated = Notification.objects.filter(
        user=user,
        conversation_key=conversation_key,
        is_read=False,
    ).update(is_read=True)

    if conversation_key.startswith('direct:'):
        try:
            peer_id = int(conversation_key.split(':', 1)[1])
        except (TypeError, ValueError):
            return updated
        Message.objects.filter(
            sender_id=peer_id,
            receiver=user,
            is_read=False,
            is_deleted=False,
        ).update(is_read=True)

    return updated


def message_unread_counts(user):
    """Счётчики непрочитанных сообщений по ключам чатов."""
    from django.db.models import Sum
    from users.models import Notification

    rows = Notification.objects.filter(
        user=user,
        notification_type='message',
        is_read=False,
    ).values('conversation_key').annotate(
        total=Sum('unread_count'),
    )
    return {
        row['conversation_key']: row['total'] or 0
        for row in rows
        if row['conversation_key']
    }


def unread_summary(user):
    """Счётчики шапки: чаты, группы и каналы не смешиваются."""
    from users.models import Notification

    direct = groups = channels = 0
    keys = set()
    individual = 0
    rows = Notification.objects.filter(
        user=user, is_read=False,
    ).values_list('conversation_key', 'notification_type', 'unread_count')
    for key, notification_type, count in rows:
        if key:
            keys.add(key)
        else:
            individual += 1
        if notification_type != 'message' or not key:
            continue
        amount = count or 0
        if key.startswith('direct:'):
            direct += amount
        elif key.startswith('group:'):
            groups += amount
        elif key.startswith('channel:'):
            channels += amount

    return {
        'unread_messages_count': direct,
        'unread_groups_count': groups,
        'unread_channels_count': channels,
        'unread_notifications_count': len(keys) + individual,
    }


def adjust_notifications_after_message_delete(message):
    """Убирает удалённое сообщение из счётчиков непрочитанного."""
    from chat.models import Message
    from users.models import Notification

    if message.group_id is not None:
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            conversation_key=f'group:{message.group_id}',
        )
    elif message.channel_id is not None:
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            conversation_key=f'channel:{message.channel_id}',
        )
    elif message.receiver_id is not None:
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            user_id=message.receiver_id,
            conversation_key=f'direct:{message.sender_id}',
        )
    else:
        return

    to_update = []
    for note in notifications:
        if note.unread_count > 1:
            note.unread_count -= 1
        else:
            note.unread_count = 0
            note.is_read = True

        if note.related_message_id == message.id:
            previous = Message.objects.filter(
                **(
                    {'group_id': message.group_id}
                    if message.group_id is not None
                    else {'channel_id': message.channel_id}
                    if message.channel_id is not None
                    else {
                        'sender_id': message.sender_id,
                        'receiver_id': message.receiver_id,
                    }
                ),
                is_deleted=False,
            ).exclude(pk=message.pk).order_by('-created_at').first()
            if previous is not None:
                note.related_message = previous
                note.message = _notification_text(previous)
                note.updated_at = timezone.now()
            else:
                note.is_read = True
                note.unread_count = 0

        to_update.append(note)

    if to_update:
        Notification.objects.bulk_update(to_update, [
            'unread_count', 'is_read', 'related_message',
            'message', 'updated_at',
        ])
