"""Кого можно открыть как собеседника в личном чате."""

from django.contrib.auth import get_user_model
from django.db.models import Q


def _is_hidden(user):
    return (not user.is_active) or user.banned_at is not None


def visible_direct_peer(actor, peer_id):
    """Пользователь, с которым можно открыть личный чат.

    Активный и не заблокированный виден всегда. Скрытый (выключенный или
    забаненный) — только если с ним уже есть личные сообщения, иначе история
    пропала бы из списка. Без переписки скрытый выглядит как несуществующий.
    """
    if actor is None or not getattr(actor, 'is_authenticated', False):
        return None
    try:
        peer_pk = int(peer_id)
    except (TypeError, ValueError):
        return None

    User = get_user_model()
    peer = User.objects.filter(pk=peer_pk).first()
    if peer is None:
        return None
    if not _is_hidden(peer):
        return peer

    from chat.models import Message

    has_history = Message.objects.filter(
        Q(sender_id=actor.pk, receiver_id=peer.pk)
        | Q(sender_id=peer.pk, receiver_id=actor.pk)
    ).exists()
    if has_history:
        return peer
    return None
