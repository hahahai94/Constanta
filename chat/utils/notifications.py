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
    """Пишет уведомление сразу, чтобы оно жило в транзакции вызывающего кода.

    Откат сообщения откатывает и упоминание. Отложенный ``on_commit`` после
    успешного коммита уже не мог отменить запись, если рассылка потом падала.
    """
    from users.models import Notification

    Notification.objects.create(
        user=user,
        notification_type=notification_type,
        title=title,
        message=message,
        url=url,
        related_message=related_message,
        conversation_key=conversation_key,
    )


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


def _claim_message_notification(
    recipient_id, key, title, url, text, message, now,
):
    """Одна непрочитанная запись на чат: +1, а при гонке вставки — повтор.

    ``bulk_create(ignore_conflicts=True)`` глотал вторую вставку вместе с
    увеличением счётчика. Если UPDATE не задел строку, вставляем; конфликт
    уникального индекса означает, что параллельный запрос уже вставил её,
    и тогда UPDATE повторяется.
    """
    from django.db import IntegrityError
    from users.models import Notification

    def update_existing():
        return Notification.objects.filter(
            user_id=recipient_id,
            notification_type='message',
            is_read=False,
            conversation_key=key,
        ).update(
            unread_count=F('unread_count') + 1,
            title=title,
            message=text,
            url=url,
            related_message=message,
            updated_at=now,
        )

    for _attempt in range(2):
        if update_existing():
            return
        try:
            with transaction.atomic():
                Notification.objects.create(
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
            return
        except IntegrityError:
            continue
    update_existing()


def notify_message_recipients(message, recipient_ids):
    """Создаёт/обновляет по одной непрочитанной записи на чат."""
    recipient_ids = {
        int(recipient_id)
        for recipient_id in recipient_ids
        if recipient_id and int(recipient_id) != message.sender_id
    }
    if not recipient_ids:
        return

    now = timezone.now()
    key, title, url = _message_payload(message)
    text = _notification_text(message)
    for recipient_id in recipient_ids:
        _claim_message_notification(
            recipient_id, key, title, url, text, message, now,
        )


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
    """Убирает удалённое сообщение из счётчиков непрочитанного.

    Счётчик уменьшается одним UPDATE. Предыдущее сообщение для превью
    читается один раз на весь чат, а не на каждое уведомление.
    """
    from chat.models import Message
    from users.models import Notification

    if message.group_id is not None:
        scope = {'group_id': message.group_id}
        conversation_key = f'group:{message.group_id}'
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            conversation_key=conversation_key,
        )
    elif message.channel_id is not None:
        scope = {'channel_id': message.channel_id}
        conversation_key = f'channel:{message.channel_id}'
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            conversation_key=conversation_key,
        )
    elif message.receiver_id is not None:
        scope = {
            'sender_id': message.sender_id,
            'receiver_id': message.receiver_id,
        }
        notifications = Notification.objects.filter(
            notification_type='message',
            is_read=False,
            user_id=message.receiver_id,
            conversation_key=f'direct:{message.sender_id}',
        )
    else:
        return

    affected_ids = list(notifications.values_list('pk', flat=True))
    if not affected_ids:
        return

    previous = (
        Message.objects.filter(is_deleted=False, **scope)
        .exclude(pk=message.pk)
        .order_by('-created_at', '-id')
        .first()
    )
    notifications.filter(unread_count__gt=0).update(
        unread_count=F('unread_count') - 1,
    )
    Notification.objects.filter(
        pk__in=affected_ids, unread_count=0,
    ).update(is_read=True)

    preview = Notification.objects.filter(
        pk__in=affected_ids, related_message_id=message.id,
    )
    now = timezone.now()
    if previous is not None:
        preview.update(
            related_message=previous,
            message=_notification_text(previous),
            updated_at=now,
        )
    else:
        preview.update(is_read=True, unread_count=0, updated_at=now)
