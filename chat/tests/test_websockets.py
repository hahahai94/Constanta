"""Интеграционные тесты WebSocket-чатов через ASGI-приложение.

Проверяем реальный стек Channels: OriginValidator, AuthMiddlewareStack,
URLRouter, consumer'ы и broadcast из HTTP-вьюх. Для SQLite-тестов с async
доступом к БД используется ``TransactionTestCase``.
"""

import asyncio
import uuid
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from chat.models import Channel, ChannelMember, Group, GroupMember, Message
from Constanta.asgi import application
from users.middleware import IPBanMiddleware
from users.models import BannedIP, Notification

User = get_user_model()

ORIGIN = b'http://testserver'


class WebSocketTestMixin:
    def make_client(self, user):
        client = Client()
        client.force_login(user)
        return client

    def ws_headers(self, client=None, origin=ORIGIN):
        headers = []
        if client is not None:
            cookie = client.cookies.get(settings.SESSION_COOKIE_NAME)
            if cookie is not None:
                value = f'{settings.SESSION_COOKIE_NAME}={cookie.value}'
                headers.append((b'cookie', value.encode('latin1')))
        if origin is not None:
            headers.append((b'origin', origin))
        return headers

    async def connect_ws(self, path, client=None, origin=ORIGIN, client_ip=None):
        app = application
        if client_ip is not None:
            async def app(scope, receive, send):
                scope = dict(scope)
                scope['client'] = [client_ip, 1234]
                await application(scope, receive, send)

        communicator = WebsocketCommunicator(
            app, path, headers=self.ws_headers(client, origin),
        )
        connected, detail = await communicator.connect()
        return communicator, connected, detail

    async def disconnect_ws(self, *communicators):
        for communicator in communicators:
            try:
                await communicator.disconnect()
            except Exception:
                pass


class WebSocketAccessTests(WebSocketTestMixin, TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username='ws_access_user', password='pass12345')
        self.group = Group.objects.create(name='WS Access Group', owner=self.user)
        self.channel = Channel.objects.create(name='WS Access Channel', owner=self.user)
        self.client = self.make_client(self.user)

    def test_anonymous_connection_is_rejected(self):
        async def scenario():
            paths = (
                f'/ws/chat/direct/{self.user.id}/',
                f'/ws/chat/group/{self.group.id}/',
                f'/ws/chat/channel/{self.channel.id}/',
            )
            for path in paths:
                with self.subTest(path=path):
                    communicator, connected, code = await self.connect_ws(path)
                    self.assertFalse(connected)
                    self.assertEqual(code, 4401)

        async_to_sync(scenario)()

    def test_hidden_peer_without_history_is_rejected(self):
        hidden = User.objects.create_user(
            username='ws_hidden_peer', password='pass12345', is_active=False,
        )

        async def scenario():
            communicator, connected, code = await self.connect_ws(
                f'/ws/chat/direct/{hidden.id}/', self.client,
            )
            self.assertFalse(connected)
            self.assertEqual(code, 4403)

        async_to_sync(scenario)()

    def test_hidden_peer_with_history_can_connect(self):
        hidden = User.objects.create_user(
            username='ws_hidden_known', password='pass12345',
        )
        Message.objects.create(sender=self.user, receiver=hidden, content='было')
        hidden.is_active = False
        hidden.save(update_fields=['is_active'])

        async def scenario():
            communicator, connected, code = await self.connect_ws(
                f'/ws/chat/direct/{hidden.id}/', self.client,
            )
            self.assertTrue(connected)
            await self.disconnect_ws(communicator)

        async_to_sync(scenario)()

    def test_banned_user_connection_is_rejected(self):
        self.user.banned_at = timezone.now()
        self.user.save(update_fields=['banned_at'])

        async def scenario():
            communicator, connected, code = await self.connect_ws(
                f'/ws/chat/direct/{self.user.id}/', self.client,
            )
            self.assertFalse(connected)
            self.assertEqual(code, 4401)

        async_to_sync(scenario)()

    def test_origin_is_validated(self):
        async def scenario():
            for origin in (None, b'http://evil.example'):
                with self.subTest(origin=origin):
                    communicator, connected, _ = await self.connect_ws(
                        f'/ws/chat/direct/{self.user.id}/',
                        self.client,
                        origin=origin,
                    )
                    self.assertFalse(connected)

        async_to_sync(scenario)()

    def test_direct_chat_with_unknown_peer_is_rejected(self):
        async def scenario():
            communicator, connected, code = await self.connect_ws(
                '/ws/chat/direct/999999/', self.client,
            )
            self.assertFalse(connected)
            self.assertEqual(code, 4403)

        async_to_sync(scenario)()

    def test_non_member_cannot_connect_to_group_or_channel(self):
        other = User.objects.create_user(
            username='ws_outsider', password='pass12345')
        outsider_client = self.make_client(other)

        async def scenario():
            for path in (
                f'/ws/chat/group/{self.group.id}/',
                f'/ws/chat/channel/{self.channel.id}/',
            ):
                with self.subTest(path=path):
                    communicator, connected, code = await self.connect_ws(
                        path, outsider_client,
                    )
                    self.assertFalse(connected)
                    self.assertEqual(code, 4403)

        async_to_sync(scenario)()

    def test_missing_route_is_rejected(self):
        async def scenario():
            communicator, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{uuid.uuid4()}/', self.client,
            )
            self.assertFalse(connected)

        async_to_sync(scenario)()

    @override_settings(DEBUG=False)
    def test_banned_ip_closes_socket_without_events(self):
        async def scenario():
            communicator, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.user.id}/', self.client,
                client_ip='203.0.113.10',
            )
            self.assertTrue(connected)
            try:
                await database_sync_to_async(BannedIP.objects.create)(
                    ip_address='203.0.113.10', reason='тест',
                )
                cache.delete(IPBanMiddleware.CACHE_KEY)
                await communicator.send_json_to({'type': 'ping'})
                event = await communicator.receive_output(timeout=2)
                self.assertEqual(event['type'], 'websocket.close')
                self.assertEqual(event['code'], 4401)
            finally:
                await self.disconnect_ws(communicator)

            communicator, connected, code = await self.connect_ws(
                f'/ws/chat/direct/{self.user.id}/', self.client,
                client_ip='203.0.113.10',
            )
            self.assertFalse(connected)
            self.assertEqual(code, 4401)

        async_to_sync(scenario)()

    @override_settings(DEBUG=True)
    def test_debug_localhost_is_not_blocked_by_ip_ban(self):
        BannedIP.objects.create(ip_address='127.0.0.1', reason='локальный')
        cache.delete(IPBanMiddleware.CACHE_KEY)

        async def scenario():
            communicator, connected, code = await self.connect_ws(
                f'/ws/chat/direct/{self.user.id}/', self.client,
                client_ip='127.0.0.1',
            )
            self.assertTrue(connected, code)
            await self.disconnect_ws(communicator)

        async_to_sync(scenario)()


class DirectChatWebSocketTests(WebSocketTestMixin, TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.sender = User.objects.create_user(
            username='ws_sender', password='pass12345')
        self.receiver = User.objects.create_user(
            username='ws_receiver', password='pass12345')
        self.outsider = User.objects.create_user(
            username='ws_stranger', password='pass12345')
        self.sender_client = self.make_client(self.sender)
        self.receiver_client = self.make_client(self.receiver)
        self.outsider_client = self.make_client(self.outsider)

    def test_created_message_is_delivered_with_personal_html(self):
        async def scenario():
            sender_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.receiver.id}/', self.sender_client,
            )
            self.assertTrue(connected)
            receiver_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.sender.id}/', self.receiver_client,
            )
            self.assertTrue(connected)
            outsider_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.receiver.id}/', self.outsider_client,
            )
            self.assertTrue(connected)
            try:
                await sender_ws.send_json_to({'type': 'ping'})
                self.assertEqual(
                    await sender_ws.receive_json_from(timeout=2),
                    {'type': 'pong'},
                )
                response = await database_sync_to_async(self.sender_client.post)(
                    reverse('api_send'),
                    {'user_id': str(self.receiver.id), 'content': 'Hello via WS'},
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()

                sender_event = await sender_ws.receive_json_from(timeout=2)
                receiver_event = await receiver_ws.receive_json_from(timeout=2)

                for event in (sender_event, receiver_event):
                    self.assertEqual(event['type'], 'message.created')
                    self.assertEqual(event['message_id'], str(data['message_id']))
                    self.assertEqual(event['sender_id'], self.sender.id)
                    self.assertEqual(event['preview'], 'Hello via WS')
                    self.assertEqual(event['cursor'], data['cursor'])
                    self.assertNotIn('html', event)
                    self.assertEqual(event['message']['content'], 'Hello via WS')

                self.assertEqual(sender_event['peer_id'], self.receiver.id)
                self.assertEqual(receiver_event['peer_id'], self.sender.id)
                self.assertEqual(
                    sender_event['conversation_key'], f'direct:{self.receiver.id}')
                self.assertEqual(
                    receiver_event['conversation_key'], f'direct:{self.sender.id}')

                self.assertTrue(sender_event['message']['is_own'])
                self.assertTrue(sender_event['message']['can_delete'])
                self.assertFalse(receiver_event['message']['is_own'])
                self.assertFalse(receiver_event['message']['can_delete'])
                self.assertFalse(sender_event['message']['show_sender'])

                self.assertTrue(await outsider_ws.receive_nothing(timeout=0.2))
            finally:
                await self.disconnect_ws(sender_ws, receiver_ws, outsider_ws)

        async_to_sync(scenario)()

        # Сообщение доставлено в открытый чат — уведомление не должно
        # оставаться непрочитанным.
        notification = Notification.objects.get(
            user=self.receiver,
            conversation_key=f'direct:{self.sender.id}',
        )
        self.assertTrue(notification.is_read)

    def test_burst_messages_in_open_chat_stay_read(self):
        async def scenario():
            receiver_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.sender.id}/', self.receiver_client,
            )
            self.assertTrue(connected)
            try:
                with mock.patch(
                    'chat.consumers.ChatConsumer.read_mark_interval', 0.25,
                ):
                    for text in ('первое', 'второе', 'третье'):
                        response = await database_sync_to_async(
                            self.sender_client.post,
                        )(
                            reverse('api_send'),
                            {
                                'user_id': str(self.receiver.id),
                                'content': text,
                            },
                        )
                        self.assertEqual(response.status_code, 200)
                        event = await receiver_ws.receive_json_from(timeout=2)
                        self.assertEqual(event['type'], 'message.created')
                        self.assertEqual(event['message']['content'], text)
                    await asyncio.sleep(0.4)
                    unread = await database_sync_to_async(
                        lambda: Notification.objects.filter(
                            user=self.receiver, is_read=False,
                        ).count(),
                    )()
                    self.assertEqual(unread, 0)
            finally:
                await self.disconnect_ws(receiver_ws)

        async_to_sync(scenario)()

    def test_deleted_message_is_broadcast_to_participants(self):
        message = Message.objects.create(
            sender=self.sender, receiver=self.receiver, content='Soon deleted')

        async def scenario():
            sender_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.receiver.id}/', self.sender_client,
            )
            self.assertTrue(connected)
            receiver_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.sender.id}/', self.receiver_client,
            )
            self.assertTrue(connected)
            try:
                response = await database_sync_to_async(self.sender_client.post)(
                    reverse('api_delete_message', args=[message.id]),
                )
                self.assertEqual(response.status_code, 200)

                sender_event = await sender_ws.receive_json_from(timeout=2)
                receiver_event = await receiver_ws.receive_json_from(timeout=2)
                self.assertEqual(sender_event['type'], 'message.deleted')
                self.assertEqual(sender_event['message_id'], str(message.id))
                self.assertEqual(
                    sender_event['conversation_key'], f'direct:{self.receiver.id}')
                self.assertEqual(receiver_event['type'], 'message.deleted')
                self.assertEqual(
                    receiver_event['conversation_key'], f'direct:{self.sender.id}')
            finally:
                await self.disconnect_ws(sender_ws, receiver_ws)

        async_to_sync(scenario)()

    def test_typing_is_delivered_only_to_peer(self):
        async def scenario():
            sender_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.receiver.id}/', self.sender_client,
            )
            self.assertTrue(connected)
            receiver_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.sender.id}/', self.receiver_client,
            )
            self.assertTrue(connected)
            outsider_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.receiver.id}/', self.outsider_client,
            )
            self.assertTrue(connected)
            try:
                await sender_ws.send_json_to({'type': 'typing'})
                self.assertTrue(await sender_ws.receive_nothing(timeout=0.2))

                event = await receiver_ws.receive_json_from(timeout=2)
                self.assertEqual(event['type'], 'typing')
                self.assertEqual(event['user_id'], self.sender.id)
                self.assertEqual(
                    event['display_name'], self.sender.get_display_name())
                self.assertEqual(
                    event['conversation_key'], f'direct:{self.sender.id}')
                self.assertTrue(event['active'])
                self.assertTrue(await outsider_ws.receive_nothing(timeout=0.2))

                await sender_ws.send_json_to({
                    'type': 'typing', 'active': False,
                })
                stopped = await receiver_ws.receive_json_from(timeout=2)
                self.assertEqual(stopped['type'], 'typing')
                self.assertEqual(stopped['user_id'], self.sender.id)
                self.assertFalse(stopped['active'])
            finally:
                await self.disconnect_ws(sender_ws, receiver_ws, outsider_ws)

        async_to_sync(scenario)()

    def test_broadcast_failure_does_not_break_http_send_or_delete(self):
        broken_layer = mock.Mock()
        broken_layer.group_send = mock.AsyncMock(
            side_effect=RuntimeError('channel layer is unavailable'))

        with mock.patch('chat.realtime.get_channel_layer', return_value=broken_layer):
            with self.assertLogs('chat.realtime', level='ERROR'):
                response = self.sender_client.post(reverse('api_send'), {
                    'user_id': str(self.receiver.id), 'content': 'Still delivered',
                })
        self.assertEqual(response.status_code, 200)
        message = Message.objects.get(id=response.json()['message_id'])
        self.assertEqual(message.content, 'Still delivered')

        with mock.patch('chat.realtime.get_channel_layer', return_value=broken_layer):
            with self.assertLogs('chat.realtime', level='ERROR'):
                response = self.sender_client.post(
                    reverse('api_delete_message', args=[message.id]))
        self.assertEqual(response.status_code, 200)
        message.refresh_from_db()
        self.assertTrue(message.is_deleted)

    def _expect_socket_closed_without_text(self, revoke):
        phrase = 'секретная фраза'

        async def scenario():
            receiver_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/direct/{self.sender.id}/', self.receiver_client,
            )
            self.assertTrue(connected)
            try:
                # Переписка уже есть: после бана или деактивации её можно
                # продолжить, но открытый сокет новое сообщение не получает.
                seed = await database_sync_to_async(self.sender_client.post)(
                    reverse('api_send'),
                    {'user_id': str(self.receiver.id), 'content': 'до'},
                )
                self.assertEqual(seed.status_code, 200)
                await receiver_ws.receive_json_from(timeout=2)
                await database_sync_to_async(revoke)()
                response = await database_sync_to_async(self.sender_client.post)(
                    reverse('api_send'),
                    {'user_id': str(self.receiver.id), 'content': phrase},
                )
                self.assertEqual(response.status_code, 200)
                event = await receiver_ws.receive_output(timeout=2)
                self.assertEqual(event['type'], 'websocket.close')
                self.assertEqual(event['code'], 4401)
                self.assertNotIn(phrase, str(event))
                self.assertTrue(await receiver_ws.receive_nothing(timeout=0.2))
            finally:
                await self.disconnect_ws(receiver_ws)

        async_to_sync(scenario)()

    def test_logout_closes_open_socket_without_message_text(self):
        self._expect_socket_closed_without_text(self.receiver_client.logout)

    def test_ban_closes_open_socket_without_message_text(self):
        def revoke():
            self.receiver.banned_at = timezone.now()
            self.receiver.save(update_fields=['banned_at'])

        self._expect_socket_closed_without_text(revoke)

    def test_deactivation_closes_open_socket_without_message_text(self):
        def revoke():
            self.receiver.is_active = False
            self.receiver.save(update_fields=['is_active'])

        self._expect_socket_closed_without_text(revoke)

    def test_password_change_closes_other_session_socket(self):
        def revoke():
            self.receiver.set_password('another-password-123')
            self.receiver.save(update_fields=['password'])

        self._expect_socket_closed_without_text(revoke)


class GroupChatWebSocketTests(WebSocketTestMixin, TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username='group_sender', password='pass12345')
        self.member = User.objects.create_user(
            username='group_member', password='pass12345')
        self.removed = User.objects.create_user(
            username='group_removed', password='pass12345')
        self.group = Group.objects.create(name='WS Group', owner=self.owner)
        GroupMember.objects.create(group=self.group, user=self.owner, role='owner')
        GroupMember.objects.create(group=self.group, user=self.member, role='member')
        GroupMember.objects.create(group=self.group, user=self.removed, role='member')
        self.owner_client = self.make_client(self.owner)
        self.member_client = self.make_client(self.member)
        self.removed_client = self.make_client(self.removed)

    def test_group_message_is_delivered_to_members_only(self):
        async def scenario():
            owner_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.owner_client,
            )
            self.assertTrue(connected)
            member_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.member_client,
            )
            self.assertTrue(connected)
            removed_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.removed_client,
            )
            self.assertTrue(connected)
            try:
                await database_sync_to_async(
                    GroupMember.objects.filter(
                        group=self.group, user=self.removed).delete
                )()
                response = await database_sync_to_async(self.owner_client.post)(
                    reverse('api_send'),
                    {'group_id': str(self.group.id), 'content': 'Group update'},
                )
                self.assertEqual(response.status_code, 200)

                owner_event = await owner_ws.receive_json_from(timeout=2)
                member_event = await member_ws.receive_json_from(timeout=2)
                self.assertEqual(owner_event['type'], 'message.created')
                self.assertEqual(member_event['type'], 'message.created')
                self.assertEqual(
                    owner_event['conversation_key'], f'group:{self.group.id}')
                self.assertNotIn('html', owner_event)
                self.assertNotIn('html', member_event)
                self.assertTrue(owner_event['message']['is_own'])
                self.assertFalse(member_event['message']['is_own'])
                self.assertEqual(
                    member_event['message']['sender']['username'],
                    'group_sender',
                )
                self.assertEqual(
                    member_event['message']['content'], 'Group update')
                self.assertTrue(member_event['message']['show_sender'])
                self.assertFalse(owner_event['message']['show_sender'])

                # После исключения из группы сообщение уже не доставляется.
                self.assertTrue(await removed_ws.receive_nothing(timeout=0.2))
            finally:
                await self.disconnect_ws(owner_ws, member_ws, removed_ws)

        async_to_sync(scenario)()

        self.assertTrue(Notification.objects.get(
            user=self.member, conversation_key=f'group:{self.group.id}',
        ).is_read)
        self.assertFalse(Notification.objects.filter(
            user=self.removed, conversation_key=f'group:{self.group.id}',
        ).exists())

    def test_typing_is_delivered_to_group_members_only(self):
        async def scenario():
            owner_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.owner_client,
            )
            self.assertTrue(connected)
            member_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.member_client,
            )
            self.assertTrue(connected)
            removed_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.removed_client,
            )
            self.assertTrue(connected)
            try:
                # Исключённый участник больше не может рассылать «печатает».
                await database_sync_to_async(
                    GroupMember.objects.filter(
                        group=self.group, user=self.removed).delete
                )()
                await removed_ws.send_json_to({'type': 'typing'})
                self.assertTrue(await owner_ws.receive_nothing(timeout=0.2))
                self.assertTrue(await member_ws.receive_nothing(timeout=0.2))

                await owner_ws.send_json_to({'type': 'typing'})
                event = await member_ws.receive_json_from(timeout=2)
                self.assertEqual(event['type'], 'typing')
                self.assertEqual(event['user_id'], self.owner.id)
                self.assertEqual(
                    event['display_name'], self.owner.get_display_name())
                self.assertEqual(
                    event['conversation_key'], f'group:{self.group.id}')
                self.assertTrue(event['active'])

                # Отправитель не видит собственный индикатор, исключённый —
                # не получает его вовсе.
                self.assertTrue(await owner_ws.receive_nothing(timeout=0.2))
                self.assertTrue(await removed_ws.receive_nothing(timeout=0.2))
            finally:
                await self.disconnect_ws(owner_ws, member_ws, removed_ws)

        async_to_sync(scenario)()

    def test_muted_member_does_not_send_typing_but_receives_it(self):
        async def scenario():
            await database_sync_to_async(
                GroupMember.objects.filter(
                    group=self.group, user=self.member,
                ).update
            )(role='muted', permissions=[])
            owner_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.owner_client,
            )
            self.assertTrue(connected)
            member_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/group/{self.group.id}/', self.member_client,
            )
            self.assertTrue(connected)
            try:
                await member_ws.send_json_to({'type': 'typing', 'active': True})
                self.assertTrue(await owner_ws.receive_nothing(timeout=0.2))

                await owner_ws.send_json_to({'type': 'typing', 'active': True})
                event = await member_ws.receive_json_from(timeout=2)
                self.assertEqual(event['type'], 'typing')
                self.assertEqual(event['user_id'], self.owner.id)
            finally:
                await self.disconnect_ws(owner_ws, member_ws)

        async_to_sync(scenario)()


class ChannelWebSocketTests(WebSocketTestMixin, TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(
            username='channel_owner_ws', password='pass12345')
        self.subscriber = User.objects.create_user(
            username='channel_sub_ws', password='pass12345')
        self.channel = Channel.objects.create(name='WS Channel', owner=self.owner)
        ChannelMember.objects.create(
            channel=self.channel, user=self.owner, role='owner')
        ChannelMember.objects.create(
            channel=self.channel, user=self.subscriber, role='subscriber')
        self.owner_client = self.make_client(self.owner)
        self.subscriber_client = self.make_client(self.subscriber)

    def test_channel_post_is_delivered_to_subscribers(self):
        async def scenario():
            subscriber_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/channel/{self.channel.id}/', self.subscriber_client,
            )
            self.assertTrue(connected)
            try:
                response = await database_sync_to_async(self.owner_client.post)(
                    reverse('api_channel_post', args=[self.channel.id]),
                    {'content': 'Channel update'},
                )
                self.assertEqual(response.status_code, 200)

                event = await subscriber_ws.receive_json_from(timeout=2)
                self.assertEqual(event['type'], 'message.created')
                self.assertEqual(
                    event['conversation_key'], f'channel:{self.channel.id}')
                self.assertEqual(event['preview'], 'Channel update')
                self.assertEqual(event['cursor'], response.json()['cursor'])
                self.assertNotIn('html', event)
                self.assertEqual(event['message']['kind'], 'channel')
                self.assertEqual(event['message']['content'], 'Channel update')
            finally:
                await self.disconnect_ws(subscriber_ws)

        async_to_sync(scenario)()

        self.assertTrue(Notification.objects.get(
            user=self.subscriber, conversation_key=f'channel:{self.channel.id}',
        ).is_read)

    def test_channel_has_no_typing_indicator(self):
        async def scenario():
            owner_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/channel/{self.channel.id}/', self.owner_client,
            )
            self.assertTrue(connected)
            subscriber_ws, connected, _ = await self.connect_ws(
                f'/ws/chat/channel/{self.channel.id}/', self.subscriber_client,
            )
            self.assertTrue(connected)
            try:
                await subscriber_ws.send_json_to({'type': 'typing'})
                self.assertTrue(await owner_ws.receive_nothing(timeout=0.2))
                self.assertTrue(
                    await subscriber_ws.receive_nothing(timeout=0.2))
            finally:
                await self.disconnect_ws(owner_ws, subscriber_ws)

        async_to_sync(scenario)()


class WebSocketFrontendContractTests(SimpleTestCase):
    """Проверяет обвязку клиента и сервера, которую не видно из WS-тестов."""

    def test_settings_define_asgi_application_and_channel_layer(self):
        self.assertEqual(
            settings.ASGI_APPLICATION, 'Constanta.asgi.application')
        self.assertIn('default', settings.CHANNEL_LAYERS)

    def test_chat_socket_script_included_on_all_chat_pages(self):
        static_dir = Path(settings.BASE_DIR) / 'static' / 'js'
        base = (Path(settings.BASE_DIR) / 'templates' / 'base.html').read_text(
            encoding='utf-8')
        self.assertIn('js/chat-socket.js', base)

        socket_js = (static_dir / 'chat-socket.js').read_text(encoding='utf-8')
        for marker in (
            'createChatSocket', 'WebSocket', "wss:'", "ws:'",
            'scheduleReconnect', '4401', '4403', 'ping', 'pong',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, socket_js)

    def test_chat_pages_wire_ws_path_and_polling_fallback(self):
        static_dir = Path(settings.BASE_DIR) / 'static' / 'js'
        messages_js = (static_dir / 'chat-messages.js').read_text(
            encoding='utf-8')
        channel_js = (static_dir / 'channel.js').read_text(encoding='utf-8')
        private_js = (static_dir / 'chat-private.js').read_text(encoding='utf-8')
        group_js = (static_dir / 'chat-group.js').read_text(encoding='utf-8')

        self.assertIn('/ws/chat/direct/', private_js)
        self.assertIn('/ws/chat/group/', group_js)
        self.assertIn('/ws/chat/channel/', channel_js)
        self.assertIn('createChatSocket', messages_js)
        self.assertIn('createChatSocket', channel_js)
        self.assertIn('appendUniqueMessages', messages_js)
        self.assertIn('appendUniqueMessages', channel_js)
        # Polling остаётся резервом и при отсутствии WebSocket, и при обрыве.
        self.assertIn('window.doPoll', messages_js)
        self.assertIn('doPoll', channel_js)
        self.assertIn('isConnected', channel_js)
        # Статус «печатает» есть в личных чатах и группах, но не в каналах.
        self.assertIn('chat-header-status', messages_js)
        self.assertIn('sendTyping', messages_js)
        self.assertIn('typingShowName', messages_js)
        self.assertIn('typingShowName: true', group_js)
        self.assertIn('печатает', messages_js)
        self.assertNotIn('chat-header-status', channel_js)

        templates_dir = Path(settings.BASE_DIR) / 'templates'
        for name in ('index.html', 'group_chat.html'):
            source = (templates_dir / name).read_text(encoding='utf-8')
            with self.subTest(template=name):
                self.assertIn('id="chat-header-status"', source)
                self.assertNotIn('typing-indicator', source)


class WebSocketCSPTests(TestCase):
    def test_csp_allows_websocket_to_same_host(self):
        response = self.client.get('/auth/')
        self.assertEqual(response.status_code, 200)
        csp = response['Content-Security-Policy']
        connect_src = next(
            item.strip()
            for item in csp.split(';')
            if item.strip().startswith('connect-src')
        )
        host = response.wsgi_request.get_host()
        self.assertIn('ws://' + host, connect_src)
        self.assertIn('wss://' + host, connect_src)
