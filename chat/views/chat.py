from django.http import Http404, JsonResponse
from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.template.loader import render_to_string

from chat.models import DirectConversation
from chat.utils.peers import visible_direct_peer
from chat.utils.history import (
    build_earlier_url, load_direct_page, parse_before,
)
from chat.utils.notifications import mark_conversation_read, message_unread_counts

CHAT_LIST_LIMIT = 100


def build_chat_list(user):
    """Личные чаты по готовому указателю пары, не больше 100 строк.

    Раньше каждый показ группировал всю переписку пользователя.
    """
    rows = list(
        DirectConversation.objects.filter(
            Q(user_low=user) | Q(user_high=user),
            last_message__isnull=False,
            last_at__isnull=False,
        )
        .select_related('last_message', 'user_low', 'user_high')
        .order_by('-last_at', '-last_message_id')[:CHAT_LIST_LIMIT]
    )
    if not rows:
        return []

    unread_counts = message_unread_counts(user)
    chats = []
    for row in rows:
        peer = row.user_high if row.user_low_id == user.id else row.user_low
        chats.append({
            'user': peer,
            'last_message': row.last_message,
            'unread_count': unread_counts.get(f'direct:{peer.id}', 0),
            '_last_at': row.last_at,
        })
    chats.sort(key=lambda chat: (
        -chat['_last_at'].timestamp(),
        chat['user'].username,
    ))
    for chat in chats:
        chat.pop('_last_at', None)
    return chats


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
        active_user = visible_direct_peer(user, user_id)
        if active_user is None:
            raise Http404
        active_chat_id = str(active_user.id)
        mark_conversation_read(user, f'direct:{active_user.id}')
        messages, has_earlier = load_direct_page(
            user, active_user, parse_before(request.GET.get('before')))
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
