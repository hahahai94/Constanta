from collections import OrderedDict

from django.db import transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone


def notification_groups(notifications):
    """Группирует уведомления по чату; одна запись на чат со счётчиками."""
    groups = OrderedDict()
    for note in notifications:
        key = note.conversation_key or f'note:{note.id}'
        group = groups.get(key)
        if group is None:
            group = {
                'id': note.id,
                'notification_type': note.notification_type,
                'conversation_key': note.conversation_key,
                'title': note.title,
                'message': note.message,
                'url': note.url,
                'icon': note.get_icon(),
                'latest_at': note.updated_at or note.created_at,
                'message_unread': 0,
                'event_count': 0,
                'is_unread': False,
            }
            groups[key] = group

        latest_at = note.updated_at or note.created_at
        if latest_at >= group['latest_at']:
            group.update({
                'id': note.id,
                'notification_type': note.notification_type,
                'title': note.title,
                'message': note.message,
                'url': note.url,
                'icon': note.get_icon(),
                'latest_at': latest_at,
            })

        if not note.is_read:
            group['is_unread'] = True
            if note.notification_type == 'message':
                group['message_unread'] += note.unread_count or 1
            else:
                group['event_count'] += 1

    for group in groups.values():
        group['unread_count'] = max(
            group['message_unread'], group['event_count'],
            1 if group['is_unread'] else 0,
        )
    return list(groups.values())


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
    create_notifications(
        [user],
        notification_type,
        title,
        message,
        url=url,
        related_message=related_message,
        conversation_key=conversation_key,
    )


def create_notifications(
    users,
    notification_type,
    title,
    message,
    url='',
    related_message=None,
    conversation_key='',
):
    """Пишет уведомления пачкой: один INSERT вместо запроса на человека."""
    from users.models import Notification

    user_list = [user for user in users if user is not None]
    before_id = (
        Notification.objects.order_by('-id').values_list('id', flat=True).first()
        or 0
    )
    rows = [
        Notification(
            user=user,
            notification_type=notification_type,
            title=title,
            message=message,
            url=url,
            related_message=related_message,
            conversation_key=(
                conversation_key(user) if callable(conversation_key) else conversation_key
            ),
        )
        for user in user_list
    ]
    if rows:
        Notification.objects.bulk_create(rows, batch_size=500)
        user_ids = [user.id for user in user_list]
        transaction.on_commit(
            lambda ids=user_ids, floor=before_id: _publish_created_notifications(
                floor, ids,
            )
        )


def _publish_created_notifications(before_id, user_ids):
    from users.models import Notification

    try:
        from chat import realtime_publish
        notes = list(Notification.objects.filter(
            id__gt=before_id, user_id__in=user_ids,
        ))
        realtime_publish.publish_notifications(notes)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            'Не удалось опубликовать notification.created', exc_info=True)


def _publish_chat_notifications(recipient_ids, conversation_key):
    from users.models import Notification

    try:
        from chat import realtime_publish
        notes = list(Notification.objects.filter(
            user_id__in=recipient_ids,
            notification_type='message',
            is_read=False,
            conversation_key=conversation_key,
        ))
        realtime_publish.publish_notifications(notes)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            'Не удалось опубликовать notification.created', exc_info=True)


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
            unread_slot='open',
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
            unread_slot='open',
            created_at=now,
            updated_at=now,
        )
            return
        except IntegrityError:
            continue
    update_existing()


def notify_message_recipients(message, recipient_ids):
    """Создаёт/обновляет по одной непрочитанной записи на чат.

    Сначала одним UPDATE поднимает уже открытые строки, затем одной пачкой
    вставляет недостающие. Цикл запросов на каждого подписчика канала больше
    не нужен: иначе публикация ждала всех получателей по одному.
    """
    from django.db import IntegrityError
    from users.models import Notification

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
    unread = Notification.objects.filter(
        user_id__in=recipient_ids,
        notification_type='message',
        is_read=False,
        conversation_key=key,
    )
    existing_ids = set(unread.values_list('user_id', flat=True))
    if existing_ids:
        unread.filter(user_id__in=existing_ids).update(
            unread_count=F('unread_count') + 1,
            title=title,
            message=text,
            url=url,
            related_message=message,
            unread_slot='open',
            updated_at=now,
        )

    missing = recipient_ids - existing_ids
    if missing:
        rows = [
            Notification(
                user_id=recipient_id,
                notification_type='message',
                title=title,
                message=text,
                url=url,
                related_message=message,
                conversation_key=key,
                unread_count=1,
                unread_slot='open',
                created_at=now,
                updated_at=now,
            )
            for recipient_id in missing
        ]
        try:
            with transaction.atomic():
                Notification.objects.bulk_create(rows, batch_size=500)
        except IntegrityError:
            for recipient_id in missing:
                _claim_message_notification(
                    recipient_id, key, title, url, text, message, now,
                )

    ids = sorted(recipient_ids)
    transaction.on_commit(
        lambda users=ids, conv_key=key: _publish_chat_notifications(
            users, conv_key,
        )
    )


def mark_conversation_read(user, conversation_key):
    """Убирает непрочитанные уведомления открытого чата."""
    if not conversation_key:
        return 0

    from chat.models import Message
    from users.models import Notification

    unread_notes = Notification.objects.filter(
        user=user,
        conversation_key=conversation_key,
        is_read=False,
    )
    peer_id = None
    unread_direct = None
    if conversation_key.startswith('direct:'):
        try:
            peer_id = int(conversation_key.split(':', 1)[1])
        except (TypeError, ValueError):
            peer_id = None
        if peer_id is not None:
            unread_direct = Message.objects.filter(
                sender_id=peer_id,
                receiver=user,
                is_read=False,
                is_deleted=False,
            )

    if not unread_notes.exists() and (unread_direct is None or not unread_direct.exists()):
        return 0

    updated = unread_notes.update(is_read=True, unread_slot=None)
    if unread_direct is not None:
        unread_direct.update(is_read=True)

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
    from django.db.models import Count, Q, Sum
    from users.models import Notification

    unread = Notification.objects.filter(user=user, is_read=False)
    sums = unread.filter(notification_type='message').aggregate(
        direct=Sum('unread_count', filter=Q(conversation_key__startswith='direct:')),
        groups=Sum('unread_count', filter=Q(conversation_key__startswith='group:')),
        channels=Sum('unread_count', filter=Q(conversation_key__startswith='channel:')),
    )
    keyed = (
        unread.exclude(conversation_key='')
        .values('conversation_key')
        .distinct()
        .count()
    )
    individual = unread.filter(conversation_key='').aggregate(
        total=Count('id'),
    )['total'] or 0

    return {
        'unread_messages_count': sums['direct'] or 0,
        'unread_groups_count': sums['groups'] or 0,
        'unread_channels_count': sums['channels'] or 0,
        'unread_notifications_count': keyed + individual,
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
    ).update(is_read=True, unread_slot=None)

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
        preview.update(
            is_read=True, unread_count=0, unread_slot=None, updated_at=now)
