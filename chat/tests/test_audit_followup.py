"""Узкие проверки поломок, которые аудит оставил после прошлого прохода."""

import asyncio
from datetime import timedelta
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from chat.models import Channel, ChannelMember, Group, GroupMember, Message
from chat.models.client_request import MessageClientRequest
from chat.views.api import POLL_MAX_MESSAGES
from Constanta.body_limit import LimitedBodyASGI, max_request_body
from users.models import Notification

User = get_user_model()
ROOT = Path(__file__).resolve().parents[2]


class EmptyEnterClientTests(TestCase):
    def test_empty_submit_resets_sending_flag(self):
        source = (ROOT / 'static' / 'js' / 'chat-messages.js').read_text(encoding='utf-8')
        self.assertIn('if (!handedOff)', source)
        self.assertIn('sending = false', source)
        empty_block = source.split('if (!textContent && !hasFile)', 1)[1]
        empty_block = empty_block.split("formData.set('content'", 1)[0]
        self.assertIn('return;', empty_block)
        self.assertIn('.finally(finishSend)', source)
        self.assertIn('if (!handedOff)', source)
        self.assertRegex(source, r'if \(!handedOff\) \{\s*sending = false;')


class IdempotentSendTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='idem_user', password='123')
        self.peer = User.objects.create_user(username='idem_peer', password='456')
        self.client.login(username='idem_user', password='123')

    def test_retry_with_same_key_returns_the_saved_message(self):
        payload = {
            'user_id': self.peer.id,
            'content': 'один раз',
            'client_key': 'retry-key-01',
        }
        first = self.client.post('/api/send/', payload)
        second = self.client.post('/api/send/', payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()['message_id'], second.json()['message_id'])
        self.assertEqual(
            Message.objects.filter(sender=self.user, content='один раз').count(), 1)
        self.assertEqual(MessageClientRequest.objects.filter(user=self.user).count(), 1)

    def test_same_key_of_another_user_creates_own_message(self):
        self.client.post('/api/send/', {
            'user_id': self.peer.id,
            'content': 'моё',
            'client_key': 'shared-key-01',
        })
        self.client.logout()
        self.client.login(username='idem_peer', password='456')
        response = self.client.post('/api/send/', {
            'user_id': self.user.id,
            'content': 'чужое',
            'client_key': 'shared-key-01',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Message.objects.filter(content='моё').count(), 1)
        self.assertEqual(Message.objects.filter(content='чужое').count(), 1)

    def test_client_sends_request_key(self):
        source = (ROOT / 'static' / 'js' / 'chat-messages.js').read_text(encoding='utf-8')
        self.assertIn("formData.set('client_key', pendingClientKey)", source)
        self.assertIn('pendingClientKey = \'\'', source)


class CatchupClientTests(TestCase):
    def test_catchup_continues_after_rate_limit_and_full_pages(self):
        source = (ROOT / 'static' / 'js' / 'chat-messages.js').read_text(encoding='utf-8')
        self.assertIn('r.status === 429', source)
        self.assertIn('scheduleCatchup(CATCHUP_RETRY_MS)', source)
        self.assertIn('CATCHUP_PAGES = 20', source)
        self.assertIn('CATCHUP_PAUSE_MS = 200', source)
        self.assertNotIn('CATCHUP_PAGES = 5', source)
        rate_block = source.split('if (data && data.rateLimited)', 1)[1]
        rate_block = rate_block.split('payload = data;', 1)[0]
        self.assertNotIn('catchupBudget = 0', rate_block)


class PollWithoutCursorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='poll_user', password='123')
        self.peer = User.objects.create_user(username='poll_peer', password='456')
        self.client.login(username='poll_user', password='123')

    def _stamp_direct(self, count):
        base = timezone.now()
        created = []
        for index in range(count):
            message = Message.objects.create(
                sender=self.peer, receiver=self.user, content=f'direct-{index}')
            Message.objects.filter(pk=message.pk).update(
                created_at=base + timedelta(seconds=index))
            created.append(message)
        return created

    def test_direct_poll_without_after_returns_newest_not_oldest(self):
        created = self._stamp_direct(POLL_MAX_MESSAGES + 5)
        response = self.client.get(reverse('api_poll'), {'user_id': self.peer.id})
        data = response.json()
        self.assertNotIn('html', data)
        ids = [message['id'] for message in data['messages']]
        self.assertEqual(data['count'], POLL_MAX_MESSAGES)
        self.assertNotIn(str(created[0].id), ids)
        self.assertIn(str(created[-1].id), ids)

    def test_group_poll_without_after_returns_newest_not_oldest(self):
        group = Group.objects.create(name='PollGroup', owner=self.user)
        GroupMember.objects.create(group=group, user=self.user, role='owner')
        base = timezone.now()
        created = []
        for index in range(POLL_MAX_MESSAGES + 5):
            message = Message.objects.create(
                sender=self.user, group=group, content=f'group-{index}')
            Message.objects.filter(pk=message.pk).update(
                created_at=base + timedelta(seconds=index))
            created.append(message)
        response = self.client.get(reverse('api_poll'), {'group_id': str(group.id)})
        data = response.json()
        self.assertNotIn('html', data)
        contents = [message['content'] for message in data['messages']]
        self.assertEqual(data['count'], POLL_MAX_MESSAGES)
        self.assertNotIn('group-0', contents)
        self.assertIn(f'group-{POLL_MAX_MESSAGES + 4}', contents)
        self.assertNotIn(str(created[0].id), [m['id'] for m in data['messages']])

    def test_client_does_not_append_history_older_than_cursor(self):
        source = (ROOT / 'static' / 'js' / 'chat-common.js').read_text(encoding='utf-8')
        self.assertIn('window.filterMessagesAfterCursor', source)
        messages = (ROOT / 'static' / 'js' / 'chat-messages.js').read_text(encoding='utf-8')
        self.assertIn('filterMessagesAfterCursor(', messages)
        self.assertIn('pollState.cursor', messages)


class UnreadUniquenessTests(TestCase):
    def test_duplicate_unread_rows_are_rejected_without_partial_index(self):
        user = User.objects.create_user(username='slot_user', password='123')
        Notification.objects.create(
            user=user, notification_type='message', title='чат', message='раз',
            conversation_key='direct:1', unread_count=1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Notification.objects.create(
                    user=user, notification_type='message', title='чат', message='два',
                    conversation_key='direct:1', unread_count=1)

        constraint_names = {
            constraint.name
            for constraint in Notification._meta.constraints
        }
        self.assertIn('uniq_unread_slot_notification', constraint_names)
        unique = next(
            constraint for constraint in Notification._meta.constraints
            if constraint.name == 'uniq_unread_slot_notification'
        )
        self.assertIsNone(unique.condition)
        self.assertEqual(
            list(unique.fields), ['user', 'conversation_key', 'unread_slot'])

        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, 'notifications')
        slot = constraints.get('uniq_unread_slot_notification')
        self.assertIsNotNone(slot)
        self.assertTrue(slot['unique'])

    def test_read_chat_can_open_a_new_unread_row(self):
        user = User.objects.create_user(username='slot_reader', password='123')
        note = Notification.objects.create(
            user=user, notification_type='message', title='чат', message='раз',
            conversation_key='direct:2')
        note.is_read = True
        note.save(update_fields=['is_read', 'updated_at'])
        again = Notification.objects.create(
            user=user, notification_type='message', title='чат', message='два',
            conversation_key='direct:2')
        self.assertEqual(again.unread_slot, 'open')
        self.assertIsNone(Notification.objects.get(pk=note.pk).unread_slot)


class ChannelNotifyBatchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(username='batch_owner', password='123')
        self.channel = Channel.objects.create(name='Batch', owner=self.owner)
        ChannelMember.objects.create(
            channel=self.channel, user=self.owner, role='owner')
        self.subscribers = []
        for index in range(8):
            user = User.objects.create_user(
                username=f'batch_sub_{index}', password='123')
            ChannelMember.objects.create(
                channel=self.channel, user=user, role='subscriber')
            self.subscribers.append(user)
        self.client.force_login(self.owner)

    def test_channel_post_writes_notifications_in_a_batch(self):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse('api_channel_post', args=[self.channel.id]),
                {'content': 'всем сразу'},
            )
        self.assertEqual(response.status_code, 200)
        notes = Notification.objects.filter(
            notification_type='message',
            conversation_key=f'channel:{self.channel.id}',
        )
        self.assertEqual(notes.count(), 8)
        inserts = [
            query['sql'] for query in captured.captured_queries
            if 'INSERT' in query['sql'] and 'notifications' in query['sql'].lower()
        ]
        self.assertLessEqual(len(inserts), 2)
        per_user_updates = [
            query['sql'] for query in captured.captured_queries
            if query['sql'].lstrip().upper().startswith('UPDATE')
            and 'notifications' in query['sql'].lower()
        ]
        self.assertLessEqual(len(per_user_updates), 2)


class BodyLimitCloseTests(TestCase):
    def test_oversized_content_length_does_not_read_the_body(self):
        reads = {'n': 0}

        async def inner(scope, receive, send):
            raise AssertionError('приложение не должно получить гигантское тело')

        app = LimitedBodyASGI(inner)

        async def scenario():
            async def receive():
                reads['n'] += 1
                return {
                    'type': 'http.request',
                    'body': b'x' * 1024,
                    'more_body': True,
                }

            sent = []

            async def send(message):
                sent.append(message)

            limit = max_request_body()
            await app({
                'type': 'http',
                'headers': [(b'content-length', str(limit + 50_000_000).encode())],
            }, receive, send)
            return sent

        sent = async_to_sync(scenario)()
        self.assertEqual(reads['n'], 0)
        self.assertEqual(sent[0]['status'], 400)
        self.assertIn('Файл слишком большой', sent[1]['body'].decode())

    def test_get_after_wrapper_returns_response_instead_of_hanging(self):
        seen = {}

        async def inner(scope, receive, send):
            first = await receive()
            seen['first'] = first['type']
            followup = await asyncio.wait_for(receive(), timeout=1)
            seen['followup'] = followup['type']
            await send({
                'type': 'http.response.start',
                'status': 200,
                'headers': [(b'content-type', b'text/plain')],
            })
            await send({
                'type': 'http.response.body',
                'body': b'ok',
                'more_body': False,
            })

        app = LimitedBodyASGI(inner)

        async def scenario():
            pending = [
                {'type': 'http.request', 'body': b'', 'more_body': False},
                {'type': 'http.disconnect'},
            ]

            async def receive():
                if pending:
                    return pending.pop(0)
                await asyncio.Future()

            sent = []

            async def send(message):
                sent.append(message)

            await asyncio.wait_for(
                app({'type': 'http', 'method': 'GET', 'headers': []}, receive, send),
                timeout=2,
            )
            return sent

        sent = async_to_sync(scenario)()
        self.assertEqual(seen['first'], 'http.request')
        self.assertEqual(seen['followup'], 'http.disconnect')
        self.assertEqual(sent[0]['status'], 200)
        self.assertEqual(sent[1]['body'], b'ok')


class PreviewFallbackTests(TestCase):
    def test_failed_preview_does_not_serve_the_original(self):
        from chat.tests.factories import image_upload

        user = User.objects.create_user(username='prev_owner', password='123')
        peer = User.objects.create_user(username='prev_peer', password='456')
        self.client.login(username='prev_owner', password='123')
        message = Message.objects.create(
            sender=user, receiver=peer, content='',
            attachment=image_upload('photo.png'), attachment_type='image')
        with mock.patch(
            'chat.views.api.image_preview_path', side_effect=OSError('no preview'),
        ):
            response = self.client.get(
                reverse('download_attachment', args=[message.id]),
                {'inline': '1', 'thumb': '1'},
            )
        self.assertEqual(response.status_code, 404)
        self.assertNotEqual(response.get('Content-Type'), 'image/png')
