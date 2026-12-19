"""Узкие проверки дорогих путей: список чатов, опрос, упоминания, тело запроса."""

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from chat.models import DirectConversation, Group, GroupMember, Message
from chat.utils.uploads import normalize_upload
from chat.views.chat import build_chat_list
from Constanta.body_limit import LimitedBodyASGI
from users.models import Notification

User = get_user_model()


class CountingUpload:
    def __init__(self, data, name='note.txt', content_type='text/plain'):
        self._data = data
        self.pos = 0
        self.read_bytes = 0
        self.size = len(data)
        self.name = name
        self.content_type = content_type

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._data[self.pos:]
        else:
            chunk = self._data[self.pos:self.pos + size]
        self.pos += len(chunk)
        self.read_bytes += len(chunk)
        return chunk

    def seek(self, pos):
        self.pos = pos


class DirectListTests(TestCase):
    def setUp(self):
        self.viewer = User.objects.create_user(username='perf_viewer', password='123')
        self.peer = User.objects.create_user(username='perf_peer', password='123')

    def test_list_reads_pointer_not_every_message(self):
        for index in range(12):
            Message.objects.create(
                sender=self.peer, receiver=self.viewer, content=f'ряд {index}')

        with CaptureQueriesContext(connection) as captured:
            chats = build_chat_list(self.viewer)

        self.assertEqual(len(chats), 1)
        self.assertEqual(chats[0]['last_message'].content, 'ряд 11')
        self.assertLessEqual(len(captured), 3)
        joined = ' '.join(query['sql'] for query in captured.captured_queries)
        self.assertIn('direct_conversations', joined)
        self.assertIn('LIMIT 100', joined)
        self.assertNotIn('MAX(', joined.upper())

    def test_soft_delete_of_last_message_keeps_previous(self):
        first = Message.objects.create(
            sender=self.peer, receiver=self.viewer, content='первое')
        second = Message.objects.create(
            sender=self.viewer, receiver=self.peer, content='второе')
        second.is_deleted = True
        second.save(update_fields=['is_deleted', 'updated_at'])

        chats = build_chat_list(self.viewer)
        self.assertEqual(chats[0]['last_message'].id, first.id)
        self.assertEqual(DirectConversation.objects.count(), 1)

    def test_deleting_the_only_message_drops_the_chat(self):
        only = Message.objects.create(
            sender=self.peer, receiver=self.viewer, content='одно')
        only.is_deleted = True
        only.save(update_fields=['is_deleted', 'updated_at'])
        self.assertEqual(build_chat_list(self.viewer), [])
        self.assertFalse(DirectConversation.objects.exists())


class PollRelationTests(TestCase):
    def setUp(self):
        self.sender = User.objects.create_user(username='poll_sender', password='123')
        self.reader = User.objects.create_user(username='poll_reader', password='123')
        self.client.force_login(self.reader)

    def test_direct_poll_does_not_query_each_sender(self):
        original = Message.objects.create(
            sender=self.sender, receiver=self.reader, content='база')
        for index in range(4):
            Message.objects.create(
                sender=self.sender, receiver=self.reader, content=f'ещё {index}',
                reply_to=original,
            )

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse('api_poll'), {'user_id': self.sender.id})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 5)
        self.assertLess(len(captured), 12)


class MentionBatchTests(TestCase):
    def test_all_mentions_are_inserted_together(self):
        owner = User.objects.create_user(username='mention_owner', password='123')
        members = [
            User.objects.create_user(username=f'mention_{index}', password='123')
            for index in range(4)
        ]
        group = Group.objects.create(name='Упоминания', owner=owner)
        GroupMember.objects.create(group=group, user=owner, role='owner')
        for member in members:
            GroupMember.objects.create(group=group, user=member, role='member')
        self.client.force_login(owner)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(reverse('api_send'), {
                'group_id': str(group.id),
                'content': '@all всем',
            })

        self.assertEqual(response.status_code, 200)
        mentions = Notification.objects.filter(notification_type='mention')
        self.assertEqual(mentions.count(), 4)
        inserts = [
            query['sql'] for query in captured.captured_queries
            if 'INSERT' in query['sql'] and 'notifications' in query['sql'].lower()
        ]
        # Четыре упоминания — один INSERT. Отдельные вставки сообщений остаются.
        self.assertLessEqual(len(inserts), 5)


class HeaderReadTests(TestCase):
    def test_plain_file_is_not_loaded_into_one_buffer(self):
        upload = CountingUpload(b'hello ' + (b'x' * 8000), name='payload.bin')
        attachment_type, extension = normalize_upload(upload)
        self.assertEqual(attachment_type, 'file')
        self.assertEqual(extension, '.bin')
        self.assertLess(upload.read_bytes, 200)


class BodyLimitTests(TestCase):
    def test_oversized_asgi_body_is_rejected_before_the_app(self):
        called = {}

        async def inner(scope, receive, send):
            called['seen'] = True
            await receive()

        app = LimitedBodyASGI(inner)
        chunk = b'x' * (1024 * 1024)
        pieces = [chunk for _ in range(settings.FILE_UPLOAD_MAX_MEMORY_SIZE // len(chunk) + 2)]

        async def scenario():
            index = {'n': 0}

            async def receive():
                current = index['n']
                index['n'] += 1
                if current >= len(pieces):
                    return {'type': 'http.disconnect'}
                return {
                    'type': 'http.request',
                    'body': pieces[current],
                    'more_body': current + 1 < len(pieces),
                }

            sent = []

            async def send(message):
                sent.append(message)

            await app({'type': 'http', 'headers': []}, receive, send)
            return sent

        sent = async_to_sync(scenario)()
        self.assertNotIn('seen', called)
        self.assertEqual(sent[0]['status'], 400)
        self.assertIn('Файл слишком большой', sent[1]['body'].decode())

    def test_api_rejects_oversized_upload_with_a_message(self):
        user = User.objects.create_user(username='big_sender', password='123')
        peer = User.objects.create_user(username='big_peer', password='123')
        self.client.force_login(user)
        upload = SimpleUploadedFile(
            'big.bin',
            b'x' * (settings.FILE_UPLOAD_MAX_MEMORY_SIZE + 1),
            content_type='application/octet-stream',
        )
        response = self.client.post(reverse('api_send'), {
            'user_id': peer.id,
            'content': 'с файлом',
            'attachment': upload,
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['message'], 'Файл слишком большой')
        self.assertFalse(Message.objects.filter(content='с файлом').exists())


class UnreadListLimitTests(TestCase):
    def test_unread_page_does_not_load_every_row(self):
        user = User.objects.create_user(username='note_flood', password='123')
        Notification.objects.bulk_create([
            Notification(
                user=user,
                notification_type='mention',
                title='t',
                message='m',
                conversation_key=f'direct:{index}',
            )
            for index in range(520)
        ])
        self.client.force_login(user)
        response = self.client.get(reverse('notifications'))
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(response.context['page_obj'].paginator.count, 500)
