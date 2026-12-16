# users/views/profile.py
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from users.api_keys import generate_api_key
from users.models import User
from users.forms import ChangeUsernameForm, ChangePasswordForm, ProfileForm
from users.ratelimit import html_429, rate_limit
from users.utils import form_error_messages


@login_required
@rate_limit('profile_update', limit=20, period=60, methods=('POST',), on_limited=html_429)
def profile_view(request):
    if request.method == 'POST':
        old_avatar = request.user.avatar
        old_name = old_avatar.name if old_avatar else ''
        old_storage = old_avatar.storage if old_avatar else None
        form = ProfileForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            form.save()
            if old_name and old_name != request.user.avatar.name:
                old_storage.delete(old_name)
        else:
            for error in form_error_messages(form):
                messages.error(request, error)
        return redirect('profile')

    fresh_api_key = request.session.pop('fresh_api_key', '')
    return render(request, 'profile.html', {
        'user': request.user,
        'fresh_api_key': fresh_api_key,
    })


@login_required
@require_POST
@rate_limit('api_key', limit=10, period=300, methods=('POST',), on_limited=html_429)
def api_key_view(request):
    """Выпускает или отзывает ключ. Секрет виден только на следующем открытии профиля."""
    action = request.POST.get('action')
    user = request.user
    if action == 'revoke':
        user.api_key_hash = None
        user.api_key_prefix = ''
        user.save(update_fields=['api_key_hash', 'api_key_prefix'])
        messages.success(request, 'Ключ отозван. Старые программы больше не войдут.')
    elif action == 'create':
        token, digest, prefix = generate_api_key()
        user.api_key_hash = digest
        user.api_key_prefix = prefix
        user.save(update_fields=['api_key_hash', 'api_key_prefix'])
        request.session['fresh_api_key'] = token
        messages.success(request, 'Ключ создан. Скопируйте его сейчас — второй раз он не покажется.')
    else:
        messages.error(request, 'Неизвестное действие с ключом')
    return redirect('profile')


@login_required
def api_me(request):
    """Кто вошёл: по сессии или по ключу. Программе так проще проверить ключ."""
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Только GET'}, status=405)
    user = request.user
    return JsonResponse({
        'status': 'ok',
        'id': user.id,
        'username': user.username,
        'nick': user.nick or '',
    })


@login_required
def users_catalog(request):
    q = request.GET.get('q', '').strip()
    base_qs = User.objects.filter(
        is_active=True, banned_at__isnull=True
    ).exclude(id=request.user.id)

    if q:
        users_qs = base_qs.filter(
            Q(username__icontains=q) | Q(nick__icontains=q) |
            Q(first_name__icontains=q) | Q(last_name__icontains=q)
        ).order_by('username')
    else:
        users_qs = base_qs.order_by('username')

    paginator = Paginator(users_qs, 20)
    page_number = request.GET.get('page', 1)
    users = paginator.get_page(page_number)
    return render(request, 'users_catalog.html', {'users': users, 'query': q})


@login_required
@rate_limit('change_username', limit=5, period=300, methods=('POST',), on_limited=html_429)
def change_username(request):
    if request.method == 'POST':
        form = ChangeUsernameForm(request.POST, user=request.user)
        if form.is_valid():
            request.user.username = form.cleaned_data['username']
            request.user.save()
            return redirect('profile')
    else:
        form = ChangeUsernameForm(user=request.user)
    return render(request, 'change_username.html', {'form': form})


@login_required
@rate_limit('change_password', limit=5, period=300, methods=('POST',), on_limited=html_429)
def change_password(request):
    if request.method == 'POST':
        form = ChangePasswordForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            return redirect('password_done')
    else:
        form = ChangePasswordForm(request.user)
    return render(request, 'change_password.html', {'form': form})


@login_required
def password_done(request):
    return render(request, 'password_done.html')


@login_required
def public_profile(request, username):
    profile_user = get_object_or_404(
        User, username=username, is_active=True, banned_at__isnull=True
    )
    return render(request, 'public_profile.html', {'profile_user': profile_user})
