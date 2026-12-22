"""Узкие проверки гарантий, которые раньше ломались на гонках и курсорах."""

import os
import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from chat.models import Channel, ChannelMember, Group, GroupMember, Message
from chat.utils.cursors import format_poll_cursor
from chat.utils.history import load_direct_page, parse_before
from chat.utils.storage import attachment_storage
from chat.utils.uploads import image_preview_path

User = get_user_model()


class SameTimestampHistoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='rel_user', password='123')
        self.peer = User.objects.create_user(username='rel_peer', password='456')
        self.client.login(username='rel_user', password='123')

    def _pair(self, **extra):
        stamp = timezone.now()
        older = Message.objects.create(
            sender=self.peer, receiver=self.user, content='strictly-older', **extra)
        Message.objects.filter(pk=older.pk).update(
            created_at=stamp - timedelta(minutes=5))
        left = Message.objects.create(
            sender=self.peer, receiver=self.user, content='same-left', **extra)
        right = Message.objects.create(
            sender=self.peer, receiver=self.user, content='same-right', **extra)
        Message.objects.filter(pk__in=[left.pk, right.pk]).update(created_at=stamp)
        left.refresh_from_db()
        right.refresh_from_db()
        newer = max((left, right), key=lambda item: str(item.id))
        earlier = left if newer.pk != left.pk else right
        return earlier, newer

    def test_direct_history_keeps_message_with_same_created_at(self):
        earlier, newer = self._pair()
        response = self.client.get(
            reverse('main'),
            {'user_id': self.peer.id, 'before': format_poll_cursor(newer)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        data = response.json()
        self.assertNotIn('html', data)
        ids = [message['id'] for message in data['messages']]
        contents = [message['content'] for message in data['messages']]
        self.assertIn(str(earlier.id), ids)
        self.assertNotIn(str(newer.id), ids)
        self.assertIn('strictly-older', contents)

    def test_time_only_before_still_returns_older_messages(self):
        earlier, newer = self._pair()
        page, _has_earlier = load_direct_page(
            self.user, self.peer, parse_before(newer.created_at.isoformat()))
        contents = [item.content for item in page]
        self.assertIn('strictly-older', contents)
        self.assertNotIn(newer.content, contents)

    def test_group_history_keeps_message_with_same_created_at(self):
        group = Group.objects.create(name='RelGroup', owner=self.user)
        GroupMember.objects.create(group=group, user=self.user, role='owner')
        stamp = timezone.now()
        left = Message.objects.create(sender=self.user, group=group, content='g-left')
        right = Message.objects.create(sender=self.user, group=group, content='g-right')
        Message.objects.filter(pk__in=[left.pk, right.pk]).update(created_at=stamp)
        left.refresh_from_db()
        right.refresh_from_db()
        newer = max((left, right), key=lambda item: str(item.id))
        earlier = left if newer.pk != left.pk else right
        response = self.client.get(
            reverse('group_chat', args=[group.id]),
            {'before': format_poll_cursor(newer)},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        data = response.json()
        self.assertNotIn('html', data)
        ids = [message['id'] for message in data['messages']]
        self.assertIn(str(earlier.id), ids)
        self.assertNotIn(str(newer.id), ids)


class ChannelCursorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='chan_rel', password='123')
        self.client.login(username='chan_rel', password='123')
        self.channel = Channel.objects.create(name='RelChannel', owner=self.user)
        ChannelMember.objects.create(
            channel=self.channel, user=self.user, role='owner')

    def test_load_more_does_not_repeat_ids(self):
        from chat.views.channel import POSTS_PER_PAGE
        base = timezone.now()
        for index in range(POSTS_PER_PAGE + 3):
            post = Message.objects.create(
                sender=self.user, channel=self.channel, content=f'post-{index}')
            Message.objects.filter(pk=post.pk).update(
                created_at=base + timedelta(seconds=index))

        first = self.client.get(reverse('channel_view', args=[self.channel.id]))
        first_ids = {str(post.id) for post in first.context['posts']}
        self.assertEqual(len(first_ids), POSTS_PER_PAGE)
        second = self.client.get(
            reverse('channel_view', args=[self.channel.id]),
            {'before': first.context['earlier_before']},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        second_data = second.json()
        self.assertNotIn('html', second_data)
        second_ids = {post['id'] for post in second_data['posts']}
        self.assertTrue(second_ids)
        self.assertFalse(first_ids & second_ids)


class UploadReliabilityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='up_rel', password='123')
        self.peer = User.objects.create_user(username='up_peer', password='456')
        self.client.login(username='up_rel', password='123')

    def test_empty_file_is_rejected(self):
        response = self.client.post('/api/send/', {
            'user_id': self.peer.id,
            'content': '',
            'attachment': SimpleUploadedFile('empty.txt', b'', content_type='text/plain'),
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.filter(sender=self.user).exists())

    def test_attachment_is_published_only_after_full_write(self):
        name = attachment_storage.save(
            'attachments/reliability-ok.txt', ContentFile(b'full-bytes'))
        self.assertTrue(attachment_storage.exists(name))
        self.assertGreater(attachment_storage.size(name), 0)
        directory = os.path.dirname(attachment_storage.path(name))
        self.assertFalse(any(
            entry.endswith('.part') for entry in os.listdir(directory)))

        with mock.patch('chat.utils.storage.os.replace', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                attachment_storage.save(
                    'attachments/reliability-broken.txt', ContentFile(b'partial'))
        self.assertFalse(attachment_storage.exists('attachments/reliability-broken.txt'))
        self.assertFalse(any(
            entry.endswith('.part') for entry in os.listdir(directory)))

    def test_shared_attachment_survives_while_another_row_points_at_it(self):
        payload = SimpleUploadedFile('shared.txt', b'same-bytes', content_type='text/plain')
        first = Message.objects.create(
            sender=self.user, receiver=self.peer, content='one', attachment=payload)
        second = Message.objects.create(
            sender=self.user, receiver=self.peer, content='two',
            attachment=SimpleUploadedFile('shared.txt', b'same-bytes', content_type='text/plain'),
        )
        if second.attachment.name != first.attachment.name:
            second.attachment.name = first.attachment.name
            second.save(update_fields=['attachment'])
        path = first.attachment.path
        with self.captureOnCommitCallbacks(execute=True):
            second.delete()
        self.assertTrue(os.path.exists(path))
        with self.captureOnCommitCallbacks(execute=True):
            first.delete()
        self.assertFalse(os.path.exists(path))

    def test_broken_preview_is_not_kept(self):
        from django.conf import settings
        from pathlib import Path

        source = Path(settings.MEDIA_ROOT) / 'preview-source.png'
        source.parent.mkdir(parents=True, exist_ok=True)
        Image.new('RGB', (12, 12), 'blue').save(source, 'PNG')
        cache_file = Path(settings.MEDIA_ROOT) / 'previews' / 'relkey.jpg'
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(b'not-a-jpeg')

        with mock.patch('chat.utils.uploads.Image.open', side_effect=OSError('broken')):
            with self.assertRaises(OSError):
                image_preview_path(source, 'relkey')
        self.assertFalse(cache_file.exists())
        self.assertFalse(any(
            '.part' in entry.name for entry in cache_file.parent.iterdir()))

        rebuilt = image_preview_path(source, 'relkey')
        self.assertTrue(rebuilt.is_file())
        with Image.open(rebuilt) as image:
            image.verify()


class SendFailureTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='send_rel', password='123')
        self.peer = User.objects.create_user(username='send_peer', password='456')
        self.client.login(username='send_rel', password='123')

    def test_serialization_failure_still_returns_saved_message_id(self):
        with mock.patch(
            'chat.views.api.serialize_message',
            side_effect=RuntimeError('serialize'),
        ):
            response = self.client.post('/api/send/', {
                'user_id': self.peer.id, 'content': 'сохранено',
            })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertNotIn('html', data)
        self.assertIsNone(data['message'])
        self.assertTrue(Message.objects.filter(id=data['message_id'], content='сохранено').exists())

    def test_delete_rolls_back_when_counter_update_fails(self):
        message = Message.objects.create(
            sender=self.user, receiver=self.peer, content='удалить')
        self.client.raise_request_exception = False
        with mock.patch(
            'chat.views.api.adjust_notifications_after_message_delete',
            side_effect=RuntimeError('counter'),
        ):
            response = self.client.post(
                reverse('api_delete_message', args=[message.id]))
        self.assertEqual(response.status_code, 500)
        message.refresh_from_db()
        self.assertFalse(message.is_deleted)


class UnreadClaimTests(TestCase):
    def test_insert_conflict_retries_the_increment(self):
        from chat.utils import notifications as notes

        updates = []

        class Query:
            def update(self, **kwargs):
                updates.append(kwargs)
                return 0 if len(updates) == 1 else 1

        with mock.patch(
            'users.models.Notification.objects.filter', return_value=Query(),
        ), mock.patch(
            'users.models.Notification.objects.create',
            side_effect=IntegrityError('duplicate'),
        ):
            notes._claim_message_notification(
                1, 'direct:2', 'title', '/', 'text', mock.Mock(), timezone.now(),
            )
        self.assertEqual(len(updates), 2)
        self.assertIn('unread_count', updates[1])


class GroupMemberCapTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user(username='cap_owner', password='123')
        self.other = User.objects.create_user(username='cap_other', password='456')
        self.client.login(username='cap_owner', password='123')

    @override_settings(MAX_GROUP_MEMBERS=1)
    def test_member_cap_returns_400_inside_the_lock(self):
        group = Group.objects.create(name='Cap', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        response = self.client.post(
            '/api/add-member/',
            '{"group_id": "%s", "username": "cap_other"}' % group.id,
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(GroupMember.objects.filter(group=group).count(), 1)
        self.assertFalse(GroupMember.objects.filter(user=self.other).exists())
