import copy
import json
import os
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from clients.sdk import ConstantaAPIError
from desktop.app import format_message
from desktop.controller import (
    ConfigStore,
    DesktopConfig,
    DesktopController,
    DesktopError,
    NotAuthenticated,
    SessionExpired,
    is_auth_error,
)

BASE = 'http://testserver'
ALICE = {'id': 1, 'username': 'alice', 'display_name': 'Alice', 'avatar_url': ''}
BOB = {'id': 2, 'username': 'bob', 'display_name': 'Bob', 'avatar_url': ''}
CAROL = {'id': 3, 'username': 'carol', 'display_name': 'Carol', 'avatar_url': ''}
GROUP_KEY = 'group:11111111-1111-1111-1111-111111111111'


def cursor_for(index):
    return f'2026-01-01T10:00:{index:02d}Z|msg{index:02d}'


def make_message(identifier, index, sender, content, **extra):
    return {
        'id': identifier,
        'kind': 'direct',
        'cursor': cursor_for(index),
        'sender': copy.deepcopy(sender),
        'content': content,
        'created_at': '2026-01-01T10:00:00Z',
        'created_time': '10:00',
        'created_label': '01.01.2026 10:00',
        'mentions': [],
        'is_mentioned': False,
        'is_own': sender['id'] == ALICE['id'],
        'show_sender': False,
        'can_delete': sender['id'] == ALICE['id'],
        'preview': content[:120],
        'reply_to': None,
        'attachment': None,
        **extra,
    }


def conversation_item(conversation_key, kind, title, *, unread=0, preview=''):
    return {
        'conversation_key': conversation_key,
        'kind': kind,
        'id': conversation_key.split(':', 1)[1],
        'title': title,
        'avatar_url': '',
        'direct_peer': BOB if conversation_key == 'direct:2' else None,
        'role': 'member' if kind == 'group' else None,
        'permissions': [],
        'unread_count': unread,
        'last_message_id': None,
        'last_message_preview': preview,
        'last_message_at': None,
        'is_active': False,
    }


class FakeApi:
    """Мини-сервер контракта /api/v1/ для тестов контроллера."""

    def __init__(self):
        self.token = 'ctd_fake_token_1234567890'
        self.user = copy.deepcopy(ALICE)
        self.users_list = [copy.deepcopy(ALICE), copy.deepcopy(BOB), copy.deepcopy(CAROL)]
        self.conversations = [
            conversation_item('direct:2', 'direct', 'Bob', unread=1, preview='Последнее'),
            conversation_item(GROUP_KEY, 'group', 'Группа', unread=0, preview='В группе'),
        ]
        self.histories = {
            'direct:2': [
                make_message(f'm{i}', i, BOB if i % 2 else ALICE, f'Сообщение {i}')
                for i in range(1, 6)
            ],
            GROUP_KEY: [make_message('g1', 1, BOB, 'В группе', kind='group')],
        }
        self.requests = []
        self.login_payloads = []
        self.logout_calls = 0
        self.sent = []
        self.idempotent = {}
        self.key_owner = {}
        self._next_id = 0

    # --- ответы ----------------------------------------------------------
    @staticmethod
    def _encode(status, payload, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json', **(headers or {})}
        return status, headers, body

    def _ok(self, payload, status=200):
        return self._encode(status, payload)

    def _error(self, status, code, message, details=None):
        error = {'code': code, 'message': message}
        if details is not None:
            error['details'] = details
        return self._encode(status, {'error': error})

    # --- данные для тестов ----------------------------------------------
    def conversation(self, conversation_key):
        for item in self.conversations:
            if item['conversation_key'] == conversation_key:
                return item
        return None

    def add_message(self, conversation_key, sender, content):
        messages = self.histories.setdefault(conversation_key, [])
        number = len(messages) + 1
        message = make_message(
            f'in-{conversation_key.replace(":", "-")}-{number}',
            len(self.histories.get('direct:2', [])) + number + 20,
            sender,
            content,
            kind=conversation_key.split(':', 1)[0],
        )
        messages.append(message)
        item = self.conversation(conversation_key)
        if item is not None:
            item['last_message_preview'] = content
            item['last_message_id'] = message['id']
            if sender['id'] != self.user['id']:
                item['unread_count'] = int(item.get('unread_count') or 0) + 1
        return copy.deepcopy(message)

    def _mark_read(self, conversation_key):
        item = self.conversation(conversation_key)
        if item is not None:
            item['unread_count'] = 0

    def requests_for(self, method, path):
        return [
            item for item in self.requests
            if item['method'] == method and item['path'] == path
        ]

    # --- транспорт -------------------------------------------------------
    def request(self, method, url, *, headers=None, body=None, timeout=None):
        parsed = urlsplit(url)
        path = parsed.path
        query = parse_qs(parsed.query)
        headers = headers or {}
        self.requests.append({
            'method': method,
            'path': path,
            'query': query,
            'headers': dict(headers),
            'body': body,
        })
        data = json.loads(body.decode('utf-8')) if body else {}
        auth = ''
        for name, value in headers.items():
            if name.lower() == 'authorization':
                auth = value
        if path == '/api/v1/auth/login/' and method == 'POST':
            self.login_payloads.append(data)
            if data.get('password') != 'secret':
                return self._error(401, 'invalid_credentials', 'Неверный логин или пароль')
            device = {
                'id': 'dev-1',
                'name': data.get('device_name') or '',
                'platform': data.get('platform') or '',
                'token_prefix': self.token[:12],
                'scopes': ['profile:read', 'messages:read', 'messages:write'],
                'created_at': '2026-01-01T10:00:00Z',
                'last_used_at': None,
                'expires_at': None,
                'revoked_at': None,
            }
            return self._ok({
                'token': self.token,
                'token_type': 'Bearer',
                'scopes': device['scopes'],
                'expires_at': None,
                'device': device,
                'user': copy.deepcopy(self.user),
            })
        if auth != f'Bearer {self.token}':
            return self._error(401, 'invalid_token', 'Токен недействителен')
        if path == '/api/v1/me/' and method == 'GET':
            return self._ok({
                'user': copy.deepcopy(self.user),
                'auth': {
                    'kind': 'device',
                    'scopes': ['profile:read', 'messages:read', 'messages:write'],
                    'device_id': 'dev-1',
                },
            })
        if path == '/api/v1/auth/logout/' and method == 'POST':
            self.logout_calls += 1
            return self._ok({'revoked': True})
        if path == '/api/v1/conversations/' and method == 'GET':
            active = query.get('active_conversation_key', [None])[0]
            items = []
            for item in self.conversations:
                entry = copy.deepcopy(item)
                entry['is_active'] = bool(active) and entry['conversation_key'] == active
                items.append(entry)
            return self._ok({
                'items': items,
                'unread_total': sum(int(i['unread_count'] or 0) for i in items),
            })
        if path == '/api/v1/users/' and method == 'GET':
            needle = (query.get('q', [''])[0] or '').lower()
            found = [
                copy.deepcopy(item) for item in self.users_list
                if needle in (item.get('username') or '').lower()
                or needle in (item.get('display_name') or '').lower()
            ]
            return self._ok({'users': found})
        if path == '/api/v1/messages/history/' and method == 'GET':
            key = query.get('conversation_key', [''])[0]
            limit = int(query.get('limit', ['30'])[0])
            before = query.get('before', [None])[0]
            messages = list(self.histories.get(key, []))
            if before:
                index = next(
                    (i for i, item in enumerate(messages) if item['cursor'] == before),
                    None,
                )
                if index is None:
                    messages = [item for item in messages if item['cursor'] < before]
                else:
                    messages = messages[:index]
            chunk = messages[-limit:] if limit > 0 else messages
            has_earlier = len(messages) > len(chunk)
            if chunk:
                self._mark_read(key)
            return self._ok({
                'conversation_key': key,
                'messages': copy.deepcopy(chunk),
                'has_earlier': has_earlier,
                'earlier_cursor': chunk[0]['cursor'] if has_earlier and chunk else None,
                'latest_cursor': chunk[-1]['cursor'] if chunk else None,
            })
        if path == '/api/v1/messages/sync/' and method == 'GET':
            key = query.get('conversation_key', [''])[0]
            limit = int(query.get('limit', ['30'])[0])
            after = query.get('after', [None])[0]
            messages = list(self.histories.get(key, []))
            if after:
                index = next(
                    (i for i, item in enumerate(messages) if item['cursor'] == after),
                    None,
                )
                if index is None:
                    candidates = [item for item in messages if item['cursor'] > after]
                else:
                    candidates = messages[index + 1:]
                chunk = candidates[:limit]
                has_more = len(candidates) > limit
            else:
                chunk = messages[-limit:] if limit > 0 else messages
                has_more = False
            cursor = chunk[-1]['cursor'] if chunk else (after or '')
            if chunk:
                self._mark_read(key)
            return self._ok({
                'conversation_key': key,
                'messages': copy.deepcopy(chunk),
                'cursor': cursor,
                'has_more': has_more,
            })
        if path == '/api/v1/messages/' and method == 'POST':
            key = data.get('conversation_key') or ''
            client_key = data.get('client_key') or ''
            content = data.get('content') or ''
            slot = (key, client_key)
            if slot in self.idempotent:
                stored = self.idempotent[slot]
                return self._ok({
                    'message': copy.deepcopy(stored),
                    'message_id': stored['id'],
                    'conversation_key': key,
                    'cursor': stored['cursor'],
                    'event_id': f"msg:{stored['id']}:created",
                    'replayed': True,
                })
            if client_key in self.key_owner and self.key_owner[client_key] != key:
                return self._error(409, 'client_key_conflict', 'Ключ уже использован в другом чате')
            self.key_owner[client_key] = key
            self._next_id += 1
            number = self._next_id
            messages = self.histories.setdefault(key, [])
            index = len(messages) + 100 + number
            message = make_message(
                f'11111111-1111-1111-1111-{number:012d}',
                index,
                self.user,
                content,
                kind=key.split(':', 1)[0],
            )
            messages.append(message)
            item = self.conversation(key)
            if item is not None:
                item['last_message_preview'] = content
                item['last_message_id'] = message['id']
                item['unread_count'] = 0
            self.sent.append({'conversation_key': key, 'content': content, 'client_key': client_key})
            self.idempotent[slot] = message
            return self._ok({
                'message': copy.deepcopy(message),
                'message_id': message['id'],
                'conversation_key': key,
                'cursor': message['cursor'],
                'event_id': f"msg:{message['id']}:created",
                'replayed': False,
            }, status=201)
        if path.startswith('/api/v1/messages/') and method == 'DELETE':
            message_id = path.split('/')[-2]
            for key, messages in self.histories.items():
                self.histories[key] = [m for m in messages if m['id'] != message_id]
            return self._ok({
                'deleted': True,
                'message_id': message_id,
                'event_id': f'msg:{message_id}:deleted',
            })
        return self._error(404, 'not_found', f'Нет маршрута {method} {path}')


class ConfigStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'nested', 'config.json')

    def test_missing_file_returns_defaults(self):
        config = ConfigStore(self.path).load()
        self.assertEqual(config.base_url, 'http://127.0.0.1:8000')
        self.assertEqual(config.token, '')
        self.assertIsNone(config.user_id)
        self.assertFalse(ConfigStore(self.path).exists())

    def test_save_and_load_roundtrip(self):
        store = ConfigStore(self.path)
        config = DesktopConfig(
            base_url='http://example.test:8000/',
            token='ctd_secret',
            username='alice',
            user_id=1,
            display_name='Алиса',
            device_id='dev-1',
            last_conversation='direct:2',
            poll_limit=25,
        )
        store.save(config)
        self.assertTrue(store.exists())
        loaded = ConfigStore(self.path).load()
        self.assertEqual(loaded.token, 'ctd_secret')
        self.assertEqual(loaded.username, 'alice')
        self.assertEqual(loaded.user_id, 1)
        self.assertEqual(loaded.display_name, 'Алиса')
        self.assertEqual(loaded.device_id, 'dev-1')
        self.assertEqual(loaded.last_conversation, 'direct:2')
        self.assertEqual(loaded.poll_limit, 25)
        with open(self.path, 'r', encoding='utf-8') as handle:
            raw = json.load(handle)
        self.assertEqual(raw['token'], 'ctd_secret')

        store.save(config, include_token=False)
        self.assertEqual(ConfigStore(self.path).load().token, '')
        self.assertEqual(config.token, 'ctd_secret')

    def test_corrupt_file_returns_defaults(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{not json')
        config = ConfigStore(self.path).load()
        self.assertEqual(config.token, '')
        self.assertEqual(config.base_url, 'http://127.0.0.1:8000')

    def test_bad_types_are_sanitized(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({
                'base_url': 123,
                'token': 5,
                'username': ['x'],
                'user_id': '7',
                'poll_limit': 100000,
                'unknown': 'ignored',
            }, handle)
        config = ConfigStore(self.path).load()
        self.assertEqual(config.base_url, 'http://127.0.0.1:8000')
        self.assertEqual(config.token, '')
        self.assertEqual(config.username, '')
        self.assertIsNone(config.user_id)
        self.assertEqual(config.poll_limit, 200)

    def test_save_propagates_permission_error_without_retry_loop(self):
        store = ConfigStore(self.path)
        with mock.patch(
            'desktop.controller.os.open',
            side_effect=PermissionError('Отказано в доступе'),
        ) as opener:
            with self.assertRaises(PermissionError):
                store.save(DesktopConfig())
        self.assertEqual(opener.call_count, 1)
        self.assertFalse(store.exists())

    def test_env_config_path(self):
        with mock.patch.dict(os.environ, {'CONSTANTA_DESKTOP_CONFIG': self.path}):
            self.assertEqual(ConfigStore().path, os.path.abspath(self.path))


class ControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')
        self.store = ConfigStore(self.path)
        self.api = FakeApi()
        self.controller = DesktopController(
            store=self.store, transport=self.api, timeout=5
        )
        self.controller.config.base_url = BASE

    def login(self, **kwargs):
        return self.controller.login('alice', 'secret', **kwargs)

    def test_login_success_saves_config_and_logout_revokes(self):
        profile = self.login()
        self.assertEqual(profile, {'id': 1, 'username': 'alice', 'display_name': 'Alice'})
        self.assertTrue(self.controller.logged_in)
        self.assertEqual(self.controller.config.token, self.api.token)
        payload = self.api.login_payloads[0]
        self.assertEqual(payload['username'], 'alice')
        self.assertEqual(payload['password'], 'secret')
        self.assertEqual(payload['platform'], 'desktop')
        self.assertTrue(payload['device_name'].startswith('Constanta Desktop'))
        self.assertEqual(payload['device_name'].strip(), payload['device_name'])

        saved = self.store.load()
        self.assertEqual(saved.token, self.api.token)
        self.assertEqual(saved.username, 'alice')
        self.assertEqual(saved.user_id, 1)
        self.assertEqual(saved.device_id, 'dev-1')
        self.assertEqual(saved.display_name, 'Alice')

        self.assertEqual(self.controller.refresh_profile()['username'], 'alice')
        me_request = self.api.requests_for('GET', '/api/v1/me/')[-1]
        self.assertEqual(me_request['headers']['Authorization'], f'Bearer {self.api.token}')

        self.assertTrue(self.controller.logout())
        self.assertEqual(self.api.logout_calls, 1)
        self.assertFalse(self.controller.logged_in)
        self.assertIsNone(self.controller.client)
        self.assertEqual(self.controller.config.token, '')
        self.assertEqual(self.store.load().token, '')
        self.assertEqual(self.store.load().username, 'alice')
        self.assertEqual(self.controller.conversation_list(), [])
        self.assertEqual(self.controller.unread_total, 0)

    def test_login_succeeds_when_config_cannot_be_saved(self):
        with mock.patch.object(
            self.store, 'save', side_effect=PermissionError('Отказано в доступе')
        ):
            profile = self.login()
            self.assertEqual(profile['username'], 'alice')
            self.assertTrue(self.controller.logged_in)
            self.controller.refresh_conversations(self.controller.active_key or None)
            self.controller.open_conversation('direct:2')
            self.assertTrue(self.controller.logout())
        self.assertFalse(self.controller.logged_in)

    def test_login_errors_do_not_save(self):
        with self.assertRaises(ConstantaAPIError) as ctx:
            self.controller.login('alice', 'wrong')
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'invalid_credentials')
        self.assertFalse(self.controller.logged_in)
        self.assertFalse(self.store.exists())
        with self.assertRaises(ValueError):
            self.controller.login('', 'secret')
        with self.assertRaises(ValueError):
            self.controller.login('alice', '')

    def test_login_without_remember_does_not_store_token(self):
        self.login(remember=False)
        self.assertTrue(self.controller.logged_in)
        self.assertFalse(self.store.exists())
        self.controller.logout()

        self.login(remember=True)
        self.assertEqual(self.store.load().token, self.api.token)
        self.controller.logout()

        self.login(remember=False)
        self.assertEqual(self.store.load().token, '')
        self.assertTrue(self.controller.logged_in)

    def test_restore_session_and_expired(self):
        self.login()
        restored = DesktopController(store=self.store, transport=self.api, timeout=5)
        self.assertTrue(restored.logged_in)
        self.assertTrue(restored.restore())
        self.assertEqual(restored.profile()['username'], 'alice')

        self.api.token = 'ctd_rotated_token'
        with self.assertRaises(SessionExpired):
            restored.restore()
        self.assertFalse(restored.logged_in)
        self.assertEqual(restored.config.token, '')
        self.assertEqual(self.store.load().token, '')

        fresh = DesktopController(store=self.store, transport=self.api, timeout=5)
        self.assertFalse(fresh.logged_in)
        self.assertFalse(fresh.restore())

    def test_not_authenticated_errors(self):
        with self.assertRaises(NotAuthenticated):
            self.controller.refresh_conversations()
        with self.assertRaises(NotAuthenticated):
            self.controller.poll_once()
        with self.assertRaises(NotAuthenticated):
            self.controller.send_message('direct:2', 'привет')
        with self.assertRaises(NotAuthenticated):
            self.controller.open_direct('bob')
        self.assertTrue(self.controller.logout())

    def test_open_history_pagination_and_last_conversation(self):
        self.login()
        items = self.controller.refresh_conversations()
        self.assertEqual(
            [item['conversation_key'] for item in items],
            ['direct:2', GROUP_KEY],
        )
        self.assertEqual(self.controller.unread_total, 1)

        messages = self.controller.open_conversation('direct:2', limit=2)
        self.assertEqual([m['id'] for m in messages], ['m4', 'm5'])
        self.assertTrue(self.controller.history_state['direct:2']['has_earlier'])
        self.assertEqual(
            self.controller.history_state['direct:2']['earlier_cursor'],
            cursor_for(4),
        )
        self.assertEqual(self.controller.cursors['direct:2'], cursor_for(5))
        self.assertEqual(self.controller.active_key, 'direct:2')
        self.assertEqual(self.store.load().last_conversation, 'direct:2')
        self.assertEqual(self.controller.conversation('direct:2')['unread_count'], 0)
        self.assertEqual(self.controller.unread_total, 0)

        older = self.controller.load_earlier('direct:2', limit=2)
        self.assertEqual([m['id'] for m in older], ['m2', 'm3'])
        self.assertEqual(
            [m['id'] for m in self.controller.messages['direct:2']],
            ['m2', 'm3', 'm4', 'm5'],
        )
        self.assertEqual(
            self.controller.history_state['direct:2']['earlier_cursor'],
            cursor_for(2),
        )
        older = self.controller.load_earlier('direct:2', limit=2)
        self.assertEqual([m['id'] for m in older], ['m1'])
        self.assertFalse(self.controller.history_state['direct:2']['has_earlier'])
        self.assertEqual(self.controller.load_earlier('direct:2'), [])
        self.assertEqual(
            [m['id'] for m in self.controller.messages['direct:2']],
            ['m1', 'm2', 'm3', 'm4', 'm5'],
        )

    def test_poll_active_only_and_dedupe(self):
        self.login()
        self.controller.refresh_conversations()
        self.controller.open_conversation('direct:2')
        incoming = self.api.add_message('direct:2', BOB, 'Новое сообщение')
        self.api.add_message(GROUP_KEY, BOB, 'В группе новое')

        new_messages = self.controller.poll_once()
        self.assertEqual([m['id'] for m in new_messages], [incoming['id']])
        self.assertEqual(
            self.controller.messages['direct:2'][-1]['id'], incoming['id']
        )
        self.assertEqual(self.controller.cursors['direct:2'], incoming['cursor'])
        self.assertEqual(self.controller.conversation('direct:2')['unread_count'], 0)
        self.assertEqual(self.controller.conversation(GROUP_KEY)['unread_count'], 1)
        self.assertEqual(self.controller.messages.get(GROUP_KEY), None)

        sync_requests = self.api.requests_for('GET', '/api/v1/messages/sync/')
        self.assertEqual(
            {req['query']['conversation_key'][0] for req in sync_requests},
            {'direct:2'},
        )
        self.assertEqual(sync_requests[0]['query']['after'], [cursor_for(5)])

        self.assertEqual(self.controller.poll_once(), [])
        self.assertEqual(len(self.controller.messages['direct:2']), 6)

    def test_poll_more_than_limit_pages(self):
        self.login()
        self.controller.refresh_conversations()
        self.controller.open_conversation('direct:2')
        added = [
            self.api.add_message('direct:2', BOB, f'Пачка {i}') for i in range(5)
        ]
        self.controller.config.poll_limit = 2
        new_messages = self.controller.poll_once()
        self.assertEqual([m['id'] for m in new_messages], [m['id'] for m in added])
        self.assertEqual(self.controller.cursors['direct:2'], added[-1]['cursor'])
        sync_requests = self.api.requests_for('GET', '/api/v1/messages/sync/')
        self.assertEqual(len(sync_requests), 3)
        self.assertEqual(sync_requests[0]['query']['after'], [cursor_for(5)])
        self.assertEqual(sync_requests[1]['query']['after'], [added[1]['cursor']])
        self.assertEqual(self.controller.poll_once(), [])

    def test_poll_empty_conversation_then_first_message(self):
        self.login()
        self.controller.refresh_conversations()
        key = self.controller.open_direct('carol')
        self.assertEqual(key, 'direct:3')
        self.assertEqual(self.controller.messages[key], [])
        self.assertIsNone(self.controller.cursors[key])

        incoming = self.api.add_message(key, BOB, 'Привет, Кэрол')
        self.controller.refresh_conversations(self.controller.active_key)
        self.assertIn(key, self.controller.conversations)
        new_messages = self.controller.poll_once()
        self.assertEqual([m['id'] for m in new_messages], [incoming['id']])
        self.assertEqual(self.controller.cursors[key], incoming['cursor'])
        self.assertEqual(len(self.controller.messages[key]), 1)
        self.assertEqual(self.controller.poll_once(), [])

    def test_send_message_replay_conflict_and_delete(self):
        self.login()
        self.controller.refresh_conversations()
        self.controller.open_conversation('direct:2')

        response = self.controller.send_message(
            'direct:2', 'Привет', client_key='desktop-key-0001'
        )
        self.assertFalse(response['replayed'])
        self.assertTrue(response['message_id'])
        self.assertEqual(self.controller.messages['direct:2'][-1]['content'], 'Привет')
        self.assertEqual(len(self.controller.messages['direct:2']), 6)
        self.assertEqual(self.controller.cursors['direct:2'], response['cursor'])
        self.assertEqual(
            self.controller.conversation('direct:2')['last_message_preview'], 'Привет'
        )

        replay = self.controller.send_message(
            'direct:2', 'Привет', client_key='desktop-key-0001'
        )
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['message_id'], response['message_id'])
        self.assertEqual(len(self.controller.messages['direct:2']), 6)
        self.assertEqual(len(self.api.sent), 1)

        second = self.controller.send_message('direct:2', 'Второе')
        self.assertFalse(second['replayed'])
        self.assertEqual(len(self.controller.messages['direct:2']), 7)
        self.assertEqual(len(self.api.sent), 2)
        self.assertRegex(self.api.sent[-1]['client_key'], r'^desktop-[A-Za-z0-9._:-]+$')

        with self.assertRaises(ValueError):
            self.controller.send_message('direct:2', '   ')

        with self.assertRaises(ConstantaAPIError) as ctx:
            self.controller.send_message(
                GROUP_KEY, 'Чужой чат', client_key='desktop-key-0001'
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, 'client_key_conflict')

        self.controller.delete_message(response['message_id'])
        self.assertNotIn(
            response['message_id'],
            [m['id'] for m in self.controller.messages['direct:2']],
        )
        self.assertEqual(self.controller.poll_once(), [])

    def test_open_direct_search_and_unknown_user(self):
        self.login()
        self.controller.refresh_conversations()
        found = self.controller.find_users('bo')
        self.assertEqual([user['username'] for user in found], ['bob'])

        key = self.controller.open_direct('BOB')
        self.assertEqual(key, 'direct:2')
        self.assertEqual(self.controller.active_key, 'direct:2')
        self.assertEqual(len(self.controller.messages['direct:2']), 5)
        self.assertEqual(self.controller.conversation('direct:2')['title'], 'Bob')

        with self.assertRaises(DesktopError):
            self.controller.open_direct('nobody')
        with self.assertRaises(ValueError):
            self.controller.open_direct('   ')

    def test_open_conversation_without_messages_kept_in_list(self):
        self.login()
        self.controller.refresh_conversations()
        key = self.controller.open_direct('carol')
        self.controller.refresh_conversations(self.controller.active_key)
        self.assertIn(key, self.controller.conversations)
        self.assertEqual(self.controller.conversation(key)['title'], 'Carol')
        self.assertEqual(
            [item['conversation_key'] for item in self.controller.conversation_list()],
            ['direct:2', GROUP_KEY, key],
        )

    def test_auth_error_during_poll_and_forget_session(self):
        self.login()
        self.controller.refresh_conversations()
        self.controller.open_conversation('direct:2')
        self.api.token = 'ctd_another_token'
        with self.assertRaises(ConstantaAPIError) as ctx:
            self.controller.poll_once()
        self.assertTrue(is_auth_error(ctx.exception))
        self.assertEqual(ctx.exception.status, 401)
        self.assertFalse(is_auth_error(DesktopError('x')))
        self.controller.forget_session()
        self.assertFalse(self.controller.logged_in)
        self.assertEqual(self.store.load().token, '')


class FormatMessageTests(unittest.TestCase):
    def test_own_message(self):
        header, body, own = format_message({
            'content': 'Привет',
            'created_time': '10:00',
            'is_own': True,
            'sender': ALICE,
        })
        self.assertEqual(header, '[10:00] Вы')
        self.assertEqual(body, 'Привет')
        self.assertTrue(own)

    def test_other_message_with_reply_and_attachment(self):
        header, body, own = format_message({
            'content': 'Смотри',
            'created_time': '10:01',
            'is_own': False,
            'sender': BOB,
            'reply_to': {'sender_username': 'alice', 'preview': 'старое'},
            'attachment': {'type': 'image', 'original_name': 'cat.png'},
        })
        self.assertEqual(header, '[10:01] Bob')
        self.assertFalse(own)
        self.assertIn('↪ alice: старое', body)
        self.assertIn('Смотри', body)
        self.assertIn('[Изображение: cat.png]', body)

    def test_empty_message(self):
        header, body, own = format_message({'content': '   ', 'sender': BOB})
        self.assertEqual(header, 'Bob')
        self.assertEqual(body, '(без текста)')
        self.assertFalse(own)


if __name__ == '__main__':
    unittest.main()
