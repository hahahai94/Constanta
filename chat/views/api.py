import mimetypes
import os
import json
import logging
import re
from urllib.parse import quote
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from chat.models import (
    Group, Message, GroupMember, Channel, ChannelMember, MessageClientRequest,
)
from chat.realtime import (
    broadcast_message_created,
    broadcast_message_deleted,
)
from chat.utils import (
    create_notifications, normalize_conversation_name, normalize_description,
    parse_mentions,
)
from chat.utils.cursors import (
    format_poll_cursor as _format_poll_cursor,
    parse_poll_cursor as _parse_poll_cursor,
)
from users.ratelimit import rate_limit
from chat.utils.notifications import (
    adjust_notifications_after_message_delete,
    conversation_key_for_message,
    mark_conversation_read,
    notify_message_recipients,
)
from chat.utils.history import load_direct_after
from chat.utils.uploads import (
    detect_attachment_type,
    image_preview_path,
    normalize_avatar,
    normalize_upload,
)
from chat.utils.peers import visible_direct_peer
from chat.utils.group_permissions import (
    group_permissions_for_user,
    normalize_permissions,
    can_delete_message,
    annotate_message_deletions,
)

logger = logging.getLogger(__name__)
User = get_user_model()


def _created_message_response(request, msg, template_name, receiver):
    """Ответ после уже закоммиченного сообщения.

    Сбой рендера не превращается в 500: клиент получил бы «ошибку» и
    отправил то же сообщение второй раз.
    """
    html = ''
    if template_name:
        try:
            from django.template.loader import render_to_string
            html = render_to_string(template_name, {
                'messages': [msg],
                'request': request,
                'user': request.user,
            })
        except Exception:
            logger.exception('Failed to render message %s', msg.id)
    return JsonResponse({
        'status': 'ok',
        'html': html,
        'message_id': str(msg.id),
        'cursor': _format_poll_cursor(msg),
        'preview': msg.preview_text,
        'peer_id': receiver.id if receiver is not None else None,
    })

# Сколько новых сообщений отдавать за один опрос. Пачка больше этого
# догоняется следующими опросами, а не одним тяжёлым ответом.
POLL_MAX_MESSAGES = 30

CLIENT_KEY_RE = re.compile(r'^[A-Za-z0-9._:-]{8,64}$')
CLIENT_KEY_TTL_HOURS = 24
CLIENT_KEY_MAX_PER_USER = 200


def _parse_client_key(raw):
    key = (raw or '').strip()
    if not key:
        return ''
    if not CLIENT_KEY_RE.match(key):
        return None
    return key


def _replay_client_message(user, client_key):
    if not client_key:
        return None
    row = (
        MessageClientRequest.objects
        .select_related('message', 'message__sender', 'message__receiver',
                        'message__reply_to', 'message__reply_to__sender')
        .filter(user=user, client_key=client_key)
        .first()
    )
    if row is None or row.message.is_deleted:
        return None
    return row.message


def _remember_client_message(user, client_key, message):
    if not client_key:
        return
    MessageClientRequest.objects.create(
        user=user, client_key=client_key, message=message,
    )
    cutoff = timezone.now() - timezone.timedelta(hours=CLIENT_KEY_TTL_HOURS)
    MessageClientRequest.objects.filter(created_at__lt=cutoff).delete()
    extra_ids = list(
        MessageClientRequest.objects.filter(user=user)
        .order_by('-created_at')
        .values_list('id', flat=True)[CLIENT_KEY_MAX_PER_USER:]
    )
    if extra_ids:
        MessageClientRequest.objects.filter(id__in=extra_ids).delete()

# Логика определения типа переехала в chat/utils/uploads.py; алиас сохранён,
# потому что на него опираются тесты.
_detect_attachment_type = detect_attachment_type


def _validate_attachment(attachment):
    """Проверяет вложение и нормализует его расширение.

    Изображения проверяются целиком через Pillow, а расширение сохранённого
    файла всегда выводится из содержимого, а не из имени, присланного
    клиентом.

    Возвращает ``(attachment_type, original_name, None)`` при успехе или
    ``(None, None, JsonResponse)`` при ошибке.
    """
    original_name = attachment.name
    try:
        attachment_type, extension = normalize_upload(attachment)
    except ValidationError as exc:
        message = exc.messages[0] if exc.messages else 'Недопустимый файл'
        return None, None, JsonResponse(
            {'status': 'error', 'message': message}, status=400
        )

    # Имя-заглушка: реальный путь строит `_attachment_upload_to` из хеша, здесь
    # важно только безопасное расширение.
    attachment.name = f"upload{extension}"
    return attachment_type, original_name, None


def _safe_filename(name):
    name = name or 'file'
    name = re.sub(r'[\r\n"]', '', name)
    name = re.sub(r'[^\x20-\x7E\u0080-\uFFFF]', '', name)
    name = name.strip().strip('.')
    return name or 'file'


def _content_disposition_header(filename, disposition='attachment'):
    safe = _safe_filename(filename)
    ascii_part = safe.encode('ascii', errors='replace').decode('ascii')
    if ascii_part == safe:
        return f'{disposition}; filename="{safe}"'
    return (
        f'{disposition}; filename="{ascii_part}"; '
        f'filename*=UTF-8\'\'{quote(safe)}'
    )


@login_required
@rate_limit('api_send', limit=20, period=60)
def send_message(request):
    """API: отправка сообщения с поддержкой ответов"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    user_id = request.POST.get('user_id')
    group_id = request.POST.get('group_id')
    content = request.POST.get('content', '').strip()
    attachment = request.FILES.get('attachment')
    reply_to_id = request.POST.get('reply_to_id')
    client_key = _parse_client_key(request.POST.get('client_key'))
    if client_key is None:
        return JsonResponse({'status': 'error', 'message': 'Неверный ключ запроса'}, status=400)

    replayed = _replay_client_message(request.user, client_key)
    if replayed is not None:
        template_name = (
            'parts/group_message_list.html' if replayed.group_id
            else 'parts/message_list.html'
        )
        return _created_message_response(
            request, replayed, template_name, replayed.receiver,
        )

    if not user_id and not group_id:
        return JsonResponse({'status': 'error', 'message': 'Нет получателя'}, status=400)

    if user_id:
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return JsonResponse({'status': 'error', 'message': 'Неверный user_id'}, status=400)

    max_chars = settings.MAX_MESSAGE_LENGTH
    if len(content) > max_chars:
        return JsonResponse({'status': 'error', 'message': f'Слишком длинное (макс. {max_chars})'}, status=400)

    if not content and not attachment:
        return JsonResponse({'status': 'error', 'message': 'Пустое сообщение'}, status=400)

    attachment_type = 'none'
    attachment_original_name = ''
    if attachment:
        attachment_type, attachment_original_name, error = _validate_attachment(attachment)
        if error:
            return error

    reply_msg = None
    if reply_to_id:
        try:
            reply_msg = Message.objects.filter(
                id=reply_to_id, is_deleted=False).first()
        except (ValidationError, ValueError):
            return JsonResponse(
                {'status': 'error', 'message': 'Неверный reply_to_id'},
                status=400,
            )
        if reply_msg:
            if user_id:
                ids = {request.user.id, user_id}
                if (
                    reply_msg.group_id is not None
                    or reply_msg.channel_id is not None
                    or reply_msg.sender_id not in ids
                    or reply_msg.receiver_id not in ids
                ):
                    reply_msg = None
            elif group_id:
                if (
                    reply_msg.group_id is None
                    or str(reply_msg.group_id) != str(group_id)
                    or reply_msg.channel_id is not None
                ):
                    reply_msg = None

    receiver = None
    group_obj = None
    template_name = None
    try:
        if user_id:
            receiver = visible_direct_peer(request.user, user_id)
            if receiver is None:
                raise Http404
            template_name = 'parts/message_list.html'
        elif group_id:
            try:
                group_obj = get_object_or_404(Group, id=group_id)
            except ValidationError:
                return JsonResponse(
                    {'status': 'error', 'message': 'Неверный group_id'},
                    status=400,
                )
            membership = GroupMember.objects.filter(group=group_obj, user=request.user).first()
            if membership is None:
                return JsonResponse({'status': 'error', 'message': 'Не в группе'}, status=403)
            if membership.role == 'muted':
                # Роль «Заблокирован» объявлена в модели, но раньше проверялось
                # только наличие членства.
                return JsonResponse(
                    {'status': 'error', 'message': 'Вы заблокированы в этой группе'},
                    status=403,
                )
            template_name = 'parts/group_message_list.html'
        else:
            return JsonResponse({'status': 'error', 'message': 'Нет получателя'}, status=400)

        with transaction.atomic():
            if receiver is not None:
                msg = Message.objects.create(
                    sender=request.user, receiver=receiver, group=None,
                    content=content, attachment=attachment,
                    attachment_type=attachment_type, reply_to=reply_msg,
                    attachment_original_name=attachment_original_name,
                )
            else:
                msg = Message.objects.create(
                    sender=request.user, receiver=None, group=group_obj,
                    content=content, attachment=attachment,
                    attachment_type=attachment_type, reply_to=reply_msg,
                    attachment_original_name=attachment_original_name,
                )

            if content:
                try:
                    with transaction.atomic():
                        mentioned_ids = parse_mentions(
                            content, group=msg.group, receiver=receiver)
                        if mentioned_ids:
                            msg.mentions = json.dumps(mentioned_ids)
                            msg.save(update_fields=['mentions'])
                            mention_url = (
                                f'{reverse("main")}?user_id={request.user.id}'
                                if receiver is not None
                                else reverse('group_chat', args=[msg.group_id])
                            )
                            recipients = list(
                                User.objects.filter(
                                    id__in=mentioned_ids,
                                ).exclude(pk=request.user.pk)
                            )
                            create_notifications(
                                recipients,
                                'mention',
                                'Упоминание',
                                f'{request.user.username} упомянул вас: {content[:50]}',
                                url=mention_url,
                                related_message=msg,
                                conversation_key=lambda mentioned_user: conversation_key_for_message(
                                    msg, mentioned_user),
                            )
                except Exception:
                    logger.exception('Failed to process mentions for message %s', msg.id)

            if receiver is not None:
                notify_message_recipients(msg, [receiver.id])
            elif msg.group_id is not None:
                notify_message_recipients(
                    msg,
                    GroupMember.objects.filter(group_id=msg.group_id).values_list(
                        'user_id', flat=True),
                )

            _remember_client_message(request.user, client_key, msg)

            transaction.on_commit(
                lambda message=msg: broadcast_message_created(message))

        return _created_message_response(request, msg, template_name, receiver)

    except Http404:
        raise
    except IntegrityError:
        replayed = _replay_client_message(request.user, client_key)
        if replayed is not None:
            return _created_message_response(
                request, replayed, template_name, replayed.receiver,
            )
        logger.exception('Failed to create message')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=500)
    except Exception:
        logger.exception('Failed to create message')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=500)


@login_required
@rate_limit('api_update_group', limit=10, period=60)
def api_update_group(request, group_id):
    """Обновление настроек группы (название, описание, аватарка)"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    group = get_object_or_404(Group, id=group_id)

    membership = GroupMember.objects.filter(group=group, user=request.user).first()
    actor_perms = group_permissions_for_user(
        request.user, group.id, membership=membership, owner_id=group.owner_id)
    if 'edit_group' not in actor_perms:
        return JsonResponse({'status': 'error', 'message': 'Нет прав'}, status=403)

    try:
        name = normalize_conversation_name(request.POST.get('name', ''))
        description = normalize_description(request.POST.get('description', ''))
    except ValidationError as exc:
        return JsonResponse(
            {'status': 'error', 'message': exc.messages[0]}, status=400)

    try:
        group.name = name
        group.description = description

        old_avatar = group.avatar
        old_avatar_name = old_avatar.name if old_avatar else ''
        old_avatar_storage = old_avatar.storage if old_avatar else None

        if 'avatar' in request.FILES:
            # Сначала проверяем новый файл: иначе при ошибке уже потеряли бы
            # старый аватар.
            try:
                normalize_avatar(request.FILES['avatar'])
            except ValidationError as exc:
                message = exc.messages[0] if exc.messages else 'Недопустимый файл'
                return JsonResponse({'status': 'error', 'message': message}, status=400)
            group.avatar = request.FILES['avatar']
        elif request.POST.get('remove_avatar') == 'true' and group.avatar:
            group.avatar = None

        group.save()

        current_avatar_name = group.avatar.name if group.avatar else ''
        if old_avatar_name and old_avatar_name != current_avatar_name:
            try:
                old_avatar_storage.delete(old_avatar_name)
            except Exception:
                logger.exception('Failed to delete old group avatar %s', old_avatar_name)

        return JsonResponse({'status': 'ok'})

    except Exception:
        logger.exception('Failed to update group %s', group_id)
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=500)


@login_required
@rate_limit('api_add_member', limit=10, period=60)
def api_add_member(request):
    """Добавление участника в группу"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    try:
        data = json.loads(request.body)
        group_id = data.get('group_id')
        username = data.get('username', '').strip()

        group = get_object_or_404(Group, id=group_id)
        membership = GroupMember.objects.filter(group=group, user=request.user).first()
        actor_perms = group_permissions_for_user(
            request.user, group.id, membership=membership,
            owner_id=group.owner_id,
        )

        if 'add_members' not in actor_perms:
            return JsonResponse({'status': 'error', 'message': 'Нет прав'}, status=403)

        try:
            user = User.objects.get(
                username=username, is_active=True, banned_at__isnull=True
            )
        except User.DoesNotExist:
            return JsonResponse({'status': 'error', 'message': 'Пользователь не найден или заблокирован'}, status=404)

        with transaction.atomic():
            locked = Group.objects.select_for_update().filter(pk=group.pk).first()
            if locked is None:
                raise Http404
            max_members = getattr(settings, 'MAX_GROUP_MEMBERS', 500)
            if GroupMember.objects.filter(group=locked).count() >= max_members:
                return JsonResponse(
                    {'status': 'error', 'message': f'Лимит участников группы ({max_members})'},
                    status=400,
                )
            if GroupMember.objects.filter(group=locked, user=user).exists():
                return JsonResponse({'status': 'error', 'message': 'Пользователь уже в группе'}, status=400)
            GroupMember.objects.create(group=locked, user=user, role='member')
        return JsonResponse({'status': 'ok'})

    except Http404:
        raise
    except Exception:
        logger.exception('Failed to add member')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=400)


@login_required
@rate_limit('api_set_role', limit=10, period=60)
def api_set_role(request):
    """Смена роли участника (владелец -> админ)"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    try:
        data = json.loads(request.body)
        group_id = data.get('group_id')
        user_id = data.get('user_id')
        new_role = data.get('role')

        group = get_object_or_404(Group, id=group_id)
        target_user = get_object_or_404(User, id=user_id)
        actor_membership = GroupMember.objects.filter(
            group=group, user=request.user).first()
        actor_perms = group_permissions_for_user(
            request.user, group.id, membership=actor_membership,
            owner_id=group.owner_id,
        )

        if 'manage_roles' not in actor_perms:
            return JsonResponse({'status': 'error', 'message': 'Нет прав'}, status=403)

        # Роль проверяется по модели: `choices` — валидация формы, а не
        # ограничение БД, поэтому раньше можно было записать что угодно,
        # включая 'owner'.
        allowed_roles = [
            value for value, _ in GroupMember.ROLE_CHOICES if value != 'owner'
        ]
        if new_role not in allowed_roles:
            return JsonResponse({'status': 'error', 'message': 'Недопустимая роль'}, status=400)

        if target_user == group.owner:
            return JsonResponse({'status': 'error', 'message': 'Нельзя менять роль владельца'}, status=400)
        if target_user == request.user:
            return JsonResponse({'status': 'error', 'message': 'Нельзя менять свою роль'}, status=400)

        membership = GroupMember.objects.get(group=group, user=target_user)
        actor_is_owner = group.owner_id == request.user.id
        target_perms = set(membership.permissions or []) & set(GroupMember.PERMISSION_KEYS)

        try:
            requested_perms = normalize_permissions(data.get('permissions')) \
                if 'permissions' in data else None
        except ValueError as exc:
            return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)

        if not actor_is_owner:
            if membership.role == 'admin' and not (target_perms <= actor_perms):
                return JsonResponse(
                    {'status': 'error', 'message': 'Недостаточно прав для изменения этого администратора'},
                    status=403,
                )
            if new_role == 'admin':
                wanted = set(requested_perms) if requested_perms is not None else set(actor_perms)
                if not (wanted <= actor_perms):
                    return JsonResponse(
                        {'status': 'error', 'message': 'Нельзя выдать права, которых нет у вас'},
                        status=403,
                    )
            # Любой уход с роли «заблокирован», не только обратно в участники.
            # Иначе смена роли на администратора снимала блокировку без права
            # mute_members и заодно копировала права.
            if (
                membership.role == 'muted'
                and new_role != 'muted'
                and 'mute_members' not in actor_perms
            ):
                return JsonResponse(
                    {'status': 'error', 'message': 'Нет прав разблокировать участников'},
                    status=403,
                )
            if new_role == 'muted' and 'mute_members' not in actor_perms:
                return JsonResponse({'status': 'error', 'message': 'Нет прав блокировать участников'}, status=403)

        if new_role == 'admin':
            if requested_perms is None:
                if actor_is_owner:
                    membership.permissions = list(GroupMember.PERMISSION_KEYS)
                else:
                    membership.permissions = sorted(set(actor_perms) & set(GroupMember.PERMISSION_KEYS))
            else:
                membership.permissions = requested_perms
        else:
            membership.permissions = []
        membership.role = new_role
        membership.save(update_fields=['role', 'permissions'])

        return JsonResponse({'status': 'ok'})

    except GroupMember.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Участник не найден в группе'}, status=404)
    except Http404:
        raise
    except Exception:
        logger.exception('Failed to set role')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=400)


@login_required
@rate_limit('api_remove_member', limit=10, period=60)
def api_remove_member(request):
    """Удаление участника из группы"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    try:
        data = json.loads(request.body)
        group_id = data.get('group_id')
        user_id = data.get('user_id')

        group = get_object_or_404(Group, id=group_id)
        target_user = get_object_or_404(User, id=user_id)
        membership = GroupMember.objects.filter(group=group, user=request.user).first()
        actor_perms = group_permissions_for_user(
            request.user, group.id, membership=membership,
            owner_id=group.owner_id,
        )

        if 'remove_members' not in actor_perms:
            return JsonResponse({'status': 'error', 'message': 'Нет прав'}, status=403)

        if target_user == group.owner:
            return JsonResponse({'status': 'error', 'message': 'Нельзя удалить владельца'}, status=400)

        target_membership = GroupMember.objects.filter(
            group=group, user=target_user).first()
        if target_membership is None:
            return JsonResponse({'status': 'error', 'message': 'Участник не найден в группе'}, status=404)
        if membership.role != 'owner' and target_membership.role not in ('member', 'muted'):
            return JsonResponse(
                {'status': 'error', 'message': 'Нельзя удалить администратора'},
                status=403,
            )

        mark_conversation_read(target_user, f'group:{group.id}')
        target_membership.delete()
        return JsonResponse({'status': 'ok'})

    except Http404:
        raise
    except Exception:
        logger.exception('Failed to remove member')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=400)


@login_required
@rate_limit('api_mute_member', limit=10, period=60)
def api_mute_member(request):
    """Блокировка и разблокировка обычного участника группы."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    try:
        data = json.loads(request.body)
        group_id = data.get('group_id')
        user_id = data.get('user_id')
        muted = bool(data.get('muted'))

        group = get_object_or_404(Group, id=group_id)
        target_user = get_object_or_404(User, id=user_id)
        membership = GroupMember.objects.filter(group=group, user=request.user).first()
        actor_perms = group_permissions_for_user(
            request.user, group.id, membership=membership,
            owner_id=group.owner_id,
        )
        if 'mute_members' not in actor_perms:
            return JsonResponse(
                {'status': 'error', 'message': 'Нет прав блокировать участников'},
                status=403,
            )
        if target_user == group.owner:
            return JsonResponse(
                {'status': 'error', 'message': 'Нельзя заблокировать владельца'}, status=400)
        target_membership = GroupMember.objects.filter(
            group=group, user=target_user).first()
        if target_membership is None:
            return JsonResponse(
                {'status': 'error', 'message': 'Участник не найден в группе'}, status=404)
        if target_membership.role not in ('member', 'muted'):
            return JsonResponse(
                {'status': 'error', 'message': 'Нельзя заблокировать администратора'},
                status=403,
            )

        target_membership.role = 'muted' if muted else 'member'
        target_membership.permissions = []
        target_membership.save(update_fields=['role', 'permissions'])
        return JsonResponse({'status': 'ok'})

    except Http404:
        raise
    except Exception:
        logger.exception('Failed to mute member')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=400)


def _user_can_access_message(msg, user):
    """Доступ к вложению: участник переписки, группы, подписчик или публичный канал.

    Удалённое сообщение недоступно никому, включая отправителя (П-20).
    """
    if msg.is_deleted:
        return False
    if msg.sender_id == user.id or msg.receiver_id == user.id:
        return True
    if msg.group_id and GroupMember.objects.filter(group_id=msg.group_id, user=user).exists():
        return True
    if msg.channel_id:
        if Channel.objects.filter(id=msg.channel_id, is_private=False).exists():
            return True
        if ChannelMember.objects.filter(channel_id=msg.channel_id, user=user).exists():
            return True
    return False


@login_required
@rate_limit('api_delete_message', limit=30, period=60)
def delete_message(request, message_id):
    """Мягкое удаление сообщения его отправителем.

    Поле `is_deleted` существовало с самого начала, но не выставлялось нигде,
    а в выборках уже стояли фильтры — то есть удаление сообщений отсутствовало
    как функция.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    msg = get_object_or_404(Message, id=message_id, is_deleted=False)
    if not can_delete_message(msg, request.user):
        return JsonResponse(
            {'status': 'error', 'message': 'Нет прав на удаление этого сообщения'},
            status=403,
        )

    with transaction.atomic():
        msg.is_deleted = True
        msg.save(update_fields=['is_deleted', 'updated_at'])
        adjust_notifications_after_message_delete(msg)
        transaction.on_commit(lambda message=msg: broadcast_message_deleted(message))
    return JsonResponse({'status': 'ok'})


@login_required
def download_attachment(request, message_id):
    """Скачивание файла с оригинальным именем"""
    msg = get_object_or_404(Message, id=message_id)
    if not msg.attachment:
        return redirect('main')

    if not _user_can_access_message(msg, request.user):
        return redirect('main')

    file_path = msg.attachment.path if hasattr(msg.attachment, 'path') else msg.attachment.name
    original_name = msg.attachment_original_name or os.path.basename(file_path)

    inline = (
        request.GET.get('inline') == '1'
        and msg.attachment_type in {'image', 'voice'}
    )
    content_type = None
    if inline:
        content_type, _ = mimetypes.guess_type(original_name)
        if not (content_type or '').startswith(('image/', 'audio/', 'video/')):
            inline = False
            content_type = None

    if inline and request.GET.get('thumb') == '1' and msg.attachment_type == 'image':
        try:
            preview = image_preview_path(
                file_path, msg.attachment_hash or msg.id.hex)
            response = FileResponse(open(preview, 'rb'), content_type='image/jpeg')
            response['Content-Disposition'] = 'inline; filename="preview.jpg"'
            response['X-Content-Type-Options'] = 'nosniff'
            response['Cache-Control'] = 'private, max-age=86400'
            return response
        except (OSError, ValueError):
            logger.exception('Не удалось собрать превью %s', msg.id)
            return JsonResponse(
                {'status': 'error', 'message': 'Превью недоступно'},
                status=404,
            )

    try:
        response = FileResponse(
            open(file_path, 'rb'),
            as_attachment=not inline,
            content_type=content_type,
        )
        response['Content-Disposition'] = _content_disposition_header(
            original_name, 'inline' if inline else 'attachment')
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    except FileNotFoundError:
        return JsonResponse({'status': 'error', 'message': 'Файл не найден'}, status=404)


@login_required
@rate_limit('api_heartbeat', limit=60, period=60)
def api_heartbeat(request):
    """Обновление статуса онлайн"""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)

    from django.utils import timezone
    request.user.last_seen = timezone.now()
    request.user.save(update_fields=['last_seen'])
    return JsonResponse({'status': 'ok'})


@login_required
@rate_limit('api_channel_post', limit=10, period=60)
def api_channel_post(request, channel_id):
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Только POST'}, status=405)
    channel = get_object_or_404(Channel, id=channel_id)
    membership = ChannelMember.objects.filter(channel=channel, user=request.user).first()
    if not membership or membership.role not in ['owner', 'admin']:
        return JsonResponse({'status': 'error', 'message': 'Нет прав на публикацию'}, status=403)
    content = request.POST.get('content', '').strip()
    attachment = request.FILES.get('attachment')
    client_key = _parse_client_key(request.POST.get('client_key'))
    if client_key is None:
        return JsonResponse({'status': 'error', 'message': 'Неверный ключ запроса'}, status=400)
    replayed = _replay_client_message(request.user, client_key)
    if replayed is not None:
        return JsonResponse({
            'status': 'ok',
            'message_id': str(replayed.id),
            'cursor': _format_poll_cursor(replayed),
        })
    if not content and not attachment:
        return JsonResponse({'status': 'error', 'message': 'Пустой пост'}, status=400)
    if len(content) > settings.MAX_MESSAGE_LENGTH:
        return JsonResponse({'status': 'error', 'message': 'Слишком длинное'}, status=400)
    attachment_type = 'none'
    attachment_original_name = ''
    if attachment:
        attachment_type, attachment_original_name, error = _validate_attachment(attachment)
        if error:
            return error
    try:
        with transaction.atomic():
            msg = Message.objects.create(
                sender=request.user, channel=channel, receiver=None, group=None,
                content=content, attachment=attachment, attachment_type=attachment_type,
                attachment_original_name=attachment_original_name,
            )
            if content:
                try:
                    with transaction.atomic():
                        mentioned_ids = parse_mentions(content, group=None, channel=channel)
                        if mentioned_ids:
                            msg.mentions = json.dumps(mentioned_ids)
                            msg.save(update_fields=['mentions'])
                            recipients = list(
                                User.objects.filter(
                                    id__in=mentioned_ids,
                                ).exclude(pk=request.user.pk)
                            )
                            create_notifications(
                                recipients,
                                'mention',
                                'Упоминание в канале',
                                f'{request.user.username} упомянул вас в канале: {content[:50]}',
                                url=f'/channel/{channel_id}/',
                                related_message=msg,
                                conversation_key=lambda mentioned_user: conversation_key_for_message(
                                    msg, mentioned_user),
                            )
                except Exception:
                    logger.exception('Failed to process mentions for channel post')

            notify_message_recipients(
                msg,
                ChannelMember.objects.filter(channel_id=channel.id).values_list(
                    'user_id', flat=True),
            )
            _remember_client_message(request.user, client_key, msg)
            transaction.on_commit(
                lambda message=msg: broadcast_message_created(message))
        return JsonResponse({
            'status': 'ok',
            'message_id': str(msg.id),
            'cursor': _format_poll_cursor(msg),
        })
    except IntegrityError:
        replayed = _replay_client_message(request.user, client_key)
        if replayed is not None:
            return JsonResponse({
                'status': 'ok',
                'message_id': str(replayed.id),
                'cursor': _format_poll_cursor(replayed),
            })
        logger.exception('Failed to create channel post')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=500)
    except Exception:
        logger.exception('Failed to create channel post')
        return JsonResponse({'status': 'error', 'message': 'Ошибка сервера'}, status=500)


@login_required
@never_cache
@rate_limit('api_poll', limit=300, period=60)
def api_poll(request):
    """Получение новых сообщений (созданных после курсора `after`) — для автообновления.

    Курсор — ISO-8601 метка времени `created_at` последнего известного
    сообщения и его UUID через `|`. Время упорядочивает сообщения, а UUID
    разрешает совпадение меток времени (создание в одну микросекунду).

    Лимит поднят до 300/мин: клиент опрашивает эндпоинт раз в секунду, то
    есть ~60 запросов в минуту на вкладку, и прежние 30/60 заблокировали бы
    обычную работу теперь, когда лимит действительно применяется (П-6).
    Ответ ограничен `POLL_MAX_MESSAGES`, чтобы запрос без курсора не выгружал
    весь канал целиком (П-6).
    """
    if request.method != 'GET':
        return JsonResponse({'status': 'error', 'message': 'Только GET'}, status=405)

    after_raw = request.GET.get('after')
    after_dt = None
    after_id = None
    if after_raw:
        try:
            after_dt, after_id = _parse_poll_cursor(after_raw)
        except ValueError:
            return JsonResponse({'status': 'error', 'message': 'Неверный after'}, status=400)

    user = request.user
    is_member = True
    user_id = request.GET.get('user_id')
    group_id = request.GET.get('group_id')
    channel_id = request.GET.get('channel_id')

    messages_qs = None

    if user_id:
        try:
            user_id = int(user_id)
        except (ValueError, TypeError):
            return JsonResponse({'status': 'error', 'message': 'Неверный user_id'}, status=400)
        peer = visible_direct_peer(user, user_id)
        if peer is None:
            raise Http404
        messages = load_direct_after(
            user, peer, after_dt, after_id, POLL_MAX_MESSAGES)
        template_name = 'parts/message_list.html'
        conversation_key = f'direct:{peer.id}'
        messages_qs = None

    elif group_id:
        try:
            group = get_object_or_404(Group, id=group_id)
        except ValidationError:
            return JsonResponse(
                {'status': 'error', 'message': 'Неверный group_id'}, status=400)
        group_membership = GroupMember.objects.filter(
            group=group, user=user).first()
        if group_membership is None:
            return JsonResponse({'status': 'error', 'message': 'Нет доступа'}, status=403)
        group_perms = group_permissions_for_user(
            user, group.id, membership=group_membership, owner_id=group.owner_id)
        messages_qs = Message.objects.filter(
            group=group, is_deleted=False
        ).select_related(
            'sender', 'receiver', 'reply_to', 'reply_to__sender',
        ).order_by('created_at', 'id')
        template_name = 'parts/group_message_list.html'
        conversation_key = f'group:{group.id}'

    elif channel_id:
        try:
            channel = get_object_or_404(Channel, id=channel_id)
        except ValidationError:
            return JsonResponse(
                {'status': 'error', 'message': 'Неверный channel_id'}, status=400)
        is_member = ChannelMember.objects.filter(channel=channel, user=user).exists()
        if channel.is_private and not is_member:
            return JsonResponse({'status': 'error', 'message': 'Нет доступа'}, status=403)
        messages_qs = Message.objects.filter(
            channel=channel, is_deleted=False
        ).select_related(
            'sender', 'receiver', 'reply_to', 'reply_to__sender',
        ).order_by('created_at', 'id')
        template_name = 'parts/channel_post_list.html'
        conversation_key = f'channel:{channel.id}'

    else:
        return JsonResponse({'status': 'error', 'message': 'Укажите user_id, group_id или channel_id'}, status=400)

    if messages_qs is not None:
        if after_dt is not None:
            if after_id is not None:
                messages_qs = messages_qs.filter(
                    Q(created_at__gt=after_dt) |
                    Q(created_at=after_dt, id__gt=after_id)
                )
            else:
                messages_qs = messages_qs.filter(created_at__gt=after_dt)

        # С курсором ограничение отдаёт самые старые из новых, и клиент
        # продолжит с последнего. Без курсора нельзя выдавать начало истории
        # как новые сообщения: пустой чат получит хвост, а не старые 30.
        if after_dt is None:
            newest = list(
                messages_qs.order_by('-created_at', '-id')[:POLL_MAX_MESSAGES]
            )
            messages = list(reversed(newest))
        else:
            messages = list(messages_qs[:POLL_MAX_MESSAGES])
        if group_id:
            messages = annotate_message_deletions(
                messages, user, group, actor_membership=group_membership,
                actor_perms=group_perms,
            )

    last_message = messages[-1] if messages else None
    newest_cursor = _format_poll_cursor(last_message) if last_message else ''

    # При опросе раз в секунду пустой ответ приходит гораздо чаще, чем
    # сообщения, поэтому шаблон и лишние UPDATE-запросы выполняем только
    # когда действительно есть что показать.
    html = ''
    if messages:
        from django.template.loader import render_to_string
        html = render_to_string(template_name, {
            'messages': messages,
            'posts': messages,
            'request': request,
            'user': request.user,
        })
        # Пока чат открыт, его уведомления не должны копиться и показываться
        # в других вкладках. Чужой публичный канал не помечаем: человек его
        # только читает и не подписан.
        if not (channel_id and not is_member):
            mark_conversation_read(user, conversation_key)

    return JsonResponse({
        'html': html,
        'preview': last_message.preview_text if last_message else '',
        'peer_id': peer.id if user_id else None,
        'count': len(messages),
        'cursor': newest_cursor or after_raw or '',
    })
