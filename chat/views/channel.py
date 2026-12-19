import uuid
from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.conf import settings
from django.urls import reverse
from django.views.decorators.http import require_POST
from chat.models import Channel, ChannelMember, Message
from chat.utils import (
    normalize_conversation_name, normalize_description,
)
from users.ratelimit import html_429, rate_limit
from chat.utils.cursors import format_poll_cursor
from chat.utils.history import load_message_page, parse_before
from chat.utils.notifications import mark_conversation_read, message_unread_counts
from chat.utils.uploads import normalize_avatar

POSTS_PER_PAGE = 30
CHANNEL_LIST_LIMIT = 100
DISCOVER_LIST_LIMIT = 60


def _channel_post_window(channel, before_raw):
    """Новые сверху. ``before`` — курсор самого старого уже показанного поста."""
    posts_qs = Message.objects.filter(channel=channel, is_deleted=False)
    posts, has_earlier = load_message_page(
        posts_qs, parse_before(before_raw), limit=POSTS_PER_PAGE, newest_first=True,
    )
    earlier_before = format_poll_cursor(posts[-1]) if has_earlier and posts else ''
    return posts, has_earlier, earlier_before


@login_required
def channel_list(request):
    """Список каналов пользователя.

    Списки ограничены: раньше страница рендерила все подписки и все публичные
    каналы разом.
    """
    memberships = ChannelMember.objects.filter(
        user=request.user
    ).select_related('channel').order_by('channel__name')[:CHANNEL_LIST_LIMIT]
    subscribed_ids = ChannelMember.objects.filter(
        user=request.user).values_list('channel_id', flat=True)
    discover_channels = Channel.objects.filter(
        is_private=False
    ).exclude(id__in=subscribed_ids).order_by('name')[:DISCOVER_LIST_LIMIT]
    unread_counts = message_unread_counts(request.user)
    for membership in memberships:
        membership.unread_count = unread_counts.get(
            f'channel:{membership.channel_id}', 0)
    return render(request, 'channels.html', {
        'memberships': memberships,
        'discover_channels': discover_channels,
    })


@login_required
def channel_view(request, channel_id):
    channel = get_object_or_404(Channel, id=channel_id)
    membership = ChannelMember.objects.filter(channel=channel, user=request.user).first()
    if not membership and channel.is_private:
        messages.error(request, 'Это приватный канал — подписка только по приглашению')
        return redirect('channel_list')
    if membership:
        mark_conversation_read(request.user, f'channel:{channel.id}')
    can_post = bool(membership and membership.role in ['owner', 'admin'])
    invite_url = ''
    if can_post:
        invite_url = request.build_absolute_uri(reverse('channel_invite', args=[channel.invite_token]))
    posts, has_earlier, earlier_before = _channel_post_window(
        channel, request.GET.get('before', ''))

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' and 'before' in request.GET:
        from django.template.loader import render_to_string
        html = render_to_string('parts/channel_post_list.html', {
            'posts': posts,
            'request': request,
        })
        from django.http import JsonResponse
        return JsonResponse({
            'html': html,
            'has_earlier': has_earlier,
            'before': earlier_before,
        })

    return render(request, 'channel_view.html', {
        'channel': channel,
        'posts': posts,
        'has_earlier': has_earlier,
        'earlier_before': earlier_before,
        'can_post': can_post,
        'invite_url': invite_url,
        'membership': membership,
        'active_conversation_key': f'channel:{channel.id}',
    })


@login_required
@rate_limit('create_channel', limit=10, period=300, on_limited=html_429)
def create_channel(request):
    if request.method == 'POST':
        try:
            name = normalize_conversation_name(request.POST.get('name', ''))
        except ValidationError as exc:
            messages.error(request, f'{exc.messages[0]}')
            return redirect('channel_list')
        if Channel.objects.filter(owner=request.user).count() >= settings.MAX_CHANNELS_PER_USER:
            # раньше каналы не ограничивались вовсе, в отличие от групп (П-28)
            messages.error(
                request, f'Лимит каналов ({settings.MAX_CHANNELS_PER_USER})')
            return redirect('channel_list')
        is_private = request.POST.get('is_private') == '1'
        channel = Channel.objects.create(name=name, owner=request.user, is_private=is_private)
        ChannelMember.objects.create(channel=channel, user=request.user, role='owner')
        return redirect('channel_view', channel_id=channel.id)
    return redirect('channel_list')


@login_required
@rate_limit('edit_channel', limit=20, period=300, on_limited=html_429)
def edit_channel(request, channel_id):
    channel = get_object_or_404(Channel, id=channel_id)
    if not channel.is_admin(request.user):
        messages.error(request, 'Нет прав')
        return redirect('channel_view', channel_id=channel_id)
    if request.method == 'POST':
        try:
            name = normalize_conversation_name(
                request.POST.get('name', channel.name))
            description = normalize_description(
                request.POST.get('description', channel.description))
        except ValidationError as exc:
            messages.error(request, f'{exc.messages[0]}')
            return redirect('channel_view', channel_id=channel_id)

        old_avatar = channel.avatar
        old_avatar_name = old_avatar.name if old_avatar else ''
        old_avatar_storage = old_avatar.storage if old_avatar else None
        avatar = request.FILES.get('avatar')
        if avatar:
            # Проверяем до применения изменений.
            try:
                normalize_avatar(avatar)
            except ValidationError as exc:
                message = exc.messages[0] if exc.messages else 'Недопустимый файл'
                messages.error(request, f'{message}')
                return redirect('channel_view', channel_id=channel_id)

        channel.name = name
        channel.description = description
        channel.is_private = request.POST.get('is_private') == '1'
        if avatar:
            channel.avatar = avatar
        channel.save()
        if (old_avatar_name and channel.avatar
                and old_avatar_name != channel.avatar.name):
            old_avatar_storage.delete(old_avatar_name)
        return redirect('channel_view', channel_id=channel_id)
    membership = ChannelMember.objects.filter(channel=channel, user=request.user).first()
    posts, has_earlier, earlier_before = _channel_post_window(channel, '')
    return render(request, 'channel_view.html', {
        'channel': channel, 'posts': posts, 'can_post': True,
        'has_earlier': has_earlier, 'earlier_before': earlier_before,
        'membership': membership, 'edit_mode': True,
    })


@login_required
def delete_channel(request, channel_id):
    channel = get_object_or_404(Channel, id=channel_id)
    if channel.owner != request.user:
        messages.error(request, 'Только владелец может удалить канал')
        return redirect('channel_view', channel_id=channel_id)
    if request.method == 'POST':
        channel.delete()
    return redirect('channel_list')


@login_required
@require_POST
def join_channel(request, channel_id):
    """Подписка на публичный канал. Только POST."""
    channel = get_object_or_404(Channel, id=channel_id)
    if channel.is_private:
        messages.error(request, 'Это приватный канал — подписка только по приглашению')
        return redirect('channel_list')
    _, created = ChannelMember.objects.get_or_create(
        channel=channel, user=request.user, defaults={'role': 'subscriber'}
    )
    if not created:
        messages.warning(request, 'Вы уже подписаны')
    else:
        messages.success(request, f'Вы подписались на {channel.name}')
    return redirect('channel_view', channel_id=channel_id)


@login_required
@require_POST
def leave_channel(request, channel_id):
    """Отписка от канала. Только POST."""
    channel = get_object_or_404(Channel, id=channel_id)
    if channel.owner == request.user:
        messages.error(request, 'Владелец не может отписаться')
        return redirect('channel_view', channel_id=channel_id)
    mark_conversation_read(request.user, f'channel:{channel.id}')
    ChannelMember.objects.filter(channel=channel, user=request.user).delete()
    messages.success(request, 'Вы отписались от канала')
    return redirect('channel_list')


@login_required
def channel_invite(request, token):
    """Подписка по ссылке-приглашению (работает и для приватных каналов)."""
    channel = get_object_or_404(Channel, invite_token=token)
    if ChannelMember.objects.filter(channel=channel, user=request.user).exists():
        messages.info(request, 'Вы уже подписаны на этот канал')
        return redirect('channel_view', channel_id=channel.id)

    if request.method == 'POST':
        ChannelMember.objects.get_or_create(
            channel=channel, user=request.user, defaults={'role': 'subscriber'}
        )
        messages.success(request, f'Вы подписались на {channel.name}')
        return redirect('channel_view', channel_id=channel.id)

    return render(request, 'channel_invite.html', {'channel': channel})


@login_required
def regenerate_invite(request, channel_id):
    """Пересоздание ссылки-приглашения (только владелец)."""
    channel = get_object_or_404(Channel, id=channel_id)
    if channel.owner != request.user:
        messages.error(request, 'Нет прав')
        return redirect('channel_view', channel_id=channel_id)
    if request.method == 'POST':
        channel.invite_token = uuid.uuid4()
        channel.save(update_fields=['invite_token'])
        messages.success(request, 'Ссылка-приглашение обновлена')
    return redirect('channel_view', channel_id=channel_id)
