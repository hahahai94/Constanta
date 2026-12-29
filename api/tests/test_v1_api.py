"""Чёрно-белые тесты контракта версионированного API.

Тесты работают только через HTTP: так их можно позже прогнать и против
Go-реализации, не меняя проверок.
"""

import json
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from chat.models import (
    Channel,
    ChannelMember,
    Group,
    GroupMember,
    Message,
)
from chat.tests.factories import make_png
from users.models import DeviceToken, Notification
from users.tokens import hash_token

User = get_user_model()


class ApiTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = User.objects.create_user(
            username='alice', password='alice-pass-123')
        self.bob = User.objects.create_user(
            username='bob', password='bob-pass-123')
        self.stranger = User.objects.create_user(
            username='stranger', password='stranger-pass-123')

    # --- helpers ---------------------------------------------------------
    def api(self, method, path, data=None, token=None, **extra):
        kwargs = dict(extra)
        if token:
            kwargs['HTTP_AUTHORIZATION'] = f'Bearer {token}'
        if method == 'get':
            return self.client.get(path, data or {}, **kwargs)
        if data is not None and 'content_type' not in kwargs:
            kwargs['content_type'] = 'application/json'
            kwargs['data'] = json.dumps(data)
        else:
            kwargs['data'] = data or {}
        return getattr(self.client, method)(path, **kwargs)

    def login(self, user=None, password=None, **payload):
        user = user or self.alice
        password = password or 'alice-pass-123'
        body = {'username': user.username, 'password': password}
        body.update(payload)
        response = self.api('post', '/api/v1/auth/login/', body)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def token(self, user=None, scopes=None):
        if user is None:
            return self.login()['token']
        from api.account_services import issue_device_token
        _, secret = issue_device_token(
            user, name='test', platform='test', scopes=scopes,
        )
        return secret

    def assert_error(self, response, status, code=None):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(
            response['Content-Type'].split(';')[0], 'application/json')
        payload = response.json()
        self.assertIn('error', payload)
        self.assertIn('code', payload['error'])
        self.assertIn('message', payload['error'])
        self.assertIn('details', payload['error'])
        if code is not None:
            self.assertEqual(payload['error']['code'], code)
        return payload['error']

    def send_direct(self, token=None, content='hello', client_key=None):
        token = token or self.token()
        body = {
            'conversation_key': f'direct:{self.bob.id}',
            'content': content,
        }
        if client_key:
            body['client_key'] = client_key
        response = self.api(
            'post', '/api/v1/messages/', body, token=token)
        return response

    def make_group(self, owner=None):
        owner = owner or self.alice
        group = Group.objects.create(name='Test group', owner=owner)
        GroupMember.objects.create(group=group, user=owner, role='owner')
        return group

    def make_channel(self, owner=None, private=False):
        owner = owner or self.alice
        channel = Channel.objects.create(
            name='Test channel', owner=owner, is_private=private)
        ChannelMember.objects.create(
            channel=channel, user=owner, role='owner')
        return channel


class AuthTests(ApiTestCase):
    def test_login_returns_token_and_profile(self):
        data = self.login()
        self.assertTrue(data['token'].startswith('ctd_'))
        self.assertEqual(data['token_type'], 'Bearer')
        self.assertEqual(data['user']['username'], 'alice')
        self.assertNotIn('email', data['user'])
        self.assertEqual(data['device']['platform'], '')
        self.assertTrue(DeviceToken.objects.filter(user=self.alice).exists())

    def test_login_wrong_password_is_json_401(self):
        response = self.api('post', '/api/v1/auth/login/', {
            'username': 'alice', 'password': 'wrong',
        })
        self.assert_error(response, 401, 'invalid_credentials')

    def test_login_requires_json(self):
        response = self.client.post(
            '/api/v1/auth/login/', data='username=alice',
            content_type='application/x-www-form-urlencoded')
        self.assert_error(response, 415, 'unsupported_media_type')

    def test_login_rejects_broken_json(self):
        response = self.client.post(
            '/api/v1/auth/login/', data='{bad', content_type='application/json')
        self.assert_error(response, 400, 'invalid_json')

    def test_login_rejects_non_object_json(self):
        response = self.client.post(
            '/api/v1/auth/login/', data='[]', content_type='application/json')
        self.assert_error(response, 400, 'invalid_json')

    def test_bot_cannot_login_with_password(self):
        bot = User.objects.create_user(
            username='helperbot', password='bot-pass-123',
            is_bot=True, bot_owner=self.alice)
        response = self.api('post', '/api/v1/auth/login/', {
            'username': bot.username, 'password': 'bot-pass-123',
        })
        self.assert_error(response, 401, 'invalid_credentials')

    def test_missing_token_is_json_401(self):
        response = self.api('get', '/api/v1/me/')
        self.assert_error(response, 401, 'unauthorized')
        self.assertIn('WWW-Authenticate', response)

    def test_bearer_garbage_is_401(self):
        response = self.api('get', '/api/v1/me/', token='not-a-token')
        self.assert_error(response, 401, 'invalid_token')

    def test_me_and_logout(self):
        token = self.token()
        response = self.api('get', '/api/v1/me/', token=token)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['user']['username'], 'alice')
        self.assertEqual(payload['auth']['kind'], 'device')
        self.assertIn('profile:read', payload['auth']['scopes'])

        response = self.api('post', '/api/v1/auth/logout/', {}, token=token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['revoked'])
        self.assert_error(
            self.api('get', '/api/v1/me/', token=token),
            401, 'token_revoked')

    def test_expired_token(self):
        token = self.token()
        DeviceToken.objects.filter(user=self.alice).update(
            expires_at=timezone.now() - timezone.timedelta(seconds=1))
        self.assert_error(
            self.api('get', '/api/v1/me/', token=token),
            401, 'token_expired')

    def test_disabled_account_token(self):
        token = self.token()
        self.alice.is_active = False
        self.alice.save(update_fields=['is_active'])
        self.assert_error(
            self.api('get', '/api/v1/me/', token=token),
            403, 'account_disabled')

    def test_scopes_are_enforced(self):
        token = self.token(self.alice, scopes=['profile:read'])
        self.assertEqual(
            self.api('get', '/api/v1/me/', token=token).status_code, 200)
        response = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'direct:{self.bob.id}',
            'content': 'no scope',
        }, token=token)
        self.assert_error(response, 403, 'insufficient_scope')

    def test_bot_token_is_not_valid_for_system_api(self):
        bot = User.objects.create_user(
            username='sysbot', is_bot=True, bot_owner=self.alice)
        from users.api_keys import generate_api_key
        raw, digest, prefix = generate_api_key()
        bot.api_key_hash = digest
        bot.api_key_prefix = prefix
        bot.save(update_fields=['api_key_hash', 'api_key_prefix'])
        response = self.api('get', '/api/v1/me/', token=raw)
        self.assert_error(response, 401, 'invalid_token')


class DeviceAndBotTests(ApiTestCase):
    def test_devices_create_list_and_revoke(self):
        token = self.token()
        response = self.api('post', '/api/v1/me/devices/', {
            'name': 'Laptop', 'platform': 'desktop',
            'scopes': ['profile:read', 'messages:read'],
        }, token=token)
        self.assertEqual(response.status_code, 201, response.content)
        created = response.json()
        self.assertIn('token', created)
        self.assertEqual(created['device']['name'], 'Laptop')

        listing = self.api('get', '/api/v1/me/devices/', token=token)
        self.assertEqual(listing.status_code, 200)
        devices = listing.json()['devices']
        self.assertTrue(any(item['is_current'] for item in devices))

        new_token = created['token']
        self.assertEqual(
            self.api('get', '/api/v1/me/', token=new_token).status_code, 200)

        revoke = self.api(
            'delete', f"/api/v1/me/devices/{created['device']['id']}/",
            token=token)
        self.assertEqual(revoke.status_code, 200)
        self.assertTrue(revoke.json()['device']['revoked_at'])
        self.assert_error(
            self.api('get', '/api/v1/me/', token=new_token),
            401, 'token_revoked')

    def test_cannot_revoke_foreign_device(self):
        token = self.token()
        foreign = DeviceToken.objects.create(
            user=self.bob, token_hash=hash_token('ctd_foreign'),
            token_prefix='ctd_foreign', scopes=['profile:read'])
        response = self.api(
            'delete', f'/api/v1/me/devices/{foreign.id}/', token=token)
        self.assert_error(response, 404, 'not_found')

    def test_devices_require_manage_scope(self):
        token = self.token(self.alice, scopes=['profile:read'])
        response = self.api('get', '/api/v1/me/devices/', token=token)
        self.assert_error(response, 403, 'insufficient_scope')

    def test_bot_lifecycle(self):
        token = self.token()
        response = self.api('post', '/api/v1/me/bots/', {
            'username': 'assistant', 'display_name': 'Assistant',
            'bio': 'helps',
        }, token=token)
        self.assertEqual(response.status_code, 201, response.content)
        created = response.json()
        bot_id = created['bot']['id']
        bot_key = created['api_key']
        self.assertTrue(bot_key.startswith('ct_'))
        self.assertTrue(created['bot']['is_bot'])

        listing = self.api('get', '/api/v1/me/bots/', token=token)
        self.assertEqual(len(listing.json()['bots']), 1)

        me = self.api('get', '/openapi/v1/me/', token=bot_key)
        self.assertEqual(me.status_code, 200, me.content)
        self.assertEqual(me.json()['bot']['id'], bot_id)
        self.assertEqual(me.json()['owner']['id'], self.alice.id)

        # Ключ бота не подходит для системного API.
        self.assert_error(
            self.api('get', '/api/v1/me/', token=bot_key),
            401, 'invalid_token')

        # Владелец может обновить карточку бота.
        patch = self.api('patch', f'/api/v1/me/bots/{bot_id}/', {
            'display_name': 'Assistant_2',
        }, token=token)
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(
            patch.json()['bot']['display_name'], 'Assistant_2')

        rotated = self.api(
            'post', f'/api/v1/me/bots/{bot_id}/rotate-key/', {}, token=token)
        self.assertEqual(rotated.status_code, 200)
        new_key = rotated.json()['api_key']
        self.assertNotEqual(new_key, bot_key)
        self.assert_error(
            self.api('get', '/openapi/v1/me/', token=bot_key),
            401, 'invalid_token')
        self.assertEqual(
            self.api('get', '/openapi/v1/me/', token=new_key).status_code,
            200)

        deleted = self.api(
            'delete', f'/api/v1/me/bots/{bot_id}/', token=token)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(User.objects.filter(pk=bot_id).exists())

    def test_bot_username_validation(self):
        token = self.token()
        self.assert_error(
            self.api('post', '/api/v1/me/bots/', {'username': 'ab'},
                     token=token),
            400, 'validation_error')
        self.assert_error(
            self.api('post', '/api/v1/me/bots/', {'username': 'alice'},
                     token=token),
            409, 'username_taken')

    def test_bot_can_send_message(self):
        token = self.token()
        created = self.api('post', '/api/v1/me/bots/', {
            'username': 'senderbot',
        }, token=token).json()
        bot_key = created['api_key']
        response = self.api('post', '/openapi/v1/messages/', {
            'conversation_key': f'direct:{self.alice.id}',
            'content': 'from bot',
        }, token=bot_key)
        self.assertEqual(response.status_code, 201, response.content)
        message = Message.objects.get(content='from bot')
        self.assertEqual(message.sender.username, 'senderbot')


class MessageTests(ApiTestCase):
    def test_send_direct_and_list_conversations(self):
        token = self.token()
        response = self.send_direct(token=token, content='Hello Bob')
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        self.assertEqual(payload['message']['content'], 'Hello Bob')
        self.assertEqual(payload['conversation_key'], f'direct:{self.bob.id}')
        self.assertEqual(payload['message']['sender']['id'], self.alice.id)
        self.assertTrue(payload['message']['is_own'])
        self.assertTrue(payload['cursor'])
        self.assertTrue(payload['event_id'])

        chats = self.api('get', '/api/v1/conversations/', token=token)
        self.assertEqual(chats.status_code, 200)
        items = chats.json()['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['conversation_key'], f'direct:{self.bob.id}')
        self.assertEqual(items[0]['last_message_preview'], 'Hello Bob')

    def test_send_requires_conversation_key(self):
        token = self.token()
        response = self.api(
            'post', '/api/v1/messages/', {'content': 'x'}, token=token)
        self.assert_error(response, 400, 'validation_error')

    def test_send_unknown_peer(self):
        token = self.token()
        response = self.api('post', '/api/v1/messages/', {
            'conversation_key': 'direct:999999', 'content': 'x',
        }, token=token)
        self.assert_error(response, 404, 'not_found')

    def test_send_empty_and_too_long(self):
        token = self.token()
        empty = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'direct:{self.bob.id}', 'content': '',
        }, token=token)
        self.assert_error(empty, 400, 'empty_message')
        too_long = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'direct:{self.bob.id}',
            'content': 'x' * (settings.MAX_MESSAGE_LENGTH + 1),
        }, token=token)
        self.assert_error(too_long, 400, 'message_too_long')

    def test_client_key_is_idempotent(self):
        token = self.token()
        first = self.send_direct(
            token=token, content='once', client_key='client-key-0001')
        second = self.send_direct(
            token=token, content='once', client_key='client-key-0001')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            first.json()['message']['id'], second.json()['message']['id'])
        self.assertTrue(second.json()['replayed'])
        self.assertEqual(Message.objects.filter(content='once').count(), 1)

    def test_client_key_conflict_in_other_chat(self):
        token = self.token()
        self.send_direct(
            token=token, content='first', client_key='client-key-0002')
        response = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'direct:{self.stranger.id}',
            'content': 'second',
            'client_key': 'client-key-0002',
        }, token=token)
        self.assert_error(response, 409, 'client_key_conflict')

    def test_invalid_client_key(self):
        token = self.token()
        response = self.send_direct(
            token=token, content='x', client_key='short')
        self.assert_error(response, 400, 'invalid_client_key')

    def test_sync_and_history(self):
        token = self.token()
        first = self.send_direct(token=token, content='one').json()
        second = self.send_direct(token=token, content='two').json()

        sync = self.api('get', '/api/v1/messages/sync/', {
            'conversation_key': f'direct:{self.bob.id}',
            'after': first['cursor'],
        }, token=token)
        self.assertEqual(sync.status_code, 200)
        self.assertEqual(
            [m['id'] for m in sync.json()['messages']],
            [second['message']['id']])
        self.assertFalse(sync.json()['has_more'])

        history = self.api('get', '/api/v1/messages/history/', {
            'conversation_key': f'direct:{self.bob.id}',
            'before': second['cursor'],
        }, token=token)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(
            [m['id'] for m in history.json()['messages']],
            [first['message']['id']])
        self.assertTrue(history.json()['latest_cursor'])

    def test_bad_cursor_and_limit(self):
        token = self.token()
        self.assert_error(self.api('get', '/api/v1/messages/sync/', {
            'conversation_key': f'direct:{self.bob.id}',
            'after': 'not-a-cursor',
        }, token=token), 400, 'invalid_cursor')
        self.assert_error(self.api('get', '/api/v1/messages/sync/', {
            'conversation_key': f'direct:{self.bob.id}', 'limit': '0',
        }, token=token), 400, 'validation_error')

    def test_group_message_permissions(self):
        group = self.make_group()
        GroupMember.objects.create(
            group=group, user=self.bob, role='member')
        token = self.token()
        response = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'group:{group.id}', 'content': 'hi group',
        }, token=token)
        self.assertEqual(response.status_code, 201, response.content)

        outsider_token = self.token(self.stranger)
        self.assert_error(self.api('post', '/api/v1/messages/', {
            'conversation_key': f'group:{group.id}', 'content': 'nope',
        }, token=outsider_token), 403, 'forbidden')

    def test_muted_member_cannot_send(self):
        group = self.make_group()
        GroupMember.objects.create(
            group=group, user=self.bob, role='muted')
        token = self.token(self.bob)
        self.assert_error(self.api('post', '/api/v1/messages/', {
            'conversation_key': f'group:{group.id}', 'content': 'nope',
        }, token=token), 403, 'forbidden')

    def test_reply_from_other_chat(self):
        token = self.token()
        other = Message.objects.create(
            sender=self.stranger, receiver=self.alice, content='other')
        response = self.api('post', '/api/v1/messages/', {
            'conversation_key': f'direct:{self.bob.id}',
            'content': 'reply',
            'reply_to_id': str(other.id),
        }, token=token)
        self.assert_error(response, 400, 'invalid_reply_to')

    def test_delete_own_message_and_forbidden_foreign(self):
        token = self.token()
        created = self.send_direct(token=token).json()
        message_id = created['message']['id']

        bob_token = self.token(self.bob)
        self.assert_error(self.api(
            'delete', f'/api/v1/messages/{message_id}/', token=bob_token),
            403, 'forbidden')

        deleted = self.api(
            'delete', f'/api/v1/messages/{message_id}/', token=token)
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json()['deleted'])
        self.assertTrue(Message.objects.get(pk=message_id).is_deleted)

    def test_attachment_download(self):
        token = self.token()
        upload = SimpleUploadedFile(
            'photo.png', make_png(), content_type='image/png')
        response = self.client.post(
            '/api/v1/messages/',
            {
                'conversation_key': f'direct:{self.bob.id}',
                'content': 'photo',
                'attachment': upload,
            },
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        attachment = payload['message']['attachment']
        self.assertEqual(attachment['type'], 'image')
        self.assertEqual(
            attachment['url'],
            f"/api/v1/attachments/{payload['message']['id']}/")

        download = self.api('get', attachment['url'], token=token)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['X-Content-Type-Options'], 'nosniff')

        stranger_token = self.token(self.stranger)
        self.assert_error(
            self.api('get', attachment['url'], token=stranger_token),
            403, 'forbidden')

    def test_attachment_missing(self):
        token = self.token()
        created = self.send_direct(token=token).json()
        self.assert_error(self.api(
            'get', f"/api/v1/attachments/{created['message']['id']}/",
            token=token), 404, 'attachment_not_found')

    def test_wrong_method_is_json_405(self):
        token = self.token()
        response = self.api('get', '/api/v1/messages/', token=token)
        self.assert_error(response, 405, 'method_not_allowed')
        self.assertIn('Allow', response)

    def test_unknown_endpoint_is_json_404(self):
        token = self.token()
        self.assert_error(
            self.api('get', '/api/v1/nope/', token=token),
            404, 'not_found')

    def test_notifications_poll_and_read_all(self):
        token = self.token()
        self.send_direct(token=token, content='ping')
        Notification.objects.create(
            user=self.bob, notification_type='mention',
            title='Mention', message='you were mentioned',
            conversation_key='', url='/')
        bob_token = self.token(self.bob)
        poll = self.api('get', '/api/v1/notifications/poll/', {
            'since': '1970-01-01T00:00:00Z',
        }, token=bob_token)
        self.assertEqual(poll.status_code, 200)
        body = poll.json()
        self.assertTrue(body['cursor'])
        self.assertIn('unread_notifications_count', body)
        self.assertTrue(body['events'])
        self.assertTrue(body['events'][0]['event_id'])

        read = self.api(
            'post', '/api/v1/notifications/read-all/', {}, token=bob_token)
        self.assertEqual(read.status_code, 200)
        self.assertGreaterEqual(read.json()['notifications_updated'], 1)
        self.assertFalse(
            Notification.objects.filter(user=self.bob, is_read=False).exists())


class GroupTests(ApiTestCase):
    def test_group_crud_and_members(self):
        token = self.token()
        created = self.api('post', '/api/v1/groups/', {
            'name': 'Friends', 'description': 'close ones',
        }, token=token)
        self.assertEqual(created.status_code, 201, created.content)
        group = created.json()['group']
        group_id = group['id']
        self.assertEqual(group['role'], 'owner')
        self.assertIn('add_members', group['permissions'])

        listing = self.api('get', '/api/v1/groups/', token=token)
        self.assertEqual(len(listing.json()['groups']), 1)

        detail = self.api('get', f'/api/v1/groups/{group_id}/', token=token)
        self.assertEqual(detail.json()['group']['name'], 'Friends')

        updated = self.api('patch', f'/api/v1/groups/{group_id}/', {
            'name': 'Best friends',
        }, token=token)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['group']['name'], 'Best friends')

        added = self.api('post', f'/api/v1/groups/{group_id}/members/add/', {
            'user_id': self.bob.id,
        }, token=token)
        self.assertEqual(added.status_code, 201, added.content)
        self.assertEqual(added.json()['member']['user']['id'], self.bob.id)

        members = self.api(
            'get', f'/api/v1/groups/{group_id}/members/', token=token)
        self.assertEqual(len(members.json()['members']), 2)

        promoted = self.api(
            'patch', f'/api/v1/groups/{group_id}/members/{self.bob.id}/',
            {'role': 'admin', 'permissions': ['delete_messages']},
            token=token)
        self.assertEqual(promoted.status_code, 200, promoted.content)
        self.assertEqual(promoted.json()['member']['role'], 'admin')
        self.assertEqual(
            promoted.json()['member']['permissions'], ['delete_messages'])

        muted = self.api(
            'patch', f'/api/v1/groups/{group_id}/members/{self.bob.id}/',
            {'role': 'muted'}, token=token)
        self.assertEqual(muted.json()['member']['role'], 'muted')

        removed = self.api(
            'delete', f'/api/v1/groups/{group_id}/members/{self.bob.id}/',
            token=token)
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(removed.json()['removed'])

        deleted = self.api(
            'delete', f'/api/v1/groups/{group_id}/', token=token)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(Group.objects.filter(pk=group_id).exists())

    def test_group_update_bumps_updated_at(self):
        group = self.make_group()
        old = timezone.now() - timedelta(days=1)
        Group.objects.filter(pk=group.pk).update(updated_at=old)
        token = self.token()
        updated = self.api('patch', f'/api/v1/groups/{group.id}/', {
            'description': 'new description',
        }, token=token)
        self.assertEqual(updated.status_code, 200, updated.content)
        group.refresh_from_db()
        self.assertGreater(group.updated_at, old)
        self.assertEqual(
            updated.json()['group']['updated_at'],
            group.updated_at.isoformat().replace('+00:00', 'Z'),
        )

    def test_group_member_cannot_manage(self):
        group = self.make_group()
        GroupMember.objects.create(
            group=group, user=self.bob, role='member')
        token = self.token(self.bob)
        self.assert_error(self.api(
            'patch', f'/api/v1/groups/{group.id}/', {'name': 'hack'},
            token=token), 403, 'forbidden')
        self.assert_error(self.api(
            'post', f'/api/v1/groups/{group.id}/members/add/',
            {'user_id': self.stranger.id}, token=token), 403, 'forbidden')

    def test_group_create_requires_manage_scope(self):
        token = self.token(self.alice, scopes=['groups:read'])
        self.assert_error(self.api('post', '/api/v1/groups/', {
            'name': 'No scope',
        }, token=token), 403, 'insufficient_scope')
        self.assertEqual(
            self.api('get', '/api/v1/groups/', token=token).status_code, 200)

    def test_foreign_group_is_hidden(self):
        group = self.make_group(self.bob)
        token = self.token()
        self.assert_error(self.api(
            'get', f'/api/v1/groups/{group.id}/', token=token),
            403, 'forbidden')


class ChannelTests(ApiTestCase):
    def test_channel_crud_join_leave_and_posts(self):
        token = self.token()
        created = self.api('post', '/api/v1/channels/', {
            'name': 'News', 'description': 'updates',
        }, token=token)
        self.assertEqual(created.status_code, 201, created.content)
        channel = created.json()['channel']
        channel_id = channel['id']
        self.assertEqual(channel['role'], 'owner')
        self.assertTrue(channel['invite_url'])

        listing = self.api('get', '/api/v1/channels/', token=token)
        self.assertEqual(len(listing.json()['subscribed']), 1)

        post = self.api(
            'post', f'/api/v1/channels/{channel_id}/posts/',
            {'content': 'first post'}, token=token)
        self.assertEqual(post.status_code, 201, post.content)
        self.assertEqual(post.json()['message']['kind'], 'channel')

        bob_token = self.token(self.bob)
        discover = self.api('get', '/api/v1/channels/', token=bob_token)
        self.assertEqual(
            [item['id'] for item in discover.json()['discover']],
            [channel_id])

        joined = self.api(
            'post', f'/api/v1/channels/{channel_id}/join/', {}, token=bob_token)
        self.assertEqual(joined.status_code, 200, joined.content)
        self.assertTrue(joined.json()['joined'])

        # Подписчик не может публиковать.
        self.assert_error(self.api(
            'post', f'/api/v1/channels/{channel_id}/posts/',
            {'content': 'nope'}, token=bob_token), 403, 'forbidden')

        members = self.api(
            'get', f'/api/v1/channels/{channel_id}/members/', token=token)
        self.assertEqual(len(members.json()['members']), 2)

        left = self.api(
            'post', f'/api/v1/channels/{channel_id}/leave/', {}, token=bob_token)
        self.assertEqual(left.status_code, 200)
        self.assertTrue(left.json()['left'])

        updated = self.api('patch', f'/api/v1/channels/{channel_id}/', {
            'name': 'Daily news',
        }, token=token)
        self.assertEqual(updated.json()['channel']['name'], 'Daily news')

        regenerated = self.api(
            'post', f'/api/v1/channels/{channel_id}/invite/regenerate/',
            {}, token=token)
        self.assertEqual(regenerated.status_code, 200)

        deleted = self.api(
            'delete', f'/api/v1/channels/{channel_id}/', token=token)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(Channel.objects.filter(pk=channel_id).exists())

    def test_channel_update_and_invite_bump_updated_at(self):
        channel = self.make_channel()
        old = timezone.now() - timedelta(days=1)
        Channel.objects.filter(pk=channel.pk).update(updated_at=old)
        token = self.token()
        updated = self.api('patch', f'/api/v1/channels/{channel.id}/', {
            'description': 'new description',
        }, token=token)
        self.assertEqual(updated.status_code, 200, updated.content)
        channel.refresh_from_db()
        self.assertGreater(channel.updated_at, old)

        stale = timezone.now() - timedelta(days=1)
        Channel.objects.filter(pk=channel.pk).update(updated_at=stale)
        regenerated = self.api(
            'post', f'/api/v1/channels/{channel.id}/invite/regenerate/',
            {}, token=token)
        self.assertEqual(regenerated.status_code, 200)
        channel.refresh_from_db()
        self.assertGreater(channel.updated_at, stale)

    def test_private_channel_access(self):
        channel = self.make_channel(private=True)
        token = self.token(self.bob)
        self.assert_error(self.api(
            'get', f'/api/v1/channels/{channel.id}/', token=token),
            403, 'forbidden')
        self.assert_error(self.api(
            'post', f'/api/v1/channels/{channel.id}/join/', {}, token=token),
            403, 'invite_required')

    def test_join_by_invite(self):
        channel = self.make_channel(private=True)
        token = self.token(self.bob)
        response = self.api(
            'post',
            f'/api/v1/channels/invites/{channel.invite_token}/join/',
            {}, token=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(ChannelMember.objects.filter(
            channel=channel, user=self.bob).exists())

    def test_avatar_requires_multipart(self):
        group = self.make_group()
        token = self.token()
        response = self.api(
            'post', f'/api/v1/groups/{group.id}/avatar/',
            {'avatar': 'not-a-file'}, token=token)
        self.assert_error(response, 415, 'unsupported_media_type')
