"""Тесты публикации WS v1 событий и внутренней проверки сессий."""

import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from chat import realtime_publish
from chat.models import Group, GroupMember
from chat.tests.factories import make_png

User = get_user_model()


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis

    def publish(self, channel, payload):
        self.redis.calls.append(('publish', channel, json.loads(payload)))

    def lpush(self, key, value):
        self.redis.calls.append(('lpush', key, json.loads(value)))

    def ltrim(self, key, start, end):
        self.redis.calls.append(('ltrim', key, start, end))

    def expire(self, key, seconds):
        self.redis.calls.append(('expire', key, seconds))

    def execute(self):
        self.redis.executed += 1
        return []


class FakeRedis:
    def __init__(self):
        self.calls = []
        self.executed = 0

    def pipeline(self, transaction=False):
        return FakePipeline(self)


def published(redis):
    return [
        call[2] for call in redis.calls
        if call[0] == 'publish' and call[1] == 'constanta:events'
    ]


@override_settings(WS_EVENTS_ENABLED=True, WS_EVENT_LOG_MAX=200, WS_EVENT_LOG_TTL=86400)
class RealtimePublishTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username='alice', password='alice-pass-123')
        self.bob = User.objects.create_user(
            username='bob', password='bob-pass-123')
        self.stranger = User.objects.create_user(
            username='stranger', password='stranger-pass-123')
        self.redis = FakeRedis()
        patcher = mock.patch.object(
            realtime_publish, 'get_redis', return_value=self.redis)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._login = {}

    def token(self, user):
        if user.id not in self._login:
            from api.account_services import issue_device_token
            _, secret = issue_device_token(user, name='t', platform='test')
            self._login[user.id] = secret
        return self._login[user.id]

    def api(self, method, path, data=None, token=None, **extra):
        kwargs = dict(extra)
        if token:
            kwargs['HTTP_AUTHORIZATION'] = f'Bearer {token}'
        if data is not None and 'content_type' not in kwargs:
            kwargs['content_type'] = 'application/json'
            kwargs['data'] = json.dumps(data)
        return getattr(self.client, method)(path, **kwargs)

    def send(self, sender, conversation_key, content='hello', **extra):
        payload = {'conversation_key': conversation_key, 'content': content}
        payload.update(extra)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.api(
                'post', '/api/v1/messages/', payload,
                token=self.token(sender),
            )
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json()

    def test_direct_message_created_envelopes_and_log(self):
        sent = self.send(self.alice, f'direct:{self.bob.id}', 'hi bob')
        message_id = sent['message_id']
        events = published(self.redis)
        created = [
            rec for rec in events
            if rec.get('event', {}).get('type') == 'message.created'
        ]
        self.assertEqual(len(created), 2)
        by_user = {rec['target_user_id']: rec for rec in created}
        self.assertEqual(set(by_user), {self.alice.id, self.bob.id})

        alice_event = by_user[self.alice.id]['event']
        self.assertEqual(alice_event['event_id'], f'msg:{message_id}:created')
        self.assertEqual(alice_event['data']['conversation_key'],
                         f'direct:{self.bob.id}')
        self.assertEqual(alice_event['data']['cursor'], sent['cursor'])
        self.assertEqual(alice_event['data']['peer_id'], self.bob.id)
        self.assertTrue(alice_event['data']['message']['is_own'])
        self.assertIsNone(alice_event['data']['message']['attachment'])

        bob_event = by_user[self.bob.id]['event']
        self.assertEqual(bob_event['data']['conversation_key'],
                         f'direct:{self.alice.id}')
        self.assertEqual(bob_event['data']['peer_id'], self.alice.id)
        self.assertFalse(bob_event['data']['message']['is_own'])

        # Журнал resume хранит конверт и курсор отдельно для каждого вида.
        pushes = [c for c in self.redis.calls if c[0] == 'lpush']
        self.assertEqual(
            {(c[1]) for c in pushes},
            {
                f'constanta:ws:log:{self.alice.id}:direct:{self.bob.id}',
                f'constanta:ws:log:{self.bob.id}:direct:{self.alice.id}',
            },
        )
        for _, _key, entry in pushes:
            self.assertEqual(entry['event']['event_id'],
                             f'msg:{message_id}:created')
            self.assertEqual(entry['cursor'], sent['cursor'])

        # Уведомление о новом сообщении тоже уходит адресно Бобу.
        notifications = [
            rec for rec in events
            if rec.get('event', {}).get('type') == 'notification.created'
        ]
        self.assertEqual(len(notifications), 1)
        note = notifications[0]
        self.assertEqual(note['target_user_id'], self.bob.id)
        self.assertEqual(note['event']['data']['type'], 'message')
        self.assertEqual(note['event']['data']['conversation_key'],
                         f'direct:{self.alice.id}')
        self.assertTrue(note['event']['event_id'].startswith('notification:'))
        self.assertNotIn('conversation_key', note.get('log', ''))

    def test_attachment_urls_use_device_and_bot_bases(self):
        from users.api_keys import generate_api_key

        key_token, digest, prefix = generate_api_key()
        bot = User(
            username='helperbot', is_bot=True, bot_owner=self.bob,
            api_key_hash=digest, api_key_prefix=prefix,
        )
        bot.set_unusable_password()
        bot.save()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                '/api/v1/messages/',
                data={
                    'conversation_key': f'direct:{bot.id}',
                    'content': 'pic',
                    'attachment': SimpleUploadedFile(
                        'p.png', make_png(), content_type='image/png'),
                },
                HTTP_AUTHORIZATION=f'Bearer {self.token(self.alice)}',
            )
        self.assertEqual(response.status_code, 201, response.content)
        message_id = response.json()['message_id']
        events = [
            rec for rec in published(self.redis)
            if rec.get('event', {}).get('type') == 'message.created'
        ]
        by_user = {rec['target_user_id']: rec['event'] for rec in events}
        alice_msg = by_user[self.alice.id]['data']['message']
        bot_msg = by_user[bot.id]['data']['message']
        self.assertEqual(
            alice_msg['attachment']['url'],
            f'/api/v1/attachments/{message_id}/')
        self.assertEqual(
            bot_msg['attachment']['url'],
            f'/openapi/v1/attachments/{message_id}/')
        self.assertTrue(bot_msg['attachment']['url'].startswith('/openapi/v1/'))
        self.assertNotIn('/download/', json.dumps(events))

    def test_group_message_targets_members_only(self):
        group = Group.objects.create(name='G', owner=self.alice)
        GroupMember.objects.create(group=group, user=self.alice, role='owner')
        GroupMember.objects.create(group=group, user=self.bob, role='member')
        sent = self.send(self.alice, f'group:{group.id}', 'hello group')
        events = [
            rec for rec in published(self.redis)
            if rec.get('event', {}).get('type') == 'message.created'
        ]
        self.assertEqual(
            {rec['target_user_id'] for rec in events},
            {self.alice.id, self.bob.id},
        )
        by_user = {rec['target_user_id']: rec['event'] for rec in events}
        self.assertEqual(
            by_user[self.bob.id]['data']['conversation_key'],
            f'group:{group.id}')
        self.assertTrue(by_user[self.bob.id]['data']['message']['show_sender'])
        self.assertEqual(by_user[self.alice.id]['event_id'],
                         f"msg:{sent['message_id']}:created")

    def test_public_channel_message_broadcast_for_non_members(self):
        from chat.models import Channel, ChannelMember
        channel = Channel.objects.create(
            name='C', owner=self.alice, is_private=False)
        ChannelMember.objects.create(
            channel=channel, user=self.alice, role='owner')
        sent = self.send(self.alice, f'channel:{channel.id}', 'post')
        events = published(self.redis)
        created = [
            rec for rec in events
            if rec.get('event', {}).get('type') == 'message.created'
        ]
        targeted = [rec for rec in created if rec.get('audience') == 'user']
        self.assertEqual([rec['target_user_id'] for rec in targeted],
                         [self.alice.id])
        broadcast = [
            rec for rec in created if rec.get('audience') == 'conversation']
        self.assertEqual(len(broadcast), 1)
        self.assertEqual(broadcast[0]['exclude_user_ids'], [self.alice.id])
        data = broadcast[0]['event']['data']
        self.assertEqual(data['conversation_key'], f'channel:{channel.id}')
        self.assertFalse(data['message']['is_own'])
        self.assertEqual(broadcast[0]['event']['event_id'],
                         f"msg:{sent['message_id']}:created")
        # Публичная рассылка не пишется в личный журнал resume.
        pushes = [c for c in self.redis.calls if c[0] == 'lpush']
        self.assertEqual(len(pushes), 1)

    def test_message_deleted_envelopes_and_log(self):
        sent = self.send(self.alice, f'direct:{self.bob.id}', 'to delete')
        self.redis.calls.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.api(
                'delete', f"/api/v1/messages/{sent['message_id']}/",
                token=self.token(self.alice),
            )
        self.assertEqual(response.status_code, 200, response.content)
        deleted = [
            rec for rec in published(self.redis)
            if rec.get('event', {}).get('type') == 'message.deleted'
        ]
        self.assertEqual(
            {rec['target_user_id'] for rec in deleted},
            {self.alice.id, self.bob.id},
        )
        for rec in deleted:
            event = rec['event']
            self.assertEqual(event['event_id'],
                             f"msg:{sent['message_id']}:deleted")
            self.assertEqual(event['data']['message_id'], sent['message_id'])
            self.assertNotIn('cursor', event['data'])
        by_user = {rec['target_user_id']: rec['event'] for rec in deleted}
        self.assertEqual(by_user[self.alice.id]['data']['conversation_key'],
                         f'direct:{self.bob.id}')
        pushes = [c for c in self.redis.calls if c[0] == 'lpush']
        self.assertEqual(len(pushes), 2)
        for _, _key, entry in pushes:
            self.assertEqual(entry['event']['event_id'],
                             f"msg:{sent['message_id']}:deleted")
            # Курсор журнала удаления — время удаления, не создания:
            # иначе resume после удаления старого сообщения терял бы
            # более новые события.
            self.assertEqual(entry['cursor'].split('|')[1],
                             sent['message_id'])
            self.assertNotEqual(entry['cursor'], sent['cursor'])

    def test_revoke_device_and_rotate_bot_emit_control_disconnect(self):
        from api import account_services
        from users.models import DeviceToken

        device, secret = account_services.issue_device_token(
            self.alice, name='laptop', platform='desktop')
        self.redis.calls.clear()
        account_services.revoke_device(self.alice, device.id)
        controls = [
            rec['control'] for rec in published(self.redis)
            if 'control' in rec
        ]
        self.assertEqual(len(controls), 1)
        self.assertEqual(controls[0]['token_hash'], device.token_hash)
        self.assertEqual(controls[0]['code'], 4401)

        bot_data = account_services.create_bot(
            self.alice, {'username': 'helper__bot'})
        bot_id = bot_data['bot']['id']
        self.redis.calls.clear()
        account_services.rotate_bot_key(self.alice, bot_id)
        controls = [
            rec['control'] for rec in published(self.redis)
            if 'control' in rec
        ]
        self.assertEqual(controls[0]['user_id'], bot_id)
        self.assertEqual(controls[0]['code'], 4401)
        self.redis.calls.clear()
        account_services.delete_bot(self.alice, bot_id)
        controls = [
            rec['control'] for rec in published(self.redis)
            if 'control' in rec
        ]
        self.assertEqual(controls[0]['user_id'], bot_id)

    def test_disabled_feature_is_noop(self):
        with override_settings(WS_EVENTS_ENABLED=False):
            account_services_result = realtime_publish.publish_control_disconnect(
                user_id=1)
        self.assertEqual(account_services_result, 0)
        self.assertEqual(self.redis.calls, [])


@override_settings(WS_INTERNAL_SECRET='internal-test-secret')
class InternalWsAuthTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(
            username='alice', password='alice-pass-123')

    def post(self, payload=None, secret='internal-test-secret', raw=None):
        body = raw if raw is not None else json.dumps(payload or {})
        headers = {}
        if secret is not None:
            headers['HTTP_X_INTERNAL_TOKEN'] = secret
        return self.client.post(
            '/internal/ws-auth/', data=body,
            content_type='application/json', **headers)

    def test_requires_internal_secret(self):
        response = self.post({'sessionid': 'x'}, secret='wrong')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error']['code'], 'forbidden')

    def test_returns_authenticated_session_user(self):
        self.client.force_login(self.alice)
        session_key = self.client.cookies['sessionid'].value
        response = self.post({'sessionid': session_key})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['user_id'], self.alice.id)
        self.assertFalse(response.json()['is_bot'])

    def test_rejects_unknown_session_and_bad_json(self):
        response = self.post({'sessionid': 'nonexistent'})
        self.assertEqual(response.status_code, 401)
        response = self.post(raw='{bad')
        self.assertEqual(response.status_code, 400)

    def test_rejects_bot_and_banned_and_changed_password(self):
        self.client.force_login(self.alice)
        session_key = self.client.cookies['sessionid'].value
        self.alice.banned_at = self.alice.date_joined
        self.alice.save(update_fields=['banned_at'])
        response = self.post({'sessionid': session_key})
        self.assertEqual(response.status_code, 403)
        self.alice.banned_at = None
        self.alice.save(update_fields=['banned_at'])

        self.alice.set_password('new-password-123')
        self.alice.save(update_fields=['password'])
        response = self.post({'sessionid': session_key})
        self.assertEqual(response.status_code, 401)

    def test_rejects_bot_session(self):
        bot = User.objects.create_user(
            username='helperbot', is_bot=True, bot_owner=self.alice)
        bot.set_unusable_password()
        bot.save()
        # Сессию бота руками (Django не логинит ботов паролем).
        self.client.force_login(bot)
        session_key = self.client.cookies['sessionid'].value
        response = self.post({'sessionid': session_key})
        self.assertEqual(response.status_code, 401)
