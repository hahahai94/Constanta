"""Чёрный ящик-тесты WebSocket-контракта Constanta ``/ws/v1/`` по ``WS_URL``.

Запуск (серверы Django/Go уже работают, Redis доступен для resume):

    BASE_URL=http://127.0.0.1:8012 WS_URL=ws://127.0.0.1:8081/ws/v1/ \
        uv run python -m unittest api.tests.contract.test_ws_contract -v

Тесты запускаются только при явно заданных ``WS_URL`` и ``BASE_URL``:
без них модуль пропускается, чтобы случайно не трогать рабочий сервер.
Учётные записи A/B/C и пароль — как в ``test_contract.py`` (``CONTRACT_USER_A``,
``CONTRACT_USER_B``, ``CONTRACT_USER_C``, ``CONTRACT_PASSWORD``; токены
устройств можно передать через ``CONTRACT_TOKEN_A/B/C``).

Cookie-аутентификация (необязательный тест): ``CONTRACT_SESSION_COOKIE`` —
значение ``sessionid`` Django-сессии (или строка ``sessionid=...``); можно
дополнительно задать ``CONTRACT_SESSION_USER_ID`` для проверки владельца.

Один и тот же набор должен проходить против Django-источника событий и
Go-сервиса ``/ws/v1/``: HTTP-запросы идут на ``BASE_URL``, WebSocket — на
``WS_URL``; все кадры/коды закрытия проверяются по ``api/contracts/ws.md``.
"""

import json
import os
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from api.tests.contract.schema import Contract
from api.tests.contract.test_contract import (
    PASSWORD,
    USER_A,
    USER_B,
    USER_C,
    HttpClient,
    _ensure_users,
)

_UNSET = object()


def normalize_ws_url(raw):
    """Нормализует WS_URL: пустой путь/корень → ``/ws/v1/``."""
    raw = (raw or '').strip()
    if not raw:
        return ''
    parts = urllib.parse.urlsplit(raw)
    path = parts.path
    if path in ('', '/'):
        path = '/ws/v1/'
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, path, parts.query, ''))


WS_URL = normalize_ws_url(os.environ.get('WS_URL', ''))
BASE_URL = os.environ.get('BASE_URL', '').rstrip('/')
TIMEOUT = float(os.environ.get('CONTRACT_TIMEOUT', '8'))


def http_raw(method, url, *, headers=None, body=None):
    """HTTP-запрос без исключений на 4xx/5xx; возвращает (status, headers, body)."""
    if url.startswith('ws://'):
        url = 'http://' + url[len('ws://'):]
    elif url.startswith('wss://'):
        url = 'https://' + url[len('wss://'):]
    req = urllib.request.Request(
        url, data=body, method=method.upper(), headers=dict(headers or {}),
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        try:
            return (
                exc.code,
                {k.lower(): v for k, v in exc.headers.items()},
                exc.read(),
            )
        finally:
            exc.close()


def _header(headers, name):
    for key, value in (headers.items() if hasattr(headers, 'items') else headers):
        if key.lower() == name.lower():
            return value
    return None


def _safe_close(conn):
    try:
        conn.close()
    except Exception:
        pass


def _assert_utc_iso(test, raw, label='ts'):
    test.assertIsInstance(raw, str, f'{label}: {raw!r}')
    test.assertTrue(raw.endswith('Z'), f'{label} должен быть в UTC с Z: {raw!r}')
    parsed = datetime.fromisoformat(raw[:-1] + '+00:00')
    test.assertEqual(parsed.utcoffset(), timedelta(0), f'{label}: {raw!r}')
    return parsed


@unittest.skipUnless(
    os.environ.get('WS_URL') and os.environ.get('BASE_URL'),
    'WS-контрактные тесты запускаются только с явно заданными WS_URL и BASE_URL',
)
class WSContractTestCase(unittest.TestCase):
    maxDiff = None

    # --- bootstrap --------------------------------------------------------
    @classmethod
    def setUpClass(cls):
        cls.contract = Contract()
        cls.http = HttpClient(BASE_URL)
        cls.tokens = {}
        for key, env_name in (
            ('a', 'CONTRACT_TOKEN_A'),
            ('b', 'CONTRACT_TOKEN_B'),
            ('c', 'CONTRACT_TOKEN_C'),
        ):
            value = os.environ.get(env_name)
            if value:
                cls.tokens[key] = value
        if len(cls.tokens) < 3:
            if not cls.tokens:
                _ensure_users()
            for key, username in (('a', USER_A), ('b', USER_B), ('c', USER_C)):
                if key in cls.tokens:
                    continue
                cls.tokens[key] = cls._login(username, PASSWORD)['token']
        cls.users = {}
        for key in ('a', 'b', 'c'):
            resp = cls.http.request('GET', '/api/v1/me/', token=cls.tokens[key])
            if resp.status != 200:
                raise AssertionError(
                    f'GET /api/v1/me/ для пользователя {key}: '
                    f'{resp.status} {resp.text()}')
            cls.users[key] = resp.json()['user']

    @classmethod
    def _login(cls, username, password):
        resp = cls.http.request(
            'POST', '/api/v1/auth/login/',
            json_body={'username': username, 'password': password},
        )
        if resp.status != 200:
            raise AssertionError(
                f'login {username!r} failed: {resp.status} {resp.text()}')
        data = resp.json()
        cls.contract.validate('POST', '/api/v1/auth/login/', 200, data)
        return data

    # --- WebSocket helpers ------------------------------------------------
    def _connect(self, *, token=None, headers=None, subprotocols=None,
                 origin=None):
        hdrs = dict(headers or {})
        if token is not None:
            hdrs['Authorization'] = f'Bearer {token}'
        conn = connect(
            WS_URL,
            additional_headers=hdrs or None,
            subprotocols=subprotocols,
            origin=origin,
            proxy=None,
            ping_interval=None,
            open_timeout=TIMEOUT,
            close_timeout=2,
            max_size=None,
            legacy=True,
        )
        self.addCleanup(_safe_close, conn)
        return conn

    def _handshake_error(self, expected_status, expected_code, *,
                         token=None, headers=None, subprotocols=None,
                         origin=None):
        hdrs = dict(headers or {})
        if token is not None:
            hdrs['Authorization'] = f'Bearer {token}'
        with self.assertRaises(InvalidStatus) as ctx:
            connect(
                WS_URL,
                additional_headers=hdrs or None,
                subprotocols=subprotocols,
                origin=origin,
                proxy=None,
                ping_interval=None,
                open_timeout=TIMEOUT,
                close_timeout=2,
            )
        resp = ctx.exception.response
        body = bytes(resp.body)
        self.assertEqual(
            resp.status_code, expected_status,
            f'handshake status: body={body!r}')
        ctype = (_header(resp.headers, 'Content-Type') or '')
        self.assertEqual(
            ctype.split(';')[0].strip().lower(), 'application/json',
            f'handshake Content-Type: {ctype!r}')
        payload = json.loads(body.decode('utf-8'))
        self.contract.validate_named('ErrorResponse', payload)
        self.assertEqual(payload['error']['code'], expected_code, payload)
        return resp

    def _send(self, conn, payload):
        conn.send(json.dumps(payload, ensure_ascii=False))

    def _recv_raw(self, conn, timeout=TIMEOUT):
        try:
            raw = conn.recv(timeout=timeout)
        except TimeoutError:
            self.fail(f'таймаут ожидания кадра WebSocket ({timeout}s)')
        self.assertIsInstance(raw, str, f'ожидался текстовый кадр: {raw!r}')
        return raw

    def _recv_json(self, conn, timeout=TIMEOUT):
        return json.loads(self._recv_raw(conn, timeout))

    def _validate_envelope(self, frame):
        self.assertIsInstance(frame, dict, frame)
        self.assertEqual(
            set(frame), {'event_id', 'type', 'ts', 'data'},
            f'конверт события: {frame!r}')
        self.assertIsInstance(frame['event_id'], str)
        self.assertTrue(frame['event_id'], frame)
        self.assertIsInstance(frame['type'], str)
        self.assertTrue(frame['type'], frame)
        _assert_utc_iso(self, frame['ts'], 'ts')
        self.assertIsInstance(frame['data'], dict, frame)

    def _recv_event(self, conn, timeout=TIMEOUT):
        frame = self._recv_json(conn, timeout)
        self._validate_envelope(frame)
        return frame

    def _assert_error(self, frame, code, request_id=_UNSET):
        self.assertEqual(frame.get('type'), 'error', frame)
        self.assertTrue(
            frame['event_id'].startswith('error:'), frame)
        data = frame['data']
        self.assertEqual(data.get('code'), code, frame)
        self.assertIsInstance(data.get('message'), str, frame)
        self.assertTrue(data['message'], frame)
        self.assertIsInstance(data.get('details'), dict, frame)
        if request_id is not _UNSET:
            self.assertEqual(data.get('request_id'), request_id, frame)
        return data

    def _recv_error(self, conn, code, request_id=_UNSET, timeout=TIMEOUT):
        frame = self._recv_event(conn, timeout)
        return self._assert_error(frame, code, request_id=request_id)

    def _assert_ack(self, frame, command, request_id, ok=_UNSET):
        self.assertEqual(frame.get('type'), 'ack', frame)
        if request_id:
            self.assertEqual(frame['event_id'], f'ack:{request_id}', frame)
        else:
            self.assertTrue(frame['event_id'].startswith('ack:'), frame)
        data = frame['data']
        self.assertEqual(data.get('command'), command, frame)
        if request_id:
            self.assertEqual(data.get('request_id'), request_id, frame)
        self.assertIsInstance(data.get('ok'), bool, frame)
        if ok is not _UNSET:
            self.assertEqual(data['ok'], ok, frame)
        return data

    def _open_session(self, token=None, **kwargs):
        conn = self._connect(token=token, **kwargs)
        ready = self._recv_event(conn)
        self.assertEqual(ready['type'], 'session.ready', ready)
        self.assertTrue(ready['event_id'].startswith('session:'), ready)
        data = ready['data']
        self.assertEqual(
            set(data),
            {'user_id', 'is_bot', 'connection_id', 'heartbeat_seconds',
             'max_subscriptions'},
            ready,
        )
        self.assertIsInstance(data['user_id'], int)
        self.assertIsInstance(data['is_bot'], bool)
        uuid.UUID(data['connection_id'])
        self.assertIsInstance(data['heartbeat_seconds'], int)
        self.assertGreater(data['heartbeat_seconds'], 0)
        self.assertIsInstance(data['max_subscriptions'], int)
        self.assertGreater(data['max_subscriptions'], 0)
        return conn, ready

    def _subscribe(self, conn, keys, request_id, *, after=None,
                   after_event_id=None, timeout=TIMEOUT):
        cmd = {
            'type': 'subscribe',
            'conversation_keys': list(keys),
            'request_id': request_id,
        }
        if after is not None:
            cmd['after'] = after
        if after_event_id is not None:
            cmd['after_event_id'] = after_event_id
        self._send(conn, cmd)
        frame = self._recv_event(conn, timeout)
        data = self._assert_ack(frame, 'subscribe', request_id)
        self.assertIsInstance(data.get('subscriptions'), list, frame)
        return data

    def _collect_events(self, conn, count, timeout=TIMEOUT):
        events = []
        deadline = time.monotonic() + timeout
        for _ in range(count):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(
                    f'таймаут: получено {len(events)} из {count} событий: '
                    f'{events!r}')
            events.append(self._recv_event(conn, remaining))
        return events

    def _expect_quiet(self, conn, timeout=0.4, label=''):
        try:
            raw = conn.recv(timeout=timeout)
        except TimeoutError:
            return
        except ConnectionClosed as exc:
            self.fail(f'{label}: неожиданное закрытие соединения: {exc}')
        self.fail(f'{label}: неожиданный кадр: {raw!r}')

    def _expect_close(self, conn, code, timeout=TIMEOUT):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(f'ожидалось закрытие {code}, кадры не закончились')
            try:
                raw = conn.recv(timeout=remaining)
            except TimeoutError:
                self.fail(
                    f'ожидалось закрытие {code}, сокет не закрылся за {timeout}s')
            except ConnectionClosed as exc:
                self.assertIsNotNone(
                    exc.rcvd, f'закрытие без close-кадра: {exc}')
                self.assertEqual(
                    exc.rcvd.code, code,
                    f'код закрытия {exc.rcvd.code} '
                    f'(reason={exc.rcvd.reason!r}), ожидался {code}')
                return exc.rcvd
            # Прочие кадры перед закрытием (например, error) пропускаем.
            _ = raw

    # --- HTTP helpers -----------------------------------------------------
    def _api(self, method, path, token, *, json_body=None, query=None):
        return self.http.request(
            method, path, token=token, json_body=json_body, query=query,
        )

    def _api_ok(self, method, path, token, *, status, json_body=None,
                query=None):
        resp = self._api(method, path, token, json_body=json_body, query=query)
        self.assertEqual(
            resp.status, status,
            f'{method} {path}: {resp.status} {resp.text()}')
        self.assertEqual(
            resp.content_type, 'application/json',
            f'{method} {path}: ответ не JSON')
        return resp.json()

    def _cleanup_delete(self, path):
        try:
            self.http.request('DELETE', path, token=self.tokens['a'])
        except Exception:
            pass

    def _create_group(self, owner='a', *, members=(), name=None):
        suffix = uuid.uuid4().hex[:8]
        created = self._api_ok(
            'POST', '/api/v1/groups/', self.tokens[owner], status=201,
            json_body={'name': name or f'WS Group {suffix}'},
        )
        gid = created['group']['id']
        self.addCleanup(self._cleanup_delete, f'/api/v1/groups/{gid}/')
        for member in members:
            self._api_ok(
                'POST', f'/api/v1/groups/{gid}/members/add/',
                self.tokens[owner], status=201,
                json_body={'user_id': self.users[member]['id']},
            )
        return gid

    def _create_channel(self, owner='a', *, is_private=False):
        suffix = uuid.uuid4().hex[:8]
        created = self._api_ok(
            'POST', '/api/v1/channels/', self.tokens[owner], status=201,
            json_body={
                'name': f'WS Channel {suffix}',
                'is_private': bool(is_private),
            },
        )
        cid = created['channel']['id']
        self.addCleanup(self._cleanup_delete, f'/api/v1/channels/{cid}/')
        return cid

    def _create_bot(self, owner='a'):
        suffix = uuid.uuid4().hex[:8]
        created = self._api_ok(
            'POST', '/api/v1/me/bots/', self.tokens[owner], status=201,
            json_body={'username': f'ws_bot_{suffix}'},
        )
        self.addCleanup(
            self._cleanup_delete, f"/api/v1/me/bots/{created['bot']['id']}/")
        return created

    def _send_message(self, sender, conversation_key, content, **extra):
        body = {'conversation_key': conversation_key, 'content': content}
        body.update(extra)
        return self._api_ok(
            'POST', '/api/v1/messages/', self.tokens[sender], status=201,
            json_body=body,
        )

    # --- tests ------------------------------------------------------------
    def test_01_handshake_auth_errors(self):
        token_a = self.tokens['a']

        # GET без апгрейда и без токена → 401 JSON.
        status, headers, body = http_raw('GET', WS_URL)
        self.assertEqual(status, 401)
        self.assertEqual(
            headers.get('content-type', '').split(';')[0].strip().lower(),
            'application/json')
        self.assertEqual(headers.get('www-authenticate'), 'Bearer')
        payload = json.loads(body.decode('utf-8'))
        self.contract.validate_named('ErrorResponse', payload)
        self.assertEqual(payload['error']['code'], 'unauthorized')

        # GET с валидным токеном, но без WebSocket-заголовков → 426 JSON.
        status, headers, body = http_raw(
            'GET', WS_URL, headers={'Authorization': f'Bearer {token_a}'})
        self.assertEqual(status, 426)
        self.assertEqual(
            headers.get('content-type', '').split(';')[0].strip().lower(),
            'application/json')
        payload = json.loads(body.decode('utf-8'))
        self.contract.validate_named('ErrorResponse', payload)
        self.assertEqual(payload['error']['code'], 'upgrade_required')

        # Неподдерживаемый метод → 405 JSON.
        status, headers, body = http_raw(
            'POST', WS_URL,
            headers={
                'Authorization': f'Bearer {token_a}',
                'Content-Type': 'application/json',
            },
            body=b'{}',
        )
        self.assertEqual(status, 405)
        self.assertEqual(
            headers.get('content-type', '').split(';')[0].strip().lower(),
            'application/json')
        payload = json.loads(body.decode('utf-8'))
        self.contract.validate_named('ErrorResponse', payload)
        self.assertEqual(payload['error']['code'], 'method_not_allowed')

        # Отказ апгрейда до установления соединения → HTTP 401 JSON.
        resp = self._handshake_error(401, 'unauthorized')
        self.assertEqual(_header(resp.headers, 'WWW-Authenticate'), 'Bearer')
        resp = self._handshake_error(401, 'invalid_token',
                                     token='ctd_not-a-real-token')
        self.assertEqual(_header(resp.headers, 'WWW-Authenticate'), 'Bearer')
        self._handshake_error(401, 'invalid_token', token='garbage-token')
        self._handshake_error(401, 'unauthorized',
                              subprotocols=['constanta.v1'])
        self._handshake_error(
            401, 'invalid_token',
            subprotocols=['constanta.v1', 'bearer.ctd_bad'],
        )

        # Авторизация через субпротокол constanta.v1 + bearer.<token>.
        conn = self._connect(
            subprotocols=['constanta.v1', f'bearer.{token_a}'])
        self.assertEqual(conn.subprotocol, 'constanta.v1')
        ready = self._recv_event(conn)
        self.assertEqual(ready['type'], 'session.ready', ready)
        self.assertEqual(ready['data']['user_id'], self.users['a']['id'])
        self.assertFalse(ready['data']['is_bot'])

    def test_02_session_ready_and_command_errors(self):
        conn, ready = self._open_session(token=self.tokens['a'])
        data = ready['data']
        self.assertEqual(data['user_id'], self.users['a']['id'])
        self.assertFalse(data['is_bot'])
        self.assertEqual(data['heartbeat_seconds'], 25)
        self.assertEqual(data['max_subscriptions'], 50)

        # ping → pong без конверта; request_id не меняет ответ.
        self._send(conn, {'type': 'ping'})
        self.assertEqual(self._recv_json(conn), {'type': 'pong'})
        self._send(conn, {'type': 'ping', 'request_id': 'ping-1'})
        self.assertEqual(self._recv_json(conn), {'type': 'pong'})

        # Некорректный JSON → error invalid_json, сокет остаётся открытым.
        for bad in ('{bad', '[]', 'null', '"str"'):
            conn.send(bad)
            self._assert_error(
                self._recv_event(conn), 'invalid_json', request_id=None)

        # Неизвестные/некорректные команды.
        self._send(conn, {})
        self._assert_error(
            self._recv_event(conn), 'invalid_command', request_id=None)
        self._send(conn, {'type': 5, 'request_id': 'x'})
        self._assert_error(
            self._recv_event(conn), 'invalid_command', request_id=None)
        self._send(conn, {'type': '   '})
        self._assert_error(
            self._recv_event(conn), 'invalid_command', request_id=None)
        self._send(conn, {'type': 'bogus', 'request_id': 'req-bogus'})
        self._assert_error(
            self._recv_event(conn), 'invalid_command',
            request_id='req-bogus')
        self._send(conn, {'type': 'ping', 'request_id': 12})
        self._assert_error(
            self._recv_event(conn), 'invalid_command', request_id=None)
        self._send(conn, {'type': 'ping', 'request_id': 'x' * 65})
        self._assert_error(
            self._recv_event(conn), 'invalid_command', request_id=None)

        # subscribe: пустые/нестроковые ключи, курсоры.
        direct_b = f"direct:{self.users['b']['id']}"
        for request_id, cmd in (
            ('s-empty', {'type': 'subscribe', 'conversation_keys': []}),
            ('s-miss', {'type': 'subscribe'}),
            ('s-type', {'type': 'subscribe',
                        'conversation_keys': direct_b}),
            ('s-after-num', {'type': 'subscribe',
                             'conversation_keys': [direct_b],
                             'after': 42}),
            ('s-eid', {'type': 'subscribe',
                       'conversation_keys': [direct_b],
                       'after_event_id': 7}),
        ):
            self._send(conn, {'request_id': request_id, **cmd})
            self._recv_error(conn, 'invalid_command', request_id=request_id)
        self._send(conn, {
            'type': 'subscribe', 'request_id': 's-after',
            'conversation_keys': [direct_b], 'after': 'garbage',
        })
        self._recv_error(conn, 'invalid_cursor', request_id='s-after')
        # Сброс окна rate-limit (20 команд/с): дальше ещё 11 команд.
        time.sleep(1.05)

        # unsubscribe.
        self._send(conn, {'type': 'unsubscribe', 'request_id': 'u-empty'})
        self._recv_error(conn, 'invalid_command', request_id='u-empty')
        self._send(conn, {
            'type': 'unsubscribe', 'request_id': 'u-empty2',
            'conversation_keys': [],
        })
        self._recv_error(conn, 'invalid_command', request_id='u-empty2')

        # read.
        self._send(conn, {'type': 'read', 'request_id': 'r-nokey'})
        self._recv_error(conn, 'invalid_command', request_id='r-nokey')
        self._send(conn, {
            'type': 'read', 'request_id': 'r-badcur',
            'conversation_key': direct_b, 'cursor': 'garbage',
        })
        self._recv_error(conn, 'invalid_cursor', request_id='r-badcur')
        self._send(conn, {
            'type': 'read', 'request_id': 'r-badkey',
            'conversation_key': 'bogus:1',
        })
        err = self._recv_error(
            conn, 'invalid_conversation_key', request_id='r-badkey')
        self.assertEqual(err['details'].get('conversation_key'), 'bogus:1')
        self._send(conn, {
            'type': 'read', 'request_id': 'r-miss',
            'conversation_key': 'direct:999999',
        })
        err = self._recv_error(conn, 'not_found', request_id='r-miss')
        self.assertEqual(err['details'].get('conversation_key'),
                         'direct:999999')

        # typing.
        self._send(conn, {'type': 'typing', 'request_id': 't-nokey'})
        self._recv_error(conn, 'invalid_command', request_id='t-nokey')
        self._send(conn, {
            'type': 'typing', 'request_id': 't-badactive',
            'conversation_key': direct_b, 'active': 'yes',
        })
        self._recv_error(conn, 'invalid_command', request_id='t-badactive')
        self._send(conn, {
            'type': 'typing', 'request_id': 't-badkey',
            'conversation_key': 'bogus:1', 'active': True,
        })
        self._recv_error(
            conn, 'invalid_conversation_key', request_id='t-badkey')
        self._send(conn, {
            'type': 'typing', 'request_id': 't-miss',
            'conversation_key': 'direct:999999', 'active': True,
        })
        self._recv_error(conn, 'not_found', request_id='t-miss')

        # После всех ошибок соединение по-прежнему работоспособно.
        self._send(conn, {'type': 'ping'})
        self.assertEqual(self._recv_json(conn), {'type': 'pong'})

    def test_03_subscribe_acl_partial_and_unsubscribe(self):
        token_a = self.tokens['a']
        token_b = self.tokens['b']
        token_c = self.tokens['c']
        gid = self._create_group('a', members=('b',))
        private_cid = self._create_channel('a', is_private=True)
        public_cid = self._create_channel('a', is_private=False)
        key_direct_b = f"direct:{self.users['b']['id']}"
        key_group = f'group:{gid}'
        key_private = f'channel:{private_cid}'
        key_public = f'channel:{public_cid}'

        conn, _ = self._open_session(token=token_a)
        keys = [
            key_direct_b, key_group, key_private, key_public,
            'direct:999999',
            'group:not-a-uuid',
            'secret:1',
            'group:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
            'channel:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
        ]
        data = self._subscribe(conn, keys, 'sub-1')
        self.assertFalse(data['ok'], data)
        results = data['subscriptions']
        self.assertEqual(len(results), len(keys))
        want_err = {
            'direct:999999': 'not_found',
            'group:not-a-uuid': 'invalid_conversation_key',
            'secret:1': 'invalid_conversation_key',
            'group:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa': 'not_found',
            'channel:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa': 'not_found',
        }
        ok_keys = set()
        err_map = {}
        for item in results:
            self.assertIsInstance(item, dict, item)
            key = item.get('conversation_key')
            self.assertIsInstance(key, str, item)
            self.assertIn('ok', item, item)
            if item['ok']:
                ok_keys.add(key)
                self.assertIsInstance(item.get('cursor'), str, item)
                self.assertEqual(item.get('replayed'), 0, item)
                self.assertIs(item.get('resync_required'), False, item)
                self.assertNotIn('error', item, item)
            else:
                err = item.get('error')
                self.assertIsInstance(err, dict, item)
                self.assertIsInstance(err.get('message'), str, item)
                self.assertTrue(err['message'], item)
                err_map[key] = err.get('code')
        self.assertEqual(ok_keys,
                         {key_direct_b, key_group, key_private, key_public})
        self.assertEqual(err_map, want_err)

        # Канонизация ключа (регистр/пробелы) и повторная подписка.
        data = self._subscribe(
            conn, [' GROUP:' + gid.upper() + ' '], 'sub-norm')
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertEqual(item['conversation_key'], key_group)

        # Чужая подписка: C не участник группы и приватного канала,
        # но публичный канал доступен любому пользователю.
        conn_c, _ = self._open_session(token=token_c)
        data = self._subscribe(
            conn_c, [key_group, key_private, key_public], 'sub-c')
        self.assertFalse(data['ok'], data)
        by_key = {
            item['conversation_key']: item
            for item in data['subscriptions']
        }
        self.assertEqual(len(by_key), 3)
        self.assertFalse(by_key[key_group]['ok'])
        self.assertEqual(by_key[key_group]['error']['code'], 'forbidden')
        self.assertFalse(by_key[key_private]['ok'])
        self.assertEqual(by_key[key_private]['error']['code'], 'forbidden')
        self.assertTrue(by_key[key_public]['ok'], by_key[key_public])

        # Отписка: невалидные и неподписанные ключи игнорируются.
        cmd = {
            'type': 'unsubscribe', 'request_id': 'unsub-1',
            'conversation_keys': [
                key_direct_b, key_group, 'bogus:1',
                f"direct:{self.users['c']['id']}",
            ],
        }
        self._send(conn, cmd)
        data = self._assert_ack(
            self._recv_event(conn), 'unsubscribe', 'unsub-1', ok=True)
        self.assertEqual(data.get('unsubscribed'),
                         [key_direct_b, key_group], data)
        self._send(conn, {
            'type': 'unsubscribe', 'request_id': 'unsub-2',
            'conversation_keys': [key_direct_b, key_group],
        })
        data = self._assert_ack(
            self._recv_event(conn), 'unsubscribe', 'unsub-2', ok=True)
        self.assertEqual(data.get('unsubscribed'), [], data)

        # После отписки события direct-чата больше не приходят, хотя
        # подписка на другие чаты (каналы) сохранена.
        self._send_message('a', key_direct_b, 'after unsub')
        self._expect_quiet(conn, label='A после отписки от direct')

    def test_04_message_events_direct_and_delete(self):
        a_id = self.users['a']['id']
        b_id = self.users['b']['id']
        key_a_to_b = f'direct:{b_id}'
        key_b_to_a = f'direct:{a_id}'
        conn_a, _ = self._open_session(token=self.tokens['a'])
        conn_b, _ = self._open_session(token=self.tokens['b'])
        self.assertTrue(self._subscribe(
            conn_a, [key_a_to_b], 'a-sub')['subscriptions'][0]['ok'])
        self.assertTrue(self._subscribe(
            conn_b, [key_b_to_a], 'b-sub')['subscriptions'][0]['ok'])

        content = 'ws hello ' + uuid.uuid4().hex[:8]
        sent = self._send_message('a', key_a_to_b, content)
        mid = sent['message_id']
        cursor = sent['cursor']
        self.assertEqual(sent['conversation_key'], key_a_to_b)
        self.assertEqual(sent['event_id'], f'msg:{mid}:created')
        self.assertEqual(sent['message']['content'], content)

        # B: notification.created + message.created (порядок не важен).
        events_b = self._collect_events(conn_b, 2)
        by_type = {}
        for ev in events_b:
            self.assertNotIn(ev['type'], by_type, events_b)
            by_type[ev['type']] = ev
        self.assertEqual(set(by_type),
                         {'message.created', 'notification.created'})

        ev = by_type['message.created']
        self.assertEqual(ev['event_id'], f'msg:{mid}:created')
        data = ev['data']
        self.assertEqual(data['conversation_key'], key_b_to_a)
        self.assertEqual(data['message_id'], mid)
        self.assertEqual(data['cursor'], cursor)
        self.assertEqual(data['preview'], content)
        self.assertEqual(data['peer_id'], a_id)
        self.assertEqual(data['sender_id'], a_id)
        self.contract.validate_named('Message', data['message'])
        msg = data['message']
        self.assertEqual(msg['id'], mid)
        self.assertEqual(msg['kind'], 'direct')
        self.assertEqual(msg['content'], content)
        self.assertEqual(msg['cursor'], cursor)
        self.assertIs(msg['is_own'], False)
        self.assertEqual(msg['sender']['id'], a_id)

        ev_note = by_type['notification.created']
        note = ev_note['data']
        expected_data = {
            'id', 'event_id', 'type', 'conversation_key', 'title', 'message',
            'url', 'icon', 'count', 'unread_count', 'updated_at',
        }
        self.assertEqual(set(note), expected_data, note)
        self.assertEqual(note['id'], str(note['id']))
        self.assertEqual(note['type'], 'message')
        self.assertEqual(note['conversation_key'], key_b_to_a)
        self.assertEqual(ev_note['event_id'],
                         f"notification:{note['id']}:{note['updated_at']}")
        self.assertEqual(note['event_id'],
                         ev_note['event_id'].split(':', 1)[1])
        self.assertIsInstance(note['count'], int)
        self.assertIsInstance(note['unread_count'], int)
        self.assertGreaterEqual(note['unread_count'], 1)
        self.assertIsInstance(note['title'], str)
        self.assertTrue(note['title'])
        self.assertIn(content, note['message'])
        _assert_utc_iso(self, note['updated_at'], 'updated_at')

        # A: собственное сообщение, is_own=True, peer_id=B.
        ev_a = self._recv_event(conn_a)
        self.assertEqual(ev_a['type'], 'message.created', ev_a)
        self.assertEqual(ev_a['event_id'], f'msg:{mid}:created')
        data_a = ev_a['data']
        self.assertEqual(data_a['conversation_key'], key_a_to_b)
        self.assertEqual(data_a['peer_id'], b_id)
        self.assertEqual(data_a['cursor'], cursor)
        self.contract.validate_named('Message', data_a['message'])
        self.assertIs(data_a['message']['is_own'], True)
        self.assertEqual(data_a['message']['sender']['id'], a_id)

        # Чужое сообщение удалить нельзя; отправитель удаляет — событие
        # message.deleted приходит обоим подписчикам.
        resp = self._api('DELETE', f'/api/v1/messages/{mid}/',
                         self.tokens['b'])
        self.assertEqual(resp.status, 403, resp.text())

        deleted = self._api_ok(
            'DELETE', f'/api/v1/messages/{mid}/', self.tokens['a'],
            status=200)
        self.assertTrue(deleted['deleted'])
        self.assertEqual(deleted['event_id'], f'msg:{mid}:deleted')

        for conn, own_key in ((conn_a, key_a_to_b), (conn_b, key_b_to_a)):
            ev = self._recv_event(conn)
            self.assertEqual(ev['type'], 'message.deleted', ev)
            self.assertEqual(ev['event_id'], f'msg:{mid}:deleted')
            self.assertEqual(
                ev['data'],
                {'conversation_key': own_key, 'message_id': mid},
                ev,
            )
            self._expect_quiet(conn, label=f'message.deleted {own_key}')

    def test_05_public_channel_broadcast_and_delete(self):
        a_id = self.users['a']['id']
        cid = self._create_channel('a', is_private=False)
        key = f'channel:{cid}'
        conn_a, _ = self._open_session(
            token=self.tokens['a'],
        )
        self.assertTrue(self._subscribe(
            conn_a, [key], 'a-chan')['subscriptions'][0]['ok'])
        conn_b, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(conn_b, [key], 'b-chan')
        self.assertTrue(data['subscriptions'][0]['ok'], data)

        content = 'channel post ' + uuid.uuid4().hex[:8]
        post = self._api_ok(
            'POST', f'/api/v1/channels/{cid}/posts/', self.tokens['a'],
            status=201, json_body={'content': content},
        )
        mid = post['message_id']
        cursor = post['cursor']
        self.assertEqual(post['conversation_key'], key)
        self.assertEqual(post['event_id'], f'msg:{mid}:created')

        # B не участник канала, но подписан на публичный канал → broadcast.
        ev_b = self._recv_event(conn_b)
        self.assertEqual(ev_b['type'], 'message.created', ev_b)
        self.assertEqual(ev_b['event_id'], f'msg:{mid}:created')
        data_b = ev_b['data']
        self.assertEqual(data_b['conversation_key'], key)
        self.assertEqual(data_b['message_id'], mid)
        self.assertEqual(data_b['cursor'], cursor)
        self.assertEqual(data_b['preview'], content)
        self.assertIsNone(data_b['peer_id'])
        self.assertEqual(data_b['sender_id'], a_id)
        self.contract.validate_named('Message', data_b['message'])
        self.assertEqual(data_b['message']['kind'], 'channel')
        self.assertIs(data_b['message']['is_own'], False)

        # A — участник и автор: получает только адресное событие,
        # broadcast его исключает (ровно один кадр, без дубля).
        ev_a = self._recv_event(conn_a)
        self.assertEqual(ev_a['type'], 'message.created', ev_a)
        self.assertEqual(ev_a['event_id'], f'msg:{mid}:created')
        self.assertEqual(ev_a['data']['conversation_key'], key)
        self.assertIs(ev_a['data']['message']['is_own'], True)
        self._expect_quiet(conn_a, label='A после поста в канал')

        # Удаление поста тоже broadcast-ится подписчику-не-участнику.
        deleted = self._api_ok(
            'DELETE', f'/api/v1/messages/{mid}/', self.tokens['a'],
            status=200)
        self.assertEqual(deleted['event_id'], f'msg:{mid}:deleted')
        for conn, label in ((conn_a, 'A delete'), (conn_b, 'B delete')):
            ev = self._recv_event(conn)
            self.assertEqual(ev['type'], 'message.deleted', ev)
            self.assertEqual(ev['event_id'], f'msg:{mid}:deleted')
            self.assertEqual(
                ev['data'],
                {'conversation_key': key, 'message_id': mid},
                ev,
            )
            self._expect_quiet(conn, label=label)
        self.assertEqual(self.users['a']['id'], a_id)

    def test_06_typing_read_and_broadcast_to_own_sockets(self):
        a_id = self.users['a']['id']
        b_id = self.users['b']['id']
        key_a = f'direct:{b_id}'
        key_b = f'direct:{a_id}'
        # Сообщение до открытия сокетов, чтобы в чате был курсор.
        self._send_message('a', key_a, 'prefill ' + uuid.uuid4().hex[:6])

        conn_a, _ = self._open_session(token=self.tokens['a'])
        conn_a2, _ = self._open_session(token=self.tokens['a'])
        conn_b, _ = self._open_session(token=self.tokens['b'])
        self.assertTrue(self._subscribe(
            conn_a, [key_a], 'a-sub')['subscriptions'][0]['ok'])
        self.assertTrue(self._subscribe(
            conn_b, [key_b], 'b-sub')['subscriptions'][0]['ok'])

        # typing active=1: ack инициатору, событие собеседнику.
        self._send(conn_a, {
            'type': 'typing', 'conversation_key': key_a, 'active': True,
            'request_id': 't1',
        })
        ack = self._recv_event(conn_a)
        data = self._assert_ack(ack, 'typing', 't1', ok=True)
        self.assertIsNot(data.get('throttled'), True, ack)
        ev = self._recv_event(conn_b)
        self.assertEqual(ev['type'], 'typing', ev)
        self.assertTrue(ev['event_id'].startswith('typing:'), ev)
        data = ev['data']
        self.assertEqual(data, {
            'conversation_key': key_b,
            'user_id': a_id,
            'display_name': self.users['a']['display_name'],
            'active': True,
        })
        # Свой второй сокет и инициатор событие не получают.
        self._expect_quiet(conn_a, label='A typing self')
        self._expect_quiet(conn_a2, label='A2 typing peer')

        # Повторный активный typing в пределах секунды троттлится.
        self._send(conn_a, {
            'type': 'typing', 'conversation_key': key_a, 'active': True,
            'request_id': 't2',
        })
        ack = self._recv_event(conn_a)
        data = self._assert_ack(ack, 'typing', 't2', ok=True)
        self.assertIs(data.get('throttled'), True, ack)
        self._expect_quiet(conn_b, label='B throttled typing')

        # Через секунду снова доставляется.
        time.sleep(1.05)
        self._send(conn_a, {
            'type': 'typing', 'conversation_key': key_a, 'active': True,
            'request_id': 't3',
        })
        ack = self._recv_event(conn_a)
        data = self._assert_ack(ack, 'typing', 't3', ok=True)
        self.assertIsNot(data.get('throttled'), True, ack)
        ev = self._recv_event(conn_b)
        self.assertEqual(ev['type'], 'typing', ev)
        self.assertIs(ev['data']['active'], True)

        # active=false не троттлится.
        self._send(conn_a, {
            'type': 'typing', 'conversation_key': key_a, 'active': False,
            'request_id': 't4',
        })
        ack = self._recv_event(conn_a)
        self._assert_ack(ack, 'typing', 't4', ok=True)
        self._expect_quiet(conn_a, timeout=0.2, label='A typing false self')
        ev = self._recv_event(conn_b)
        self.assertEqual(ev['type'], 'typing', ev)
        self.assertIs(ev['data']['active'], False)

        # typing в канале запрещён.
        cid = self._create_channel('a', is_private=False)
        self._send(conn_a, {
            'type': 'typing', 'conversation_key': f'channel:{cid}',
            'active': True, 'request_id': 't-channel',
        })
        err = self._recv_error(
            conn_a, 'forbidden', request_id='t-channel')
        self.assertEqual(err['details'].get('conversation_key'),
                         f'channel:{cid}')

        # read: ack инициатору + событие read на все сокеты пользователя.
        self._send(conn_a, {
            'type': 'read', 'conversation_key': key_a, 'request_id': 'r1',
        })
        ack = self._recv_event(conn_a)
        data = self._assert_ack(ack, 'read', 'r1', ok=True)
        self.assertEqual(data.get('conversation_key'), key_a)
        read_cursor = data.get('cursor')
        self.assertIsInstance(read_cursor, str)
        self.assertTrue(read_cursor)
        self.assertIn('|', read_cursor)
        read_at = data.get('read_at')
        _assert_utc_iso(self, read_at, 'read_at')

        expected_event_id = f'read:{key_a}:{a_id}:{read_cursor}'
        for conn, label in ((conn_a, 'A read'), (conn_a2, 'A2 read')):
            ev = self._recv_event(conn)
            self.assertEqual(ev['type'], 'read', ev)
            self.assertEqual(ev['event_id'], expected_event_id)
            self.assertEqual(ev['data'], {
                'conversation_key': key_a,
                'user_id': a_id,
                'cursor': read_cursor,
                'read_at': read_at,
            })
        # B не получает read другого пользователя.
        self._expect_quiet(conn_b, label='B read of A')
        self._expect_quiet(conn_a, label='A extra read')
        self._expect_quiet(conn_a2, label='A2 extra read')

        # read с явным курсором.
        self._send(conn_a, {
            'type': 'read', 'conversation_key': key_a,
            'cursor': read_cursor, 'request_id': 'r2',
        })
        ack = self._recv_event(conn_a)
        data = self._assert_ack(ack, 'read', 'r2', ok=True)
        self.assertEqual(data.get('cursor'), read_cursor)
        for conn in (conn_a, conn_a2):
            ev = self._recv_event(conn)
            self.assertEqual(ev['type'], 'read', ev)
            self.assertEqual(ev['event_id'], expected_event_id)

    def test_07_resume_replay_and_resync(self):
        a_id = self.users['a']['id']
        gid = self._create_group('a', members=('b',))
        key = f'group:{gid}'
        key_g2 = f"group:{self._create_group('a')}"

        conn_a, _ = self._open_session(token=self.tokens['a'])
        conn_b, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(conn_a, [key], 'a-sub')
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertEqual(item['cursor'], '')
        self.assertEqual(item['replayed'], 0)
        self.assertIs(item['resync_required'], False)
        data = self._subscribe(conn_b, [key], 'b-sub')
        self.assertTrue(data['subscriptions'][0]['ok'], data)
        self.assertEqual(data['subscriptions'][0]['replayed'], 0)

        # m1: A и B получают в реальном времени; B ещё notification.created.
        m1 = self._send_message('a', key, 'm1 ' + uuid.uuid4().hex[:6])
        id1 = m1['message_id']
        c1 = m1['cursor']
        e1 = f'msg:{id1}:created'
        self.assertEqual(m1['event_id'], e1)
        ev_a = self._recv_event(conn_a)
        self.assertEqual(ev_a['type'], 'message.created', ev_a)
        self.assertEqual(ev_a['event_id'], e1)
        self.assertIs(ev_a['data']['message']['is_own'], True)
        events_b = self._collect_events(conn_b, 2)
        types_b = [ev['type'] for ev in events_b]
        self.assertIn('message.created', types_b)
        self.assertIn('notification.created', types_b)
        ev_b = [ev for ev in events_b
                if ev['type'] == 'message.created'][0]
        self.assertEqual(ev_b['event_id'], e1)
        self.assertEqual(ev_b['data']['cursor'], c1)
        self.assertEqual(ev_b['data']['conversation_key'], key)
        self.contract.validate_named('Message', ev_b['data']['message'])
        self.assertIs(ev_b['data']['message']['is_own'], False)
        self.assertEqual(ev_b['data']['message']['kind'], 'group')
        self.assertIs(ev_b['data']['message']['show_sender'], True)
        self.assertEqual(ev_b['data']['message']['sender']['id'], a_id)

        # B уходит офлайн; A шлёт m2 и m3.
        conn_b.close()
        time.sleep(0.1)
        m2 = self._send_message('a', key, 'm2 ' + uuid.uuid4().hex[:6])
        m3 = self._send_message('a', key, 'm3 ' + uuid.uuid4().hex[:6])
        c2, c3 = m2['cursor'], m3['cursor']
        e2 = f"msg:{m2['message_id']}:created"
        e3 = f"msg:{m3['message_id']}:created"
        # A в онлайне получает свои события (дренируем очередь).
        self.assertEqual(self._recv_event(conn_a)['event_id'], e2)
        self.assertEqual(self._recv_event(conn_a)['event_id'], e3)

        # B возвращается с after=c1 → досылка m2, m3 по порядку.
        conn_b, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(conn_b, [key], 'resume-1', after=c1)
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertEqual(item['conversation_key'], key)
        self.assertTrue(item['ok'], item)
        self.assertEqual(item['replayed'], 2, item)
        self.assertIs(item['resync_required'], False, item)
        self.assertEqual(item['cursor'], c3, item)
        for want_id, want_cursor in ((e2, c2), (e3, c3)):
            ev = self._recv_event(conn_b)
            self.assertEqual(ev['type'], 'message.created', ev)
            self.assertEqual(ev['event_id'], want_id)
            self.assertEqual(ev['data']['cursor'], want_cursor)
            self.assertEqual(ev['data']['conversation_key'], key)
            self.assertIs(ev['data']['message']['is_own'], False)
        self._expect_quiet(conn_b, label='B после replay')

        # Resume по after_event_id: B офлайн, A шлёт m4; B шлёт e3.
        conn_b.close()
        time.sleep(0.1)
        m4 = self._send_message('a', key, 'm4 ' + uuid.uuid4().hex[:6])
        c4 = m4['cursor']
        e4 = f"msg:{m4['message_id']}:created"
        self.assertEqual(self._recv_event(conn_a)['event_id'], e4)
        conn_b, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(
            conn_b, [key], 'resume-2', after_event_id=e3)
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertEqual(item['replayed'], 1, item)
        self.assertIs(item['resync_required'], False, item)
        self.assertEqual(item['cursor'], c4, item)
        ev = self._recv_event(conn_b)
        self.assertEqual(ev['event_id'], e4, ev)
        self.assertEqual(ev['data']['cursor'], c4)
        self._expect_quiet(conn_b, label='B после after_event_id replay')
        # Дальше real-time продолжает работать.
        m5 = self._send_message('a', key, 'm5 ' + uuid.uuid4().hex[:6])
        e5 = f"msg:{m5['message_id']}:created"
        self.assertEqual(self._recv_event(conn_a)['event_id'], e5)
        ev5 = self._recv_event(conn_b)
        while ev5['type'] != 'message.created':
            self.assertEqual(ev5['type'], 'notification.created', ev5)
            ev5 = self._recv_event(conn_b)
        self.assertEqual(ev5['event_id'], e5)

        # Неизвестный after_event_id → resync_required=true без досылки.
        conn_b2, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(
            conn_b2, [key], 'resync-1',
            after_event_id='msg:missing:created')
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertIs(item['resync_required'], True, item)
        self.assertEqual(item['replayed'], 0, item)
        self._expect_quiet(conn_b2, label='B2 resync unknown event')

        # Курсор старше всего журнала → resync_required=true.
        old_cursor = ('2020-01-01T00:00:00.000000+00:00|'
                      + str(uuid.uuid4()))
        conn_b3, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(
            conn_b3, [key], 'resync-2', after=old_cursor)
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertIs(item['resync_required'], True, item)
        self.assertEqual(item['replayed'], 0, item)
        self._expect_quiet(conn_b3, label='B3 resync old cursor')

        # Пустой журнал при заданном after → resync_required=true.
        conn_a2, _ = self._open_session(token=self.tokens['a'])
        data = self._subscribe(
            conn_a2, [key_g2], 'resync-3', after=c1)
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertIs(item['resync_required'], True, item)
        self.assertEqual(item['replayed'], 0, item)
        self.assertEqual(item['cursor'], '')
        self._expect_quiet(conn_a2, label='A2 resync empty log')

    def test_07b_resume_includes_deletion_of_old_message(self):
        """Resume после удаления старого сообщения не теряет новые."""
        gid = self._create_group('a', members=('b',))
        key = f'group:{gid}'
        conn_a, _ = self._open_session(token=self.tokens['a'])
        conn_b, _ = self._open_session(token=self.tokens['b'])
        self.assertTrue(self._subscribe(
            conn_a, [key], 'a-sub')['ok'])
        self.assertTrue(self._subscribe(
            conn_b, [key], 'b-sub')['ok'])

        m1 = self._send_message('a', key, 'old ' + uuid.uuid4().hex[:6])
        id1 = m1['message_id']
        c1 = m1['cursor']
        self.assertEqual(self._recv_event(conn_a)['event_id'],
                         f'msg:{id1}:created')
        events_b = self._collect_events(conn_b, 2)
        self.assertTrue(any(ev['type'] == 'message.created'
                            and ev['event_id'] == f'msg:{id1}:created'
                            for ev in events_b))
        self.assertTrue(any(ev['type'] == 'notification.created'
                            for ev in events_b))

        # B офлайн: приходит m2, затем удаляется старое m1.
        conn_b.close()
        time.sleep(0.1)
        m2 = self._send_message('a', key, 'new ' + uuid.uuid4().hex[:6])
        id2 = m2['message_id']
        c2 = m2['cursor']
        self.assertEqual(self._recv_event(conn_a)['event_id'],
                         f'msg:{id2}:created')
        deleted = self._api_ok(
            'DELETE', f'/api/v1/messages/{id1}/', self.tokens['a'],
            status=200)
        self.assertEqual(deleted['event_id'], f'msg:{id1}:deleted')
        ev_del_a = self._recv_event(conn_a)
        self.assertEqual(ev_del_a['type'], 'message.deleted', ev_del_a)
        self.assertEqual(ev_del_a['event_id'], f'msg:{id1}:deleted')

        # B возвращается с курсором m1: журнал должен отдать m2.created
        # и m1.deleted, а не оборваться на удалении.
        conn_b, _ = self._open_session(token=self.tokens['b'])
        data = self._subscribe(conn_b, [key], 'resume-del', after=c1)
        self.assertTrue(data['ok'], data)
        item = data['subscriptions'][0]
        self.assertTrue(item['ok'], item)
        self.assertEqual(item['replayed'], 2, item)
        self.assertIs(item['resync_required'], False, item)
        self.assertEqual(item['cursor'], c2, item)
        first = self._recv_event(conn_b)
        second = self._recv_event(conn_b)
        self.assertEqual(first['type'], 'message.created', first)
        self.assertEqual(first['event_id'], f'msg:{id2}:created')
        self.assertEqual(first['data']['cursor'], c2)
        self.assertEqual(second['type'], 'message.deleted', second)
        self.assertEqual(second['event_id'], f'msg:{id1}:deleted')
        self.assertEqual(second['data'],
                         {'conversation_key': key, 'message_id': id1})
        self._expect_quiet(conn_b, label='B после replay с удалением')

    def test_08_rate_limit_frame_limits_and_recovery(self):
        conn, _ = self._open_session(token=self.tokens['a'])
        # 51 команда подряд в пределах секунды: 20 pong, затем 30 ошибок
        # rate_limited, затем error + закрытие 4429.
        for index in range(1, 52):
            self._send(conn, {'type': 'ping', 'request_id': f'p{index}'})
        for _ in range(20):
            self.assertEqual(self._recv_json(conn), {'type': 'pong'})
        for index in range(21, 52):
            frame = self._recv_event(conn)
            err = self._assert_error(
                frame, 'rate_limited', request_id=f'p{index}')
            self.assertEqual(err['details'].get('limit'), 20, err)
            self.assertEqual(err['details'].get('window_seconds'), 1, err)
        self._expect_close(conn, 4429)

        # Кадр больше 64 KiB: error message_too_big + закрытие 4409.
        big, _ = self._open_session(token=self.tokens['a'])
        under = ('{"type":"ping","pad":"' + 'x' * 60000 + '"}')
        big.send(under)
        self.assertEqual(self._recv_json(big), {'type': 'pong'})
        oversized = ('{"type":"ping","pad":"' + 'x' * (64 * 1024) + '"}')
        big.send(oversized)
        frame = self._recv_event(big)
        data = self._assert_error(frame, 'message_too_big', request_id=None)
        self.assertEqual(data['details'].get('limit_bytes'), 64 * 1024)
        self._expect_close(big, 4409)

        # Новое соединение после лимитов работает.
        again, ready = self._open_session(token=self.tokens['a'])
        self.assertEqual(ready['type'], 'session.ready')
        self._send(again, {'type': 'ping'})
        self.assertEqual(self._recv_json(again), {'type': 'pong'})

    def test_09_control_disconnect_device_and_bot(self):
        token_a = self.tokens['a']

        # --- устройство: отзыв токена закрывает его сокет кодом 4401 ---
        created = self._api_ok(
            'POST', '/api/v1/me/devices/', token_a, status=201,
            json_body={
                'name': 'WS contract device',
                'platform': 'test',
                'scopes': ['profile:read'],
            },
        )
        device_id = created['device']['id']
        device_token = created['token']
        self.assertTrue(device_token.startswith('ctd_'))
        dev_conn, ready = self._open_session(token=device_token)
        self.assertEqual(ready['data']['user_id'], self.users['a']['id'])
        self.assertFalse(ready['data']['is_bot'])

        # Основной токен не задет отзывом другого устройства.
        main_conn, _ = self._open_session(token=token_a)
        revoked = self._api_ok(
            'DELETE', f'/api/v1/me/devices/{device_id}/', token_a,
            status=200)
        self.assertIsNotNone(revoked['device']['revoked_at'])
        self._expect_close(dev_conn, 4401)
        # Основное соединение продолжает работать.
        self._send(main_conn, {'type': 'ping'})
        self.assertEqual(self._recv_json(main_conn), {'type': 'pong'})
        # Отозванный токен больше не проходит handshake.
        self._handshake_error(401, 'token_revoked', token=device_token)

        # --- бот: ключ, ротация/отключение/удаление ---
        bot = self._create_bot('a')
        bot_id = bot['bot']['id']
        bot_key = bot['api_key']
        self.assertTrue(bot_key.startswith('ct_'))

        bot_conn, ready = self._open_session(token=bot_key)
        self.assertEqual(ready['data']['user_id'], bot_id)
        self.assertIs(ready['data']['is_bot'], True)

        rotated = self._api_ok(
            'POST', f'/api/v1/me/bots/{bot_id}/rotate-key/', token_a,
            status=200, json_body={},
        )
        new_key = rotated['api_key']
        self.assertNotEqual(new_key, bot_key)
        self._expect_close(bot_conn, 4401)
        self._handshake_error(401, 'invalid_token', token=bot_key)

        bot_conn, ready = self._open_session(token=new_key)
        self.assertIs(ready['data']['is_bot'], True)
        self.assertEqual(ready['data']['user_id'], bot_id)

        # Отключение бота (is_active=false) → закрытие 4403.
        disabled = self._api_ok(
            'PATCH', f'/api/v1/me/bots/{bot_id}/', token_a, status=200,
            json_body={'is_active': False},
        )
        self.assertIs(disabled['bot']['is_active'], False)
        self._expect_close(bot_conn, 4403)
        self._handshake_error(403, 'forbidden', token=new_key)

        enabled = self._api_ok(
            'PATCH', f'/api/v1/me/bots/{bot_id}/', token_a, status=200,
            json_body={'is_active': True},
        )
        self.assertIs(enabled['bot']['is_active'], True)
        bot_conn, ready = self._open_session(token=new_key)
        self.assertEqual(ready['data']['user_id'], bot_id)

        # Удаление бота → закрытие 4401 и отказ handshake.
        self._api_ok(
            'DELETE', f'/api/v1/me/bots/{bot_id}/', token_a, status=200)
        self._expect_close(bot_conn, 4401)
        self._handshake_error(401, 'invalid_token', token=new_key)

    def test_10_cookie_session_origin_optional(self):
        cookie = (os.environ.get('CONTRACT_SESSION_COOKIE') or '').strip()
        if not cookie:
            self.skipTest(
                'Задайте CONTRACT_SESSION_COOKIE (sessionid) для проверки '
                'cookie-аутентификации WebSocket')
        cookie_header = (
            cookie if cookie.startswith('sessionid=') else f'sessionid={cookie}'
        )
        parsed = urllib.parse.urlsplit(WS_URL)
        origin = (
            ('https' if parsed.scheme == 'wss' else 'http')
            + '://' + parsed.netloc
        )

        # Cookie + same-origin → session.ready.
        conn = self._connect(headers={'Cookie': cookie_header}, origin=origin)
        ready = self._recv_event(conn)
        self.assertEqual(ready['type'], 'session.ready', ready)
        self.assertIs(ready['data']['is_bot'], False)
        expected_user = os.environ.get('CONTRACT_SESSION_USER_ID')
        if expected_user:
            self.assertEqual(
                ready['data']['user_id'], int(expected_user))

        # Cookie + чужой Origin → 403 forbidden до апгрейда.
        resp = self._handshake_error(
            403, 'forbidden', headers={'Cookie': cookie_header},
            origin='http://evil.example',
        )
        self.assertIsNone(_header(resp.headers, 'WWW-Authenticate'))

        # Неверная cookie + same-origin → 401 unauthorized.
        resp = self._handshake_error(
            401, 'unauthorized',
            headers={'Cookie': 'sessionid=definitely-invalid-session'},
            origin=origin,
        )
        self.assertEqual(_header(resp.headers, 'WWW-Authenticate'), 'Bearer')


if __name__ == '__main__':
    unittest.main()
