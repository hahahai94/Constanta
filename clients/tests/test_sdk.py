import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from clients.sdk import (
    BotClient,
    ConstantaAPIError,
    ConstantaTransportError,
    UserClient,
    generate_client_key,
)
from clients.sdk.http import UrllibTransport


class StubHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def _handle(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        self.server.stub.requests.append({
            'method': self.command,
            'path': self.path,
            'headers': {k.lower(): v for k, v in self.headers.items()},
            'body': body,
        })
        status, headers, payload = self.server.stub.responses.pop(0)
        if isinstance(payload, (dict, list)):
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers = {'Content-Type': 'application/json', **headers}
        elif isinstance(payload, str):
            data = payload.encode('utf-8')
        else:
            data = payload
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class StubServer:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), StubHandler)
        self.httpd.stub = self
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f'http://{host}:{port}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        return False


class FailingTransport:
    def __init__(self, exc=None):
        self.exc = exc or ConstantaTransportError('сеть недоступна')
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        raise self.exc


class GeneratorKeyTests(unittest.TestCase):
    def test_key_format_and_uniqueness(self):
        keys = {generate_client_key('msg') for _ in range(50)}
        self.assertEqual(len(keys), 50)
        for key in keys:
            self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')
            self.assertTrue(key.startswith('msg-'))

    def test_prefix_sanitized(self):
        key = generate_client_key('плохой префикс!')
        self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')
        self.assertFalse(key.startswith('плохой'))

    def test_long_prefix_keeps_random_suffix(self):
        prefix = 'x' * 80
        keys = {generate_client_key(prefix) for _ in range(20)}
        self.assertEqual(len(keys), 20)
        for key in keys:
            self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')
            self.assertEqual(len(key), 64)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.stub = StubServer().__enter__()

    def tearDown(self):
        self.stub.__exit__(None, None, None)

    def test_login_returns_token_and_sends_fields(self):
        self.stub.responses.append((
            200, {},
            {'token': 'ctd_secret', 'token_type': 'Bearer', 'scopes': ['messages:read'],
             'expires_at': None, 'device': {'id': 'd1'}, 'user': {'id': 1}},
        ))
        client, payload = UserClient.login(
            self.stub.url,
            'alice',
            'password1',
            device_name='Laptop',
            platform='desktop',
            scopes=['messages:read'],
            expires_in_days=30,
        )
        self.assertEqual(client.token, 'ctd_secret')
        self.assertEqual(payload['user']['id'], 1)
        request = self.stub.requests[-1]
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['path'], '/api/v1/auth/login/')
        self.assertNotIn('authorization', request['headers'])
        body = json.loads(request['body'])
        self.assertEqual(body['username'], 'alice')
        self.assertEqual(body['device_name'], 'Laptop')
        self.assertEqual(body['platform'], 'desktop')
        self.assertEqual(body['scopes'], ['messages:read'])
        self.assertEqual(body['expires_in_days'], 30)

    def test_send_message_uses_bearer_and_prefix(self):
        self.stub.responses.append((201, {}, {'message_id': 'm1', 'replayed': False, 'message': {'id': 'm1'}}))
        client = UserClient(self.stub.url, 'ctd_abc')
        result = client.send_message('direct:2', 'Привет', client_key='msg-12345678', reply_to_id='m0')
        self.assertEqual(result['message_id'], 'm1')
        request = self.stub.requests[-1]
        self.assertEqual(request['path'], '/api/v1/messages/')
        self.assertEqual(request['headers']['authorization'], 'Bearer ctd_abc')
        self.assertEqual(request['headers']['content-type'], 'application/json')
        body = json.loads(request['body'])
        self.assertEqual(body, {
            'conversation_key': 'direct:2',
            'content': 'Привет',
            'client_key': 'msg-12345678',
            'reply_to_id': 'm0',
        })

    def test_auto_client_key_generated(self):
        self.stub.responses.append((201, {}, {'message_id': 'm1'}))
        client = UserClient(self.stub.url, 'ctd_abc')
        client.send_message('direct:2', 'hi')
        body = json.loads(self.stub.requests[-1]['body'])
        self.assertRegex(body['client_key'], r'^[A-Za-z0-9._:-]{8,64}$')
        self.assertNotIn('reply_to_id', body)

    def test_bot_client_uses_openapi_prefix(self):
        self.stub.responses.append((200, {}, {'bot': {'id': 5}, 'owner': None, 'auth': {'kind': 'bot'}}))
        client = BotClient(self.stub.url, 'ct_bot')
        payload = client.me()
        self.assertEqual(payload['bot']['id'], 5)
        request = self.stub.requests[-1]
        self.assertEqual(request['path'], '/openapi/v1/me/')
        self.assertEqual(request['headers']['authorization'], 'Bearer ct_bot')

    def test_query_parameters_encoded_and_none_skipped(self):
        self.stub.responses.append((
            200, {},
            {'conversation_key': 'group:abc', 'messages': [], 'cursor': 'c', 'has_more': False},
        ))
        client = UserClient(self.stub.url, 'ctd_abc')
        client.sync_messages('group:abc', after='2026-12-20T10:00:00Z|uuid', limit=30)
        request = self.stub.requests[-1]
        parts = urlsplit(request['path'])
        self.assertEqual(parts.path, '/api/v1/messages/sync/')
        query = parse_qs(parts.query)
        self.assertEqual(query['conversation_key'], ['group:abc'])
        self.assertEqual(query['after'], ['2026-12-20T10:00:00Z|uuid'])
        self.assertEqual(query['limit'], ['30'])

        self.stub.responses.append((
            200, {}, {'conversation_key': 'direct:2', 'messages': [], 'has_more': False,
                      'earlier_cursor': None, 'latest_cursor': None},
        ))
        client.history('direct:2')
        query = parse_qs(urlsplit(self.stub.requests[-1]['path']).query)
        self.assertEqual(query, {'conversation_key': ['direct:2']})

    def test_api_error_parsed_with_details(self):
        self.stub.responses.append((
            403, {},
            {'error': {'code': 'insufficient_scope', 'message': 'Мало прав',
                       'details': {'required_scopes': ['messages:write']}}},
        ))
        client = UserClient(self.stub.url, 'ctd_abc')
        with self.assertRaises(ConstantaAPIError) as ctx:
            client.send_message('direct:2', 'hi')
        error = ctx.exception
        self.assertEqual(error.status, 403)
        self.assertEqual(error.code, 'insufficient_scope')
        self.assertEqual(error.message, 'Мало прав')
        self.assertEqual(error.details, {'required_scopes': ['messages:write']})
        self.assertFalse(error.is_rate_limited)

    def test_rate_limit_retry_after(self):
        self.stub.responses.append((
            429, {'Retry-After': '17'},
            {'error': {'code': 'rate_limited', 'message': 'Слишком часто'}},
        ))
        client = BotClient(self.stub.url, 'ct_bot')
        with self.assertRaises(ConstantaAPIError) as ctx:
            client.me()
        self.assertTrue(ctx.exception.is_rate_limited)
        self.assertEqual(ctx.exception.retry_after, '17')

    def test_non_json_error_and_non_json_success(self):
        self.stub.responses.append((500, {}, b'<html>fail</html>'))
        client = UserClient(self.stub.url, 'ctd_abc')
        with self.assertRaises(ConstantaAPIError) as ctx:
            client.me()
        self.assertEqual(ctx.exception.code, 'http_500')
        self.assertEqual(ctx.exception.message, 'HTTP 500')

        self.stub.responses.append((200, {}, b'not json'))
        with self.assertRaises(ConstantaTransportError):
            client.me()

    def test_empty_no_content_response(self):
        self.stub.responses.append((204, {}, b''))
        client = UserClient(self.stub.url, 'ctd_abc')
        self.assertEqual(client.delete('/me/devices/x/'), {})

    def test_transport_error_propagates(self):
        client = UserClient(self.stub.url, 'ctd_abc', transport=FailingTransport())
        with self.assertRaises(ConstantaTransportError):
            client.me()

    def test_methods_build_expected_paths(self):
        client = UserClient(self.stub.url, 'ctd_abc')
        cases = [
            (lambda: client.logout(), 'POST', '/api/v1/auth/logout/'),
            (lambda: client.devices(), 'GET', '/api/v1/me/devices/'),
            (lambda: client.bots(), 'GET', '/api/v1/me/bots/'),
            (lambda: client.delete_bot(7), 'DELETE', '/api/v1/me/bots/7/'),
            (lambda: client.rotate_bot_key(7), 'POST', '/api/v1/me/bots/7/rotate-key/'),
            (lambda: client.update_bot(7, display_name='X', bad='nope'), 'PATCH', '/api/v1/me/bots/7/'),
            (lambda: client.delete_message('mid'), 'DELETE', '/api/v1/messages/mid/'),
            (lambda: client.poll_notifications(since='2026-01-01T00:00:00Z'), 'GET',
             '/api/v1/notifications/poll/?since=2026-01-01T00%3A00%3A00Z'),
            (lambda: client.read_all_notifications(), 'POST', '/api/v1/notifications/read-all/'),
            (lambda: client.users('bo'), 'GET', '/api/v1/users/?q=bo'),
            (lambda: client.create_channel_post('ch1', 'hi', client_key='post-12345'), 'POST',
             '/api/v1/channels/ch1/posts/'),
        ]
        for call, method, path in cases:
            self.stub.responses.append((200, {}, {'ok': True}))
            call()
            request = self.stub.requests[-1]
            self.assertEqual(request['method'], method)
            self.assertEqual(request['path'], path)
        self.assertEqual(self.stub.requests[-1]['method'], 'POST')
        self.assertEqual(self.stub.requests[-1]['path'], '/api/v1/channels/ch1/posts/')

    def test_patch_filters_unknown_fields(self):
        client = UserClient(self.stub.url, 'ctd_abc')
        self.stub.responses.append((200, {}, {'bot': {'id': 7}}))
        client.update_bot(7, display_name='X', bio='B', is_active=False, hack=True)
        body = json.loads(self.stub.requests[-1]['body'])
        self.assertEqual(body, {'display_name': 'X', 'bio': 'B', 'is_active': False})

    def test_create_bot_payload(self):
        client = UserClient(self.stub.url, 'ctd_abc')
        self.stub.responses.append((201, {}, {'bot': {'id': 7}, 'api_key': 'ct_abc'}))
        result = client.create_bot('helper_bot', display_name='Helper', bio='bio')
        self.assertEqual(result['api_key'], 'ct_abc')
        body = json.loads(self.stub.requests[-1]['body'])
        self.assertEqual(body, {'username': 'helper_bot', 'display_name': 'Helper', 'bio': 'bio'})

    def test_conversation_items(self):
        client = UserClient(self.stub.url, 'ctd_abc')
        self.stub.responses.append((200, {}, {'items': [{'conversation_key': 'direct:2'}], 'unread_total': 3}))
        items = client.conversation_items()
        self.assertEqual([i['conversation_key'] for i in items], ['direct:2'])
        self.assertEqual(urlsplit(self.stub.requests[-1]['path']).path, '/api/v1/conversations/')


if __name__ == '__main__':
    unittest.main()
