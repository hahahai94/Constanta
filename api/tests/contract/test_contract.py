"""Чёрный ящик-тесты контракта Constanta API по BASE_URL.

Запуск (сервер уже работает):

    uv run python -m unittest api.tests.contract.test_contract -v

Один и тот же набор должен проходить против Django и против Go: все
запросы идут по HTTP на BASE_URL, ответы валидируются по OpenAPI-схеме.
Учётные записи берутся из переменных окружения или создаются через
Django ORM (только как bootstrap для общей БД):

    BASE_URL=http://127.0.0.1:8000
    CONTRACT_USER_A=contract_alice
    CONTRACT_USER_B=contract_bob
    CONTRACT_USER_C=contract_stranger
    CONTRACT_PASSWORD=contract-pass-123
    CONTRACT_TOKEN_A=...   # необязательно: готовый токен устройства A
    CONTRACT_TOKEN_B=...
"""

import json
import os
import struct
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

from api.tests.contract.schema import Contract

BASE_URL = os.environ.get('BASE_URL', 'http://127.0.0.1:8000').rstrip('/')
PASSWORD = os.environ.get('CONTRACT_PASSWORD', 'contract-pass-123')
USER_A = os.environ.get('CONTRACT_USER_A', 'contract_alice')
USER_B = os.environ.get('CONTRACT_USER_B', 'contract_bob')
USER_C = os.environ.get('CONTRACT_USER_C', 'contract_stranger')


def _make_png(width=2, height=2):
    """Валидный PNG без внешних библиотек."""

    def chunk(tag, data):
        return (
            struct.pack('>I', len(data)) + tag + data
            + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
        )

    raw = b''.join(b'\x00' + b'\xff\x00\x00' * width for _ in range(height))
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
        + chunk(b'IDAT', zlib.compress(raw))
        + chunk(b'IEND', b'')
    )


PNG_2X2 = _make_png()


def _ensure_users():
    """Создаёт тестовых пользователей в БД (bootstrap вне HTTP).

    Если учётные записи заданы через CONTRACT_USER_A/B, считаем, что они
    уже существуют (нужно для запуска против Go/внешней БД). Если заданы
    только имена по умолчанию — создаём их через Django ORM.
    """
    if os.environ.get('CONTRACT_TOKEN_A') and os.environ.get('CONTRACT_TOKEN_B'):
        return
    if os.environ.get('CONTRACT_USER_A') and os.environ.get('CONTRACT_USER_B'):
        return
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    if root not in sys.path:
        sys.path.insert(0, root)
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Constanta.settings')
    import django
    django.setup()
    from django.contrib.auth import get_user_model

    User = get_user_model()
    for username in (USER_A, USER_B, USER_C):
        user, _ = User.objects.get_or_create(username=username)
        user.is_bot = False
        user.is_active = True
        user.banned_at = None
        user.bot_owner = None
        user.set_password(PASSWORD)
        user.save()


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body

    @property
    def content_type(self):
        return (self.headers.get('content-type', '')
                .split(';')[0].strip().lower())

    def json(self):
        return json.loads(self.body.decode('utf-8'))

    def text(self):
        return self.body.decode('utf-8', errors='replace')


class HttpClient:
    def __init__(self, base_url):
        self.base_url = base_url

    def request(self, method, path, *, token=None, body=None, json_body=None,
                multipart=None, headers=None, query=None):
        url = path if path.startswith('http') else self.base_url + path
        if query:
            pairs = []
            for key, value in query.items():
                if value is None:
                    continue
                pairs.append((key, str(value)))
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(pairs)
        data = None
        hdrs = dict(headers or {})
        if token:
            hdrs.setdefault('Authorization', f'Bearer {token}')
        if json_body is not None:
            data = json.dumps(json_body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        elif multipart is not None:
            data, content_type = _encode_multipart(**multipart)
            hdrs.setdefault('Content-Type', content_type)
        elif body is not None:
            data = body.encode('utf-8') if isinstance(body, str) else body
        req = urllib.request.Request(
            url, data=data, method=method.upper(), headers=hdrs,
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return Response(resp.status, dict(resp.headers), resp.read())
        except urllib.error.HTTPError as exc:
            try:
                return Response(exc.code, dict(exc.headers), exc.read())
            finally:
                exc.close()


def _encode_multipart(fields=None, files=None):
    boundary = '----constanta' + uuid.uuid4().hex
    chunks = []
    for name, value in (fields or {}).items():
        chunks.append(f'--{boundary}\r\n'.encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            .encode('utf-8'))
        chunks.append(str(value).encode('utf-8'))
        chunks.append(b'\r\n')
    for name, (filename, content, content_type) in (files or {}).items():
        chunks.append(f'--{boundary}\r\n'.encode())
        chunks.append(
            (f'Content-Disposition: form-data; name="{name}"; '
             f'filename="{filename}"\r\n').encode('utf-8'))
        chunks.append(f'Content-Type: {content_type}\r\n\r\n'.encode())
        chunks.append(content)
        chunks.append(b'\r\n')
    chunks.append(f'--{boundary}--\r\n'.encode())
    return b''.join(chunks), f'multipart/form-data; boundary={boundary}'


@unittest.skipUnless(
    os.environ.get('BASE_URL'),
    'Контрактные тесты запускаются только с явно заданным BASE_URL',
)
class ContractTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = Contract()
        cls.http = HttpClient(BASE_URL)
        cls.creds = {}
        cls.tokens = {}
        if os.environ.get('CONTRACT_TOKEN_A'):
            cls.tokens['a'] = os.environ['CONTRACT_TOKEN_A']
        if os.environ.get('CONTRACT_TOKEN_B'):
            cls.tokens['b'] = os.environ['CONTRACT_TOKEN_B']
        if not cls.tokens:
            _ensure_users()
            cls.creds['a'] = (USER_A, PASSWORD)
            cls.creds['b'] = (USER_B, PASSWORD)
            cls.creds['c'] = (USER_C, PASSWORD)
            cls.tokens['a'] = cls._login(USER_A, PASSWORD)['token']
            cls.tokens['b'] = cls._login(USER_B, PASSWORD)['token']
        # id пользователей узнаём через /me/ по токенам.
        me_a = cls._get('/api/v1/me/', cls.tokens['a'])
        cls.user_a = me_a['user']
        me_b = cls._get('/api/v1/me/', cls.tokens['b'])
        cls.user_b = me_b['user']

    # --- helpers ---------------------------------------------------------
    @classmethod
    def _login(cls, username, password, **extra):
        body = {'username': username, 'password': password, **extra}
        resp = cls.http.request(
            'POST', '/api/v1/auth/login/', json_body=body)
        if resp.status != 200:
            raise AssertionError(
                f'login {username!r} failed: {resp.status} {resp.text()}')
        data = resp.json()
        cls.contract.validate(
            'POST', '/api/v1/auth/login/', 200, data)
        return data

    @classmethod
    def _get(cls, path, token, query=None):
        resp = cls.http.request('GET', path, token=token, query=query)
        if resp.status != 200:
            raise AssertionError(
                f'GET {path} failed: {resp.status} {resp.text()}')
        return resp.json()

    def call(self, method, template, path, *, status, token=None,
             operation=None, json_body=None, body=None, multipart=None,
             headers=None, query=None, expect_json=True):
        """HTTP-вызов + валидация ответа по схеме для `operation`.

        `operation` — (method, path_template) из OpenAPI; по умолчанию
        совпадает с `method, template`.
        """
        op_method, op_path = operation or (method, template)
        resp = self.http.request(
            method, path, token=token, json_body=json_body, body=body,
            multipart=multipart, headers=headers, query=query,
        )
        self.assertEqual(
            resp.status, status,
            f'{method.upper()} {path}: {resp.status} != {status}: {resp.text()}',
        )
        if expect_json:
            self.assertEqual(resp.content_type, 'application/json',
                             f'{method.upper()} {path}: не JSON')
            payload = resp.json()
            self.contract.validate(op_method, op_path, status, payload)
            return payload, resp
        return resp, resp

    def assert_error(self, method, template, path, *, status, code,
                     token=None, json_body=None, body=None, headers=None,
                     query=None):
        resp = self.http.request(
            method, path, token=token, json_body=json_body, body=body,
            headers=headers, query=query,
        )
        self.assertEqual(
            resp.status, status,
            f'{method.upper()} {path}: {resp.status} != {status}: {resp.text()}',
        )
        self.assertEqual(
            resp.content_type, 'application/json',
            f'{method.upper()} {path}: ошибка не JSON')
        payload = resp.json()
        self.contract.validate_named('ErrorResponse', payload)
        self.assertEqual(
            payload['error']['code'], code,
            f'{method.upper()} {path}: {payload}')
        return payload['error']

    def _token_for_c(self):
        if 'c' in self.tokens:
            return self.tokens['c']
        if self.creds.get('c'):
            data = self._login(*self.creds['c'])
            self.tokens['c'] = data['token']
            return data['token']
        self.skipTest('Нет учётной записи/токена C для проверки чужих ресурсов')

    # --- tests -----------------------------------------------------------
    def test_01_auth_errors_and_me(self):
        login = self._login(USER_A, PASSWORD)
        self.assertTrue(login['token'].startswith('ctd_'))
        self.assertEqual(login['token_type'], 'Bearer')
        self.assertTrue(login['scopes'])
        self.assertEqual(login['user']['username'], USER_A)
        self.assertNotIn('email', login['user'])

        me, _ = self.call(
            'GET', '/api/v1/me/', '/api/v1/me/', status=200,
            token=login['token'],
        )
        self.assertEqual(me['user']['username'], USER_A)
        self.assertEqual(me['auth']['kind'], 'device')
        self.assertEqual(me['auth']['device_id'], login['device']['id'])

        # Ошибки — всегда JSON и всегда по единой схеме ErrorResponse.
        self.assert_error(
            'POST', '/api/v1/auth/login/', '/api/v1/auth/login/',
            status=401, code='invalid_credentials',
            json_body={'username': USER_A, 'password': 'wrong-password'},
        )
        self.assert_error(
            'GET', '/api/v1/me/', '/api/v1/me/', status=401,
            code='unauthorized',
        )
        self.assert_error(
            'GET', '/api/v1/me/', '/api/v1/me/', status=401,
            code='invalid_token', token='ctd_not-a-real-token',
        )
        # Неизвестный путь / метод / тело.
        self.assert_error(
            'GET', '/api/v1/me/', '/api/v1/no-such-endpoint/', status=404,
            code='not_found', token=self.tokens['a'],
        )
        self.assert_error(
            'GET', '/api/v1/messages/', '/api/v1/messages/', status=405,
            code='method_not_allowed', token=self.tokens['a'],
        )
        self.assert_error(
            'POST', '/api/v1/auth/login/', '/api/v1/auth/login/',
            status=400, code='invalid_json',
            body='{bad', headers={'Content-Type': 'application/json'},
        )
        self.assert_error(
            'POST', '/api/v1/auth/login/', '/api/v1/auth/login/',
            status=415, code='unsupported_media_type',
            body='username=a&password=b',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
        )

    def test_02_devices_scopes_and_revoke(self):
        token_a = self.tokens['a']
        created, _ = self.call(
            'POST', '/api/v1/me/devices/', '/api/v1/me/devices/',
            status=201, token=token_a,
            json_body={
                'name': 'Contract laptop', 'platform': 'desktop',
                'scopes': ['profile:read'],
            },
        )
        new_token = created['token']
        self.assertTrue(new_token.startswith('ctd_'))
        device_id = created['device']['id']

        # Урезанный scope: /me/ работает, устройства — 403.
        self.call(
            'GET', '/api/v1/me/', '/api/v1/me/', status=200, token=new_token)
        self.assert_error(
            'GET', '/api/v1/me/devices/', '/api/v1/me/devices/',
            status=403, code='insufficient_scope', token=new_token,
        )

        listing, _ = self.call(
            'GET', '/api/v1/me/devices/', '/api/v1/me/devices/',
            status=200, token=token_a,
        )
        self.assertTrue(any(
            item['id'] == device_id and item['is_current'] is False
            for item in listing['devices']
        ))

        revoked, _ = self.call(
            'DELETE', '/api/v1/me/devices/{device_id}/',
            f'/api/v1/me/devices/{device_id}/',
            status=200, token=token_a,
        )
        self.assertIsNotNone(revoked['device']['revoked_at'])
        self.assert_error(
            'GET', '/api/v1/me/', '/api/v1/me/', status=401,
            code='token_revoked', token=new_token,
        )

    def test_03_bots_and_openapi_lifecycle(self):
        token_a = self.tokens['a']
        suffix = uuid.uuid4().hex[:8]
        bot_username = f'ctrbot_{suffix}'
        created, _ = self.call(
            'POST', '/api/v1/me/bots/', '/api/v1/me/bots/',
            status=201, token=token_a,
            json_body={
                'username': bot_username,
                'display_name': f'Contract_{suffix}',
                'bio': 'contract test bot',
            },
        )
        bot_id = created['bot']['id']
        bot_key = created['api_key']
        self.assertTrue(bot_key.startswith('ct_'))
        self.assertTrue(created['bot']['is_bot'])

        # Ключ бота работает только в /openapi/v1/.
        bot_me, _ = self.call(
            'GET', '/openapi/v1/me/', '/openapi/v1/me/', status=200,
            token=bot_key,
        )
        self.assertEqual(bot_me['bot']['id'], bot_id)
        self.assertEqual(bot_me['owner']['id'], self.user_a['id'])
        self.assert_error(
            'GET', '/api/v1/me/', '/api/v1/me/', status=401,
            code='invalid_token', token=bot_key,
        )
        self.assert_error(
            'POST', '/api/v1/auth/login/', '/api/v1/auth/login/',
            status=401, code='invalid_credentials',
            json_body={'username': bot_username, 'password': PASSWORD},
        )

        patched, _ = self.call(
            'PATCH', '/api/v1/me/bots/{bot_id}/',
            f'/api/v1/me/bots/{bot_id}/',
            status=200, token=token_a,
            json_body={'display_name': f'Renamed{suffix}', 'is_active': True},
        )
        self.assertEqual(patched['bot']['display_name'], f'Renamed{suffix}')

        rotated, _ = self.call(
            'POST', '/api/v1/me/bots/{bot_id}/rotate-key/',
            f'/api/v1/me/bots/{bot_id}/rotate-key/',
            status=200, token=token_a, json_body={},
        )
        new_bot_key = rotated['api_key']
        self.assertNotEqual(new_bot_key, bot_key)
        self.assert_error(
            'GET', '/openapi/v1/me/', '/openapi/v1/me/', status=401,
            code='invalid_token', token=bot_key,
        )
        self.call(
            'GET', '/openapi/v1/me/', '/openapi/v1/me/', status=200,
            token=new_bot_key,
        )

        self.call(
            'DELETE', '/api/v1/me/bots/{bot_id}/',
            f'/api/v1/me/bots/{bot_id}/',
            status=200, token=token_a,
        )
        self.assert_error(
            'GET', '/openapi/v1/me/', '/openapi/v1/me/', status=401,
            code='invalid_token', token=new_bot_key,
        )

    def test_04_messages_idempotency_sync_history_delete(self):
        token_a = self.tokens['a']
        token_b = self.tokens['b']
        key = 'ct-' + uuid.uuid4().hex
        body = {
            'conversation_key': f"direct:{self.user_b['id']}",
            'content': 'contract hello',
            'client_key': key,
        }
        first, _ = self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=201,
            token=token_a, json_body=body,
        )
        self.assertFalse(first['replayed'])
        self.assertEqual(first['conversation_key'],
                         f"direct:{self.user_b['id']}")
        message_id = first['message_id']
        cursor = first['cursor']
        self.assertEqual(first['event_id'], f'msg:{message_id}:created')
        self.assertEqual(first['message']['content'], 'contract hello')

        replay, _ = self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=200,
            token=token_a, json_body=body,
        )
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['message_id'], message_id)

        if self.creds.get('c') or 'c' in self.tokens:
            token_c = self._token_for_c()
            self.assert_error(
                'POST', '/api/v1/messages/', '/api/v1/messages/',
                status=409, code='client_key_conflict', token=token_a,
                json_body={
                    'conversation_key': f"direct:{self._user_c_id(token_c)}",
                    'content': 'other chat', 'client_key': key,
                },
            )

        # B видит сообщение в списке бесед, sync и history.
        conversations, _ = self.call(
            'GET', '/api/v1/conversations/', '/api/v1/conversations/',
            status=200, token=token_b,
        )
        direct = [
            item for item in conversations['items']
            if item['conversation_key'] == f"direct:{self.user_a['id']}"
        ]
        self.assertTrue(direct)
        self.assertEqual(direct[0]['last_message_preview'], 'contract hello')

        sync, _ = self.call(
            'GET', '/api/v1/messages/sync/', '/api/v1/messages/sync/',
            status=200, token=token_b,
            query={
                'conversation_key': f"direct:{self.user_a['id']}",
            },
        )
        self.assertIn(message_id, [m['id'] for m in sync['messages']])

        history, _ = self.call(
            'GET', '/api/v1/messages/history/', '/api/v1/messages/history/',
            status=200, token=token_a,
            query={
                'conversation_key': f"direct:{self.user_b['id']}",
                'before': cursor,
            },
        )
        self.assertIn('has_earlier', history)

        self.assert_error(
            'GET', '/api/v1/messages/sync/', '/api/v1/messages/sync/',
            status=400, code='invalid_cursor', token=token_a,
            query={
                'conversation_key': f"direct:{self.user_b['id']}",
                'after': 'garbage',
            },
        )

        # Удалить чужое нельзя; своё — можно, после чего sync его не вернёт.
        self.assert_error(
            'DELETE', '/api/v1/messages/{message_id}/',
            f'/api/v1/messages/{message_id}/',
            status=403, code='forbidden', token=token_b,
        )
        deleted, _ = self.call(
            'DELETE', '/api/v1/messages/{message_id}/',
            f'/api/v1/messages/{message_id}/',
            status=200, token=token_a,
        )
        self.assertTrue(deleted['deleted'])
        self.assertEqual(deleted['event_id'], f'msg:{message_id}:deleted')

        after_delete, _ = self.call(
            'GET', '/api/v1/messages/sync/', '/api/v1/messages/sync/',
            status=200, token=token_a,
            query={
                'conversation_key': f"direct:{self.user_b['id']}",
                'after': cursor,
            },
        )
        self.assertNotIn(message_id,
                         [m['id'] for m in after_delete['messages']])

    def _user_c_id(self, token_c):
        if not hasattr(self.__class__, '_user_c'):
            me = self._get('/api/v1/me/', token_c)
            self.__class__._user_c = me['user']
        return self.__class__._user_c['id']

    def test_05_attachment_multipart_and_download(self):
        token_a = self.tokens['a']
        key = 'up-' + uuid.uuid4().hex
        payload, _ = self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=201,
            token=token_a,
            multipart={
                'fields': {
                    'conversation_key': f"direct:{self.user_b['id']}",
                    'content': 'photo',
                    'client_key': key,
                },
                'files': {
                    'attachment': ('photo.png', PNG_2X2, 'image/png'),
                },
            },
        )
        attachment = payload['message']['attachment']
        self.assertIsNotNone(attachment)
        self.assertEqual(attachment['type'], 'image')
        self.assertEqual(
            attachment['url'],
            f"/api/v1/attachments/{payload['message_id']}/")
        self.assertEqual(
            attachment['inline_url'],
            f"/api/v1/attachments/{payload['message_id']}/?inline=1")

        resp = self.http.request(
            'GET', attachment['url'], token=token_a)
        self.assertEqual(resp.status, 200, resp.text())
        self.assertEqual(resp.content_type, 'image/png')
        self.assertEqual(resp.headers.get('x-content-type-options'), 'nosniff')
        self.assertEqual(resp.body, PNG_2X2)

        inline = self.http.request(
            'GET', attachment['inline_url'], token=token_a)
        self.assertEqual(inline.status, 200)
        self.assertIn('inline', inline.headers.get('content-disposition', ''))

        # Посторонний не скачивает вложение.
        if self.creds.get('c') or 'c' in self.tokens:
            token_c = self._token_for_c()
            self.assert_error(
                'GET', '/api/v1/attachments/{message_id}/',
                attachment['url'], status=403, code='forbidden',
                token=token_c,
            )

    def test_06_groups_crud_members_and_messages(self):
        token_a = self.tokens['a']
        token_b = self.tokens['b']
        name = f'Group {uuid.uuid4().hex[:8]}'
        created, _ = self.call(
            'POST', '/api/v1/groups/', '/api/v1/groups/', status=201,
            token=token_a,
            json_body={'name': name, 'description': 'contract group'},
        )
        group = created['group']
        group_id = group['id']
        self.assertEqual(group['role'], 'owner')
        self.assertIn('add_members', group['permissions'])

        listing, _ = self.call(
            'GET', '/api/v1/groups/', '/api/v1/groups/', status=200,
            token=token_a,
        )
        self.assertIn(group_id, [g['id'] for g in listing['groups']])

        updated, _ = self.call(
            'PATCH', '/api/v1/groups/{group_id}/',
            f'/api/v1/groups/{group_id}/',
            status=200, token=token_a,
            json_body={'name': name + ' edited'},
        )
        self.assertEqual(updated['group']['name'], name + ' edited')

        added, _ = self.call(
            'POST', '/api/v1/groups/{group_id}/members/add/',
            f'/api/v1/groups/{group_id}/members/add/',
            status=201, token=token_a,
            json_body={'user_id': self.user_b['id']},
        )
        self.assertEqual(added['member']['user']['id'], self.user_b['id'])

        members, _ = self.call(
            'GET', '/api/v1/groups/{group_id}/members/',
            f'/api/v1/groups/{group_id}/members/',
            status=200, token=token_b,
        )
        self.assertEqual(len(members['members']), 2)

        promoted, _ = self.call(
            'PATCH', '/api/v1/groups/{group_id}/members/{user_id}/',
            f"/api/v1/groups/{group_id}/members/{self.user_b['id']}/",
            status=200, token=token_a,
            json_body={'role': 'admin', 'permissions': ['delete_messages']},
        )
        self.assertEqual(promoted['member']['role'], 'admin')
        self.assertEqual(promoted['member']['permissions'], ['delete_messages'])

        message, _ = self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=201,
            token=token_b,
            json_body={
                'conversation_key': f'group:{group_id}',
                'content': 'hello group',
            },
        )
        self.assertEqual(message['message']['kind'], 'group')

        # Обычный участник не может менять группу.
        if self.creds.get('c') or 'c' in self.tokens:
            token_c = self._token_for_c()
            self.assert_error(
                'PATCH', '/api/v1/groups/{group_id}/',
                f'/api/v1/groups/{group_id}/',
                status=403, code='forbidden', token=token_c,
                json_body={'name': 'hack'},
            )

        removed, _ = self.call(
            'DELETE', '/api/v1/groups/{group_id}/members/{user_id}/',
            f"/api/v1/groups/{group_id}/members/{self.user_b['id']}/",
            status=200, token=token_a,
        )
        self.assertTrue(removed['removed'])
        self.assertEqual(removed['user_id'], self.user_b['id'])

        self.call(
            'DELETE', '/api/v1/groups/{group_id}/',
            f'/api/v1/groups/{group_id}/',
            status=200, token=token_a,
        )

    def test_07_channels_crud_join_posts_and_invite(self):
        token_a = self.tokens['a']
        token_b = self.tokens['b']
        name = f'Channel {uuid.uuid4().hex[:8]}'
        created, _ = self.call(
            'POST', '/api/v1/channels/', '/api/v1/channels/', status=201,
            token=token_a,
            json_body={'name': name, 'description': 'contract channel'},
        )
        channel = created['channel']
        channel_id = channel['id']
        self.assertEqual(channel['role'], 'owner')
        self.assertTrue(channel['invite_url'])

        post, _ = self.call(
            'POST', '/api/v1/channels/{channel_id}/posts/',
            f'/api/v1/channels/{channel_id}/posts/',
            status=201, token=token_a,
            json_body={'content': 'first post'},
        )
        self.assertEqual(post['message']['kind'], 'channel')

        bob_list, _ = self.call(
            'GET', '/api/v1/channels/', '/api/v1/channels/', status=200,
            token=token_b,
        )
        self.assertIn(channel_id,
                      [c['id'] for c in bob_list['discover']])

        joined, _ = self.call(
            'POST', '/api/v1/channels/{channel_id}/join/',
            f'/api/v1/channels/{channel_id}/join/',
            status=200, token=token_b, json_body={},
        )
        self.assertTrue(joined['joined'])

        self.assert_error(
            'POST', '/api/v1/channels/{channel_id}/posts/',
            f'/api/v1/channels/{channel_id}/posts/',
            status=403, code='forbidden', token=token_b,
            json_body={'content': 'not allowed'},
        )

        members, _ = self.call(
            'GET', '/api/v1/channels/{channel_id}/members/',
            f'/api/v1/channels/{channel_id}/members/',
            status=200, token=token_a,
        )
        self.assertEqual(len(members['members']), 2)

        updated, _ = self.call(
            'PATCH', '/api/v1/channels/{channel_id}/',
            f'/api/v1/channels/{channel_id}/',
            status=200, token=token_a,
            json_body={'name': name + ' edited'},
        )
        self.assertEqual(updated['channel']['name'], name + ' edited')

        regenerated, _ = self.call(
            'POST', '/api/v1/channels/{channel_id}/invite/regenerate/',
            f'/api/v1/channels/{channel_id}/invite/regenerate/',
            status=200, token=token_a, json_body={},
        )
        self.assertNotEqual(regenerated['channel']['invite_url'],
                            channel['invite_url'])

        left, _ = self.call(
            'POST', '/api/v1/channels/{channel_id}/leave/',
            f'/api/v1/channels/{channel_id}/leave/',
            status=200, token=token_b, json_body={},
        )
        self.assertTrue(left['left'])

        self.call(
            'DELETE', '/api/v1/channels/{channel_id}/',
            f'/api/v1/channels/{channel_id}/',
            status=200, token=token_a,
        )

    def test_08_notifications_poll_and_read_all(self):
        token_a = self.tokens['a']
        token_b = self.tokens['b']
        self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=201,
            token=token_a,
            json_body={
                'conversation_key': f"direct:{self.user_b['id']}",
                'content': 'notify ' + uuid.uuid4().hex[:8],
            },
        )
        poll, _ = self.call(
            'GET', '/api/v1/notifications/poll/',
            '/api/v1/notifications/poll/',
            status=200, token=token_b,
            query={'since': '1970-01-01T00:00:00Z'},
        )
        self.assertIn('unread_notifications_count', poll)
        self.assertTrue(poll['cursor'])

        read, _ = self.call(
            'POST', '/api/v1/notifications/read-all/',
            '/api/v1/notifications/read-all/',
            status=200, token=token_b, json_body={},
        )
        self.assertGreaterEqual(read['notifications_updated'], 1)

        after, _ = self.call(
            'GET', '/api/v1/notifications/poll/',
            '/api/v1/notifications/poll/',
            status=200, token=token_b,
            query={'since': poll['cursor']},
        )
        self.assertEqual(after['events'], [])

    def test_09_bot_openapi_messaging(self):
        token_a = self.tokens['a']
        suffix = uuid.uuid4().hex[:8]
        created, _ = self.call(
            'POST', '/api/v1/me/bots/', '/api/v1/me/bots/', status=201,
            token=token_a, json_body={'username': f'msg_bot_{suffix}'},
        )
        bot_id = created['bot']['id']
        bot_key = created['api_key']

        sent, _ = self.call(
            'POST', '/openapi/v1/messages/', '/openapi/v1/messages/',
            status=201, token=bot_key,
            json_body={
                'conversation_key': f"direct:{self.user_a['id']}",
                'content': 'bot says hi',
                'client_key': 'bot-' + uuid.uuid4().hex,
            },
        )
        self.assertEqual(sent['message']['sender']['username'],
                         f'msg_bot_{suffix}')
        message_id = sent['message_id']
        self.assertTrue(sent['message']['attachment'] is None)

        # A может ответить боту, бот читает историю/синхронизацию.
        self.call(
            'POST', '/api/v1/messages/', '/api/v1/messages/', status=201,
            token=token_a,
            json_body={
                'conversation_key': f'direct:{bot_id}',
                'content': 'hello bot',
            },
        )
        history, _ = self.call(
            'GET', '/openapi/v1/messages/history/',
            '/openapi/v1/messages/history/',
            status=200, token=bot_key,
            query={
                'conversation_key': f"direct:{self.user_a['id']}",
            },
        )
        self.assertTrue(any(m['id'] == message_id
                            for m in history['messages']))

        conversations, _ = self.call(
            'GET', '/openapi/v1/conversations/',
            '/openapi/v1/conversations/', status=200, token=bot_key,
        )
        self.assertTrue(conversations['items'])

        users, _ = self.call(
            'GET', '/openapi/v1/users/', '/openapi/v1/users/', status=200,
            token=bot_key, query={'q': USER_A},
        )
        self.assertTrue(users['users'])

        deleted, _ = self.call(
            'DELETE', '/openapi/v1/messages/{message_id}/',
            f'/openapi/v1/messages/{message_id}/',
            status=200, token=bot_key,
        )
        self.assertTrue(deleted['deleted'])

        self.call(
            'DELETE', '/api/v1/me/bots/{bot_id}/',
            f'/api/v1/me/bots/{bot_id}/',
            status=200, token=token_a,
        )

    def test_10_no_html_in_api_responses(self):
        """Ни один ответ нового API не должен содержать HTML-разметку."""
        token_a = self.tokens['a']
        for path in ('/api/v1/me/', '/api/v1/conversations/',
                     '/api/v1/groups/', '/api/v1/channels/'):
            resp = self.http.request('GET', path, token=token_a)
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.content_type, 'application/json')
            body = resp.text()
            self.assertNotIn('data.html', body)
            self.assertNotIn('payload.html', body)


if __name__ == '__main__':
    unittest.main()
