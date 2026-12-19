"""Указатель последнего личного сообщения для списка чатов."""

from django.db.models import Q


def pair_ids(user_a_id, user_b_id):
    low, high = sorted((int(user_a_id), int(user_b_id)))
    return low, high


def _is_direct(message):
    return (
        message.receiver_id is not None
        and message.group_id is None
        and message.channel_id is None
        and message.sender_id != message.receiver_id
    )


def latest_direct_message(low_id, high_id):
    from chat.models import Message

    return (
        Message.objects.filter(
            Q(sender_id=low_id, receiver_id=high_id)
            | Q(sender_id=high_id, receiver_id=low_id),
            is_deleted=False,
        )
        .order_by('-created_at', '-id')
        .first()
    )


def refresh_direct_conversation(low_id, high_id):
    from chat.models import DirectConversation

    latest = latest_direct_message(low_id, high_id)
    if latest is None:
        DirectConversation.objects.filter(
            user_low_id=low_id, user_high_id=high_id,
        ).delete()
        return None
    DirectConversation.objects.update_or_create(
        user_low_id=low_id,
        user_high_id=high_id,
        defaults={'last_message': latest, 'last_at': latest.created_at},
    )
    return latest


def sync_direct_message(message):
    """Обновляет указатель пары после создания, правки или мягкого удаления."""
    if not _is_direct(message):
        return
    low_id, high_id = pair_ids(message.sender_id, message.receiver_id)
    from django.db import IntegrityError, transaction

    from chat.models import DirectConversation

    if message.is_deleted:
        row = DirectConversation.objects.filter(
            user_low_id=low_id, user_high_id=high_id,
        ).only('last_message_id').first()
        if row is not None and row.last_message_id not in (None, message.id):
            return
        refresh_direct_conversation(low_id, high_id)
        return

    row = DirectConversation.objects.filter(
        user_low_id=low_id, user_high_id=high_id,
    ).first()
    if row is None:
        try:
            with transaction.atomic():
                DirectConversation.objects.create(
                    user_low_id=low_id,
                    user_high_id=high_id,
                    last_message=message,
                    last_at=message.created_at,
                )
        except IntegrityError:
            DirectConversation.objects.filter(
                user_low_id=low_id, user_high_id=high_id,
            ).update(last_message=message, last_at=message.created_at)
        return
    current = (row.last_at, str(row.last_message_id or ''))
    incoming = (message.created_at, str(message.id))
    if row.last_message_id == message.id or incoming >= current:
        DirectConversation.objects.filter(pk=row.pk).update(
            last_message=message,
            last_at=message.created_at,
        )
