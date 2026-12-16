from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.db.models import Max, Q
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string

from chat.models import Message
from chat.utils.history import (
    build_earlier_url, load_message_page, parse_before,
)
from chat.utils.notifications import mark_conversation_read, message_unread_counts

User = get_user_model()


def _preview_messages(user, last_at, peer_ids):
    """Последние сообщения пачкой: одно равенство на чат, не запрос на чат."""
    clauses = Q()
    for peer_id in peer_ids:
        stamp = last_at[peer_id]
        clauses |= Q(sender=user, receiver_id=peer_id, created_at=stamp)
        clauses |= Q(sender_id=peer_id, receiver=user, created_at=stamp)
    found = {}
    for message in Message.objects.filter(clauses, is_deleted=False):
        peer_id = (
            message.receiver_id if message.sender_id == user.id
            else message.sender_id
        )
        current = found.get(peer_id)
        if current is None or (message.created_at, str(message.id)) > (
            current.created_at, str(current.id)
        ):
            found[peer_id] = message
    return found


def build_chat_list(user):
    """Личные чаты, отсортированные по последнему сообщению.

    Раньше список собирался одним JOIN с OR и коррелированным подзапросом.
    На MySQL это не заканчивалось уже на паре тысяч сообщений.
    """
    last_at = {}
    sent = (
        Message.objects.filter(
            sender=user, receiver__isnull=False, is_deleted=False,
        ).values('receiver_id').annotate(last_at=Max('created_at'))
    )
    for row in sent:
        last_at[row['receiver_id']] = row['last_at']
    received = (
        Message.objects.filter(
            receiver=user, is_deleted=False,
        ).values('sender_id').annotate(last_at=Max('created_at'))
    )
    for row in received:
        peer_id = row['sender_id']
        current = last_at.get(peer_id)
        if current is None or row['last_at'] > current:
            last_at[peer_id] = row['last_at']
    last_at.pop(user.id, None)
    if not last_at:
        return []

    users = {
        person.id: person
        for person in User.objects.filter(id__in=last_at)
    }
    ordered_ids = sorted(
        (peer_id for peer_id in last_at if peer_id in users),
        key=lambda peer_id: (-last_at[peer_id].timestamp(), users[peer_id].username),
    )[:100]
    previews = _preview_messages(user, last_at, ordered_ids)
    unread_counts = message_unread_counts(user)
    return [
        {
            'user': users[peer_id],
            'last_message': previews.get(peer_id),
            'unread_count': unread_counts.get(f'direct:{peer_id}', 0),
        }
        for peer_id in ordered_ids
    ]


@login_required
def main_chat(request):
    user = request.user
    user_id = request.GET.get('user_id')
    active_user = None
    active_chat_id = ''
    messages = []
    has_earlier = False
    earlier_url = ''

    if user_id:
        if not str(user_id).isdigit():
            return redirect('main')
        active_user = get_object_or_404(User, id=user_id)
        active_chat_id = str(active_user.id)
        mark_conversation_read(user, f'direct:{active_user.id}')
        history = Message.objects.filter(
            Q(sender=user, receiver=active_user) |
            Q(sender=active_user, receiver=user),
            is_deleted=False,
        )
        messages, has_earlier = load_message_page(
            history, parse_before(request.GET.get('before')))
        earlier_url = build_earlier_url(request, messages, has_earlier)

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            html = render_to_string('parts/message_list.html', {
                'messages': messages,
                'user': request.user,
                'request': request,
            })
            return JsonResponse({
                'html': html,
                'has_earlier': has_earlier,
                'earlier_url': earlier_url,
            })

    chats = build_chat_list(user)
    return render(request, 'index.html', {
        'chats': chats,
        'active_user': active_user,
        'active_chat_id': active_chat_id,
        'active_conversation_key': (
            f'direct:{active_user.id}' if active_user else ''),
        'messages': messages,
        'has_earlier': has_earlier,
        'earlier_url': earlier_url,
        'active_group': None,
    })


@login_required
def chat_list_api(request):
    active_chat_id = request.GET.get('active_user_id', '')
    chats = build_chat_list(request.user)
    html = render_to_string('parts/chat_list.html', {
        'chats': chats,
        'active_chat_id': active_chat_id,
        'request': request,
    }, request=request)
    return JsonResponse({
        'html': html,
        'unread_total': sum(chat['unread_count'] for chat in chats),
    })
