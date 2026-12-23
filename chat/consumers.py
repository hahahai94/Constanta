import asyncio
import logging
import time
from importlib import import_module

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.utils.crypto import constant_time_compare

from chat.models import ChannelMember, GroupMember, Message
from chat.realtime import (
    build_message_event,
    channel_chat_group_name,
    direct_chat_group_name,
    group_chat_group_name,
    message_belongs_to_user,
)
from chat.utils.notifications import mark_conversation_read
from chat.utils.peers import visible_direct_peer
from users.middleware import IPBanMiddleware
from users.utils import scope_client_ip

User = get_user_model()
logger = logging.getLogger(__name__)


def _user_is_allowed(user):
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and getattr(user, 'banned_at', None) is None
    )


def _session_matches_user(session_key, user):
    """Сессия ещё в хранилище и метка пароля совпадает с текущим пользователем.

    Выход удаляет сессию, смена пароля на другом устройстве меняет метку.
    Объект в ``scope`` при подключении этого не видит.
    """
    if not session_key or user is None:
        return False
    store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
    data = store.load()
    if str(data.get(SESSION_KEY) or '') != str(user.pk):
        return False
    session_hash = data.get(HASH_SESSION_KEY) or ''
    if not session_hash:
        return False
    return constant_time_compare(str(session_hash), user.get_session_auth_hash())


class ChatConsumer(AsyncJsonWebsocketConsumer):
    """Общая логика WebSocket-чата для личных, групповых сообщений и каналов."""

    group_name = None
    conversation_key = ''
    typing_enabled = False
    typing_min_interval = 1.0
    last_typing_at = 0.0
    read_mark_interval = 3.0
    last_read_mark_at = 0.0

    async def connect(self):
        if await self._drop_if_revoked():
            return

        user = self.scope.get('user')
        if not await database_sync_to_async(self.has_access)(user):
            await self.close(code=4403)
            return

        self.group_name = self.get_group_name(user)
        self.last_typing_at = 0.0
        self.last_read_mark_at = 0.0
        self._read_mark_timer = None
        self._read_mark_task = None
        try:
            await self.channel_layer.group_add(self.group_name, self.channel_name)
        except Exception:
            logger.exception(
                'Failed to join WebSocket group %s', self.group_name)
            self.group_name = None
            await self.close(code=1011)
            return
        await self.accept()

    async def disconnect(self, close_code):
        timer = getattr(self, '_read_mark_timer', None)
        if timer is not None:
            timer.cancel()
            self._read_mark_timer = None
        task = getattr(self, '_read_mark_task', None)
        if task is not None and not task.done():
            task.cancel()
        if self.group_name:
            try:
                await self.channel_layer.group_discard(
                    self.group_name, self.channel_name,
                )
            except Exception:
                logger.exception(
                    'Failed to leave WebSocket group %s', self.group_name)
            self.group_name = None

    async def receive_json(self, content, **kwargs):
        if await self._drop_if_revoked():
            return
        if not isinstance(content, dict):
            return
        if content.get('type') == 'ping':
            await self.send_json({'type': 'pong'})
            return
        if content.get('type') == 'typing':
            await self._handle_typing(content)

    def _connection_revoked(self):
        """Бан IP, бан аккаунта, выход, смена пароля или деактивация."""
        if IPBanMiddleware.is_ip_blocked(scope_client_ip(self.scope)):
            return True
        scope_user = self.scope.get('user')
        if not getattr(scope_user, 'is_authenticated', False):
            return True
        fresh = User.objects.filter(pk=scope_user.pk).first()
        if not _user_is_allowed(fresh):
            return True
        session = self.scope.get('session')
        session_key = getattr(session, 'session_key', None)
        return not _session_matches_user(session_key, fresh)

    async def _drop_if_revoked(self):
        """Закрывает сокет кодом 4401 и не даёт отправить текст события."""
        if getattr(self, '_kicked', False):
            return True
        if not await database_sync_to_async(self._connection_revoked)():
            return False
        self._kicked = True
        await self.close(code=4401)
        return True

    def allows_typing(self, user):
        """Можно ли с этого кадра разослать «печатает». Канал индикатор не шлёт."""
        return self.has_access(user)

    async def _handle_typing(self, content):
        # В каналах «печатает» не имеет смысла: там много подписчиков и
        # публикации, а не диалог. Индикатор включён только для личных
        # чатов и групп.
        if not self.typing_enabled or not self.group_name:
            return
        user = self.scope.get('user')
        if not _user_is_allowed(user):
            return

        active = bool(content.get('active', True))
        now = time.monotonic()
        # Клиент присылает событие при каждом изменении текста, поэтому
        # ограничиваем частоту на стороне сервера. Остановку не throttl'им:
        # иначе индикатор мог бы «зависнуть» ещё на несколько секунд.
        if active and now - self.last_typing_at < self.typing_min_interval:
            return
        if active:
            self.last_typing_at = now

        # На каждом кадре: членство актуально, а в группе роль не «заблокирован».
        # Чтение входящих от этого не зависит.
        if not await database_sync_to_async(self.allows_typing)(user):
            return

        await self.channel_layer.group_send(self.group_name, {
            'type': 'chat.typing',
            'user_id': user.id,
            'display_name': user.get_display_name(),
            'active': active,
            'sender_channel': self.channel_name,
        })

    async def chat_typing(self, event):
        if await self._drop_if_revoked():
            return
        if event.get('sender_channel') == self.channel_name:
            return
        user = self.scope.get('user')
        if not _user_is_allowed(user):
            return
        # Событие могло прийти участнику, которого уже исключили из группы:
        # проверяем актуальный доступ и не показываем ему чужой индикатор.
        if not await database_sync_to_async(self.has_access)(user):
            return
        await self.send_json({
            'type': 'typing',
            'user_id': event.get('user_id'),
            'display_name': event.get('display_name') or '',
            # Ключ чата считаем со своей стороны: для личного чата он
            # указывает на собеседника, а не на отправителя события.
            'conversation_key': self.conversation_key,
            'active': bool(event.get('active', True)),
        })

    def has_access(self, user):
        raise NotImplementedError

    def get_group_name(self, user):
        raise NotImplementedError

    @database_sync_to_async
    def _load_message(self, message_id, include_deleted=False):
        queryset = Message.objects.select_related(
            'sender', 'receiver', 'group', 'channel',
            'reply_to', 'reply_to__sender',
        )
        if not include_deleted:
            queryset = queryset.filter(is_deleted=False)
        try:
            message = queryset.get(id=message_id)
        except (Message.DoesNotExist, ValueError, TypeError):
            return None
        user = self.scope.get('user')
        if not _user_is_allowed(user):
            return None
        if message.group_id is not None:
            membership = GroupMember.objects.filter(
                group_id=message.group_id, user_id=user.id,
            ).first()
            if membership is None:
                return None
            message._viewer_membership = membership
        elif not message_belongs_to_user(message, user):
            return None
        return message

    def _mark_conversation_read(self):
        # Чат открыт, пока жива WebSocket-страница: новое сообщение сразу
        # считается прочитанным, иначе уведомления копились бы, потому что
        # активный HTTP-polling при работающем сокете не выполняется.
        try:
            mark_conversation_read(self.scope['user'], self.conversation_key)
        except Exception:
            logger.exception(
                'Failed to mark conversation %s as read',
                self.conversation_key,
            )

    async def _mark_read_and_remember(self):
        await database_sync_to_async(self._mark_conversation_read)()
        self.last_read_mark_at = time.monotonic()

    def _schedule_trailing_read_mark(self, delay):
        if getattr(self, '_read_mark_timer', None) is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def fire():
            self._read_mark_timer = None
            task = getattr(self, '_read_mark_task', None)
            if task is not None and not task.done():
                return
            self._read_mark_task = loop.create_task(self._trailing_read_mark())

        self._read_mark_timer = loop.call_later(max(delay, 0.0), fire)

    async def _trailing_read_mark(self):
        if await self._drop_if_revoked():
            return
        await self._mark_read_and_remember()

    async def chat_message(self, event):
        if await self._drop_if_revoked():
            return
        message = await self._load_message(event.get('message_id'))
        if message is None:
            return
        payload = await database_sync_to_async(build_message_event)(
            message, self.scope['user'],
        )
        now = time.monotonic()
        elapsed = now - self.last_read_mark_at
        if elapsed >= self.read_mark_interval:
            await self._mark_read_and_remember()
        else:
            # Серия сообщений в открытом чате: первое уже прочитано, но
            # уведомления следующих нельзя оставлять непрочитанными, иначе
            # при работающем WebSocket HTTP-polling их не подчистит.
            self._schedule_trailing_read_mark(
                self.read_mark_interval - elapsed,
            )
        await self.send_json(payload)

    async def chat_message_deleted(self, event):
        if await self._drop_if_revoked():
            return
        message = await self._load_message(
            event.get('message_id'), include_deleted=True,
        )
        if message is None:
            return
        await self.send_json({
            'type': 'message.deleted',
            'message_id': str(message.id),
            'conversation_key': self.conversation_key,
        })


class DirectChatConsumer(ChatConsumer):
    typing_enabled = True

    def has_access(self, user):
        peer_id = self.scope['url_route']['kwargs']['user_id']
        return visible_direct_peer(user, peer_id) is not None

    def get_group_name(self, user):
        peer_id = self.scope['url_route']['kwargs']['user_id']
        self.conversation_key = f'direct:{peer_id}'
        return direct_chat_group_name(user.id, peer_id)


class GroupChatConsumer(ChatConsumer):
    typing_enabled = True

    def has_access(self, user):
        group_id = self.scope['url_route']['kwargs']['group_id']
        return GroupMember.objects.filter(
            group_id=group_id, user_id=user.id,
        ).exists()

    def allows_typing(self, user):
        group_id = self.scope['url_route']['kwargs']['group_id']
        role = GroupMember.objects.filter(
            group_id=group_id, user_id=user.id,
        ).values_list('role', flat=True).first()
        return role is not None and role != 'muted'

    def get_group_name(self, user):
        group_id = self.scope['url_route']['kwargs']['group_id']
        self.conversation_key = f'group:{group_id}'
        return group_chat_group_name(group_id)


class ChannelChatConsumer(ChatConsumer):
    def has_access(self, user):
        channel_id = self.scope['url_route']['kwargs']['channel_id']
        return ChannelMember.objects.filter(
            channel_id=channel_id, user_id=user.id,
        ).exists()

    def get_group_name(self, user):
        channel_id = self.scope['url_route']['kwargs']['channel_id']
        self.conversation_key = f'channel:{channel_id}'
        return channel_chat_group_name(channel_id)
