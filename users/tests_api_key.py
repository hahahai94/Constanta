"""Ключ входит как обычный пользователь и пишет только в его чаты."""

import json

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from chat.models import Group, GroupMember, Message

User = get_user_model()


class ApiKeyTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='key_owner', password='123')
        self.peer = User.objects.create_user(username='key_peer', password='456')
        self.stranger = User.objects.create_user(username='key_stranger', password='789')
        self.client.login(username='key_owner', password='123')

    def _issue(self):
        response = self.client.post(
            reverse('api_key'), {'action': 'create'}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        token = response.context['fresh_api_key']
        self.assertTrue(token)
        self.assertNotEqual(self.owner.api_key_hash, token)
        self.assertNotIn(token, self.owner.api_key_hash)
        return token

    def test_secret_is_shown_once(self):
        token = self._issue()
        self.assertContains(self.client.get(reverse('profile')), self.owner.api_key_prefix)
        again = self.client.get(reverse('profile'))
        self.assertNotContains(again, token)
        self.assertContains(again, self.owner.api_key_prefix)

    def test_revoke_stops_the_key(self):
        token = self._issue()
        self.client.post(reverse('api_key'), {'action': 'revoke'})
        self.owner.refresh_from_db()
        self.assertIsNone(self.owner.api_key_hash)
        self.client.logout()
        response = self.client.get(
            reverse('api_me'), HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 401)

    def test_key_sends_and_reads_only_its_own_chats(self):
        token = self._issue()
        peer_token = self._issue_for(self.peer)
        stranger_token = self._issue_for(self.stranger)
        group = Group.objects.create(name='Агенты', owner=self.owner)
        GroupMember.objects.create(group=group, user=self.owner, role='owner')
        GroupMember.objects.create(group=group, user=self.peer, role='member')
        Message.objects.create(
            sender=self.peer, receiver=self.stranger, content='чужой секрет')

        self.client.logout()
        sent = self.client.post(
            reverse('api_send'),
            {'group_id': str(group.id), 'content': 'привет от программы'},
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(json.loads(sent.content)['status'], 'ok')
        message = Message.objects.get(group=group, content='привет от программы')
        self.assertEqual(message.sender, self.owner)

        heard = self.client.get(
            reverse('api_poll'),
            {'group_id': str(group.id)},
            HTTP_AUTHORIZATION=f'Bearer {peer_token}',
        )
        self.assertEqual(heard.status_code, 200)
        heard_data = json.loads(heard.content)
        self.assertNotIn('html', heard_data)
        self.assertIn(
            'привет от программы',
            [message['content'] for message in heard_data['messages']],
        )

        denied = self.client.get(
            reverse('api_poll'),
            {'group_id': str(group.id)},
            HTTP_AUTHORIZATION=f'Bearer {stranger_token}',
        )
        self.assertEqual(denied.status_code, 403)

        private = self.client.get(
            reverse('api_poll'),
            {'user_id': self.stranger.id},
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertNotIn('чужой секрет', private.content.decode())

    def test_key_does_not_need_csrf_and_session_still_does(self):
        token = self._issue()
        strict = Client(enforce_csrf_checks=True)
        without_key = strict.post(reverse('api_send'), {
            'user_id': self.peer.id, 'content': 'без куки',
        })
        self.assertEqual(without_key.status_code, 403)

        with_key = strict.post(
            reverse('api_send'),
            {'user_id': self.peer.id, 'content': 'по ключу'},
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(with_key.status_code, 200)
        self.assertTrue(
            Message.objects.filter(sender=self.owner, content='по ключу').exists())

    def test_header_alias_and_bad_key(self):
        token = self._issue()
        self.client.logout()
        ok = self.client.get(reverse('api_me'), HTTP_X_API_KEY=token)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(json.loads(ok.content)['username'], 'key_owner')
        bad = self.client.get(reverse('api_me'), HTTP_AUTHORIZATION='Bearer ct_nope')
        self.assertEqual(bad.status_code, 401)

    def test_banned_account_cannot_use_the_key(self):
        token = self._issue()
        self.owner.banned_at = timezone.now()
        self.owner.save(update_fields=['banned_at'])
        self.client.logout()
        response = self.client.get(
            reverse('api_me'), HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 403)

    def _issue_for(self, user):
        self.client.logout()
        self.client.login(username=user.username, password={
            self.peer: '456', self.stranger: '789',
        }[user])
        response = self.client.post(
            reverse('api_key'), {'action': 'create'}, follow=True)
        return response.context['fresh_api_key']
