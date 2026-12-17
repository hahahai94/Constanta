from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.conf import settings
from django.db.models import Count
from django.http import JsonResponse
from django.template.loader import render_to_string
from chat.forms import AddMemberForm
from chat.models import Group, GroupMember, Message
from chat.utils import normalize_conversation_name
from users.ratelimit import html_429, rate_limit
from chat.utils.history import (
    build_earlier_url, load_message_page, parse_before,
)
from chat.utils.notifications import mark_conversation_read, message_unread_counts
from chat.utils.group_permissions import (
    group_permissions_for_user,
    member_action_flags,
    annotate_message_deletions,
)


@login_required
def groups_list(request):
    """Список групп пользователя (с аннотацией числа участников, П-80)."""
    memberships_qs = (
        GroupMember.objects.filter(user=request.user)
        .select_related('group')
        .annotate(members_count=Count('group__members'))
        .order_by('group__name')
    )
    paginator = Paginator(memberships_qs, 20)
    page_number = request.GET.get('page', 1)
    memberships = paginator.get_page(page_number)
    unread_counts = message_unread_counts(request.user)
    for membership in memberships.object_list:
        membership.unread_count = unread_counts.get(
            f'group:{membership.group_id}', 0)
    return render(request, 'groups.html', {'memberships': memberships})


@login_required
def group_chat(request, group_id):
    """Групповой чат"""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMember.objects.filter(group=group, user=request.user).first()

    if not membership:
        messages.error(request, 'Вы не участник этой группы')
        return redirect('groups')

    is_owner = group.owner == request.user
    is_admin = membership.role in ('admin', 'owner')
    actor_perms = group_permissions_for_user(
        request.user, group.id, membership=membership, owner_id=group.owner_id)
    mark_conversation_read(request.user, f'group:{group.id}')

    members = list(GroupMember.objects.filter(group=group).select_related('user').order_by(
        '-role', 'user__username'
    ))
    for member_item in members:
        flags = member_action_flags(
            request.user, group, actor_perms, member_item)
        member_item.can_manage_role = flags['role']
        member_item.can_mute = flags['mute']
        member_item.can_remove = flags['remove']
    history = Message.objects.filter(group=group, is_deleted=False)
    messages_page, has_earlier = load_message_page(
        history, parse_before(request.GET.get('before')))
    messages_page = annotate_message_deletions(
        messages_page, request.user, group,
        actor_membership=membership, actor_perms=actor_perms,
    )
    earlier_url = build_earlier_url(request, messages_page, has_earlier)

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        html = render_to_string('parts/group_message_list.html', {
            'messages': messages_page,
            'user': request.user,
            'request': request,
        })
        return JsonResponse({
            'html': html,
            'has_earlier': has_earlier,
            'earlier_url': earlier_url,
        })

    return render(request, 'group_chat.html', {
        'group': group,
        'members': members,
        'messages': messages_page,
        'has_earlier': has_earlier,
        'earlier_url': earlier_url,
        'is_owner': is_owner,
        'is_admin': is_admin,
        'can_add_members': 'add_members' in actor_perms,
        'can_edit_group': 'edit_group' in actor_perms,
        'can_manage_roles': 'manage_roles' in actor_perms,
        'actor_perms_csv': ','.join(
            sorted(actor_perms & set(GroupMember.PERMISSION_KEYS))),
        'permission_choices': GroupMember.PERMISSION_CHOICES,
        'add_member_form': AddMemberForm(group=group) if 'add_members' in actor_perms else None,
        'active_conversation_key': f'group:{group.id}',
    })


@login_required
@rate_limit('create_group', limit=10, period=300, on_limited=html_429)
def create_group(request):
    """Создание новой группы"""
    if request.method == 'POST':
        try:
            name = normalize_conversation_name(request.POST.get('name', ''))
        except ValidationError as exc:
            messages.error(request, f'{exc.messages[0]}')
            return redirect('groups')
        if Group.objects.filter(owner=request.user).count() >= settings.MAX_GROUPS_PER_USER:
            messages.error(request, f'Лимит групп ({settings.MAX_GROUPS_PER_USER})')
            return redirect('groups')
        group = Group.objects.create(name=name, owner=request.user)
        GroupMember.objects.create(group=group, user=request.user, role='owner')
        return redirect('group_chat', group_id=group.id)
    return redirect('groups')
