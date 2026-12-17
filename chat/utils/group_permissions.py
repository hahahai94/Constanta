"""Права участников групп: единая проверка для API, шаблонов и WebSocket."""

from chat.models import Group, GroupMember


def normalize_permissions(values):
    """Приводит присланный список прав к допустимым ключам без дублей."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        raise ValueError('Недопустимый список прав')
    result = []
    for value in values:
        if not isinstance(value, str) or value not in ALL_KEYS:
            raise ValueError('Недопустимое право')
        if value not in result:
            result.append(value)
    return result


ALL_KEYS = set(GroupMember.PERMISSION_KEYS)


def group_permissions_for_user(user, group_id, membership=None, owner_id=None):
    """Возвращает множество прав пользователя в группе."""
    if not user or not getattr(user, 'is_authenticated', False):
        return set()
    if owner_id is None:
        owner_id = Group.objects.filter(id=group_id).values_list(
            'owner_id', flat=True).first()
    if owner_id == user.id:
        return set(ALL_KEYS)
    if membership is None:
        membership = GroupMember.objects.filter(group_id=group_id, user=user).first()
    if membership is None:
        return set()
    if membership.role == 'owner':
        return set(ALL_KEYS)
    if membership.role == 'admin':
        return set(membership.permissions or []) & ALL_KEYS
    return set()


def can_delete_message(message, user, group=None, actor_membership=None,
                        actor_perms=None, sender_membership=None):
    """Может ли пользователь удалить сообщение в группе.

    Владелец может всё, автор — своё. Администратор с правом
    ``delete_messages`` удаляет сообщения участников, но не владельца.
    Сообщения администраторов он может удалять только при наличии права
    ``manage_roles`` (управление администраторами).
    """
    if message.sender_id == user.id:
        return True
    if message.group_id is None:
        return False
    if group is None:
        group = Group.objects.filter(id=message.group_id).only(
            'id', 'owner_id').first()
    if group is None:
        return False
    if group.owner_id == user.id:
        return True
    if actor_perms is None:
        actor_perms = group_permissions_for_user(
            user, group.id, membership=actor_membership,
            owner_id=group.owner_id,
        )
    if 'delete_messages' not in actor_perms:
        return False
    if message.sender_id == group.owner_id:
        return False
    if sender_membership is None:
        sender_membership = GroupMember.objects.filter(
            group_id=group.id, user_id=message.sender_id).only('role').first()
    if sender_membership is not None and sender_membership.role == 'owner':
        return False
    if sender_membership is not None and sender_membership.role == 'admin':
        return 'manage_roles' in actor_perms
    return True


def annotate_message_deletions(messages, user, group, actor_membership=None,
                               actor_perms=None):
    """Проставляет ``msg.can_delete`` для рендера кнопок удаления."""
    messages = list(messages)
    if actor_perms is None:
        actor_perms = group_permissions_for_user(
            user, group.id, membership=actor_membership,
            owner_id=group.owner_id,
        )
    sender_ids = {
        msg.sender_id for msg in messages
        if msg.sender_id is not None and msg.sender_id != user.id
    }
    sender_memberships = {
        gm.user_id: gm
        for gm in GroupMember.objects.filter(
            group=group, user_id__in=sender_ids
        ).only('user_id', 'role')
    }
    for msg in messages:
        msg.can_delete = can_delete_message(
            msg, user, group=group, actor_perms=actor_perms,
            sender_membership=sender_memberships.get(msg.sender_id),
        )
    return messages


def member_action_flags(actor_user, group, actor_perms, target):
    """Какие действия доступны актору над конкретным участником."""
    none = {'role': False, 'mute': False, 'remove': False}
    if (
        target.user_id == group.owner_id
        or target.role == 'owner'
        or target.user_id == actor_user.id
    ):
        return none

    actor_is_owner = group.owner_id == actor_user.id
    target_perms = set(target.permissions or []) & ALL_KEYS

    if actor_is_owner:
        can_role = target.role in ('member', 'admin')
    elif 'manage_roles' in actor_perms:
        if target.role == 'member':
            can_role = True
        elif target.role == 'admin':
            can_role = target_perms <= actor_perms
        else:
            can_role = False
    else:
        can_role = False

    can_mute = (
        target.role in ('member', 'muted')
        and (actor_is_owner or 'mute_members' in actor_perms)
    )
    can_remove = (
        actor_is_owner
        or (
            'remove_members' in actor_perms
            and target.role in ('member', 'muted')
        )
    )
    return {'role': can_role, 'mute': can_mute, 'remove': can_remove}
