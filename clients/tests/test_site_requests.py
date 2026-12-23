import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout

from clients.bots.site_requests import (
    MAX_BODY_BYTES,
    SiteRequestNotifier,
    build_parser,
    create_server,
    format_notification,
    main,
    normalize_payload,
    request_client_key,
    run_notify,
    sign_body,
    verify_signature,
)
from clients.sdk import ConstantaAPIError, ConstantaTransportError


class FakeBotClient:
    def __init__(self, fail_keys=None):
        self.sent = []
        self.replayed = set()
        self.fail_keys = set(fail_keys or ())

    def send_message(self, conversation_key, content, *, client_key=None, reply_to_id=None):
        if conversation_key in self.fail_keys:
            raise ConstantaAPIError(403, 'forbidden', 'Нет доступа')
        slot = (conversation_key, client_key)
        if slot in self.replayed:
            message_id = self.message_ids[slot]
            return {'message_id': message_id, 'replayed': True, 'message': {'id': message_id}}
        self.replayed.add(slot)
        self.sent.append({
            'conversation_key': conversation_key,
            'content': content,
            'client_key': client_key,
            'reply_to_id': reply_to_id,
        })
        message_id = f'msg-{len(self.sent)}'
        if not hasattr(self, 'message_ids'):
            self.message_ids = {}
        self.message_ids[slot] = message_id
        return {'message_id': message_id, 'replayed': False, 'message': {'id': message_id}}


class PayloadTests(unittest.TestCase):
    def test_normalize_and_format_contains_fields(self):
        payload = normalize_payload({
            'id': 123,
            'name': ' Иван ',
            'phone': '+7 900 000-00-00',
            'subject': 'Консультация',
            'message': 'Нужна помощь',
            'source': 'landing',
        })
        self.assertEqual(payload['id'], '123')
        self.assertEqual(payload['name'], 'Иван')
        text = format_notification(payload)
        self.assertTrue(text.startswith('Новая заявка с сайта\n№ 123'))
        self.assertIn('Имя: Иван', text)
        self.assertIn('Телефон: +7 900 000-00-00', text)
        self.assertIn('Тема: Консультация', text)
        self.assertIn('Сообщение: Нужна помощь', text)
        self.assertIn('Источник: landing', text)

    def test_wrapped_request_and_number(self):
        payload = normalize_payload({'request': {'number': 'A-7', 'email': 'a@b.ru'}})
        self.assertEqual(payload['number'], 'A-7')
        self.assertIn('№ A-7', format_notification(payload))

    def test_validation_errors(self):
        for raw in (None, [], 'text', {'name': ''}, {'name': True}, {'name': ['x']}, {'id': True, 'name': 'x'}):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    normalize_payload(raw)

    def test_long_message_and_total_limit(self):
        text = format_notification({'name': 'Иван', 'message': 'x' * 5000})
        self.assertLessEqual(len(text), 2000)
        self.assertTrue(text.endswith('…'))
        normalized = normalize_payload({'message': 'x' * 5000})
        self.assertEqual(len(normalized['message']), 1500)

    def test_request_client_key_deterministic_and_valid(self):
        first = request_client_key({'id': '123', 'name': 'A'})
        second = request_client_key({'name': 'B', 'id': 123})
        self.assertEqual(first, second)
        self.assertEqual(first, request_client_key({'id': '123'}))
        self.assertRegex(first, r'^[A-Za-z0-9._:-]{8,64}$')
        other = request_client_key({'name': 'A'})
        self.assertNotEqual(other, request_client_key({'name': 'B'}))
        self.assertEqual(
            request_client_key({'name': 'A', 'message': 'x'}),
            request_client_key({'message': 'x', 'name': 'A'}),
        )
        self.assertNotEqual(
            request_client_key({'id': '5'}, 'direct:1'),
            request_client_key({'id': '5'}, 'direct:2'),
        )
        self.assertEqual(
            request_client_key({'id': '5'}, 'direct:1'),
            request_client_key({'id': '5'}, 'direct:1'),
        )

    def test_signature_roundtrip(self):
        body = b'{"name":"A"}'
        signature = sign_body('topsecret', body)
        self.assertTrue(signature.startswith('sha256='))
        self.assertTrue(verify_signature('topsecret', body, signature))
        self.assertFalse(verify_signature('topsecret', body, 'sha256=deadbeef'))
        self.assertFalse(verify_signature('topsecret', body, None))
        self.assertTrue(verify_signature('', body, None))


class NotifierTests(unittest.TestCase):
    def test_delivers_to_all_recipients_with_same_key(self):
        client = FakeBotClient()
        notifier = SiteRequestNotifier(client, ['direct:1', 'group:abc'])
        result = notifier.notify({'id': 5, 'name': 'Иван'})
        self.assertEqual(result['delivered'], 2)
        self.assertEqual(result['failed'], 0)
        self.assertEqual(len(client.sent), 2)
        first, second = client.sent
        self.assertEqual(first['conversation_key'], 'direct:1')
        self.assertEqual(second['conversation_key'], 'group:abc')
        self.assertNotEqual(first['client_key'], second['client_key'])
        self.assertEqual(first['content'], second['content'])
        self.assertTrue(first['client_key'].startswith('site-request-'))
        self.assertTrue(second['client_key'].startswith('site-request-'))
        self.assertFalse(result['deliveries'][0]['replayed'])
        again = notifier.notify({'id': 5, 'name': 'Иван'})
        self.assertTrue(again['deliveries'][0]['replayed'])
        self.assertEqual(len(client.sent), 2)

    def test_partial_and_total_failure(self):
        client = FakeBotClient(fail_keys={'direct:1'})
        notifier = SiteRequestNotifier(client, ['direct:1', 'direct:2'])
        result = notifier.notify({'name': 'Иван'})
        self.assertEqual((result['delivered'], result['failed']), (1, 1))
        failed = result['deliveries'][0]
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['error'], 'forbidden')
        self.assertEqual(failed['conversation_key'], 'direct:1')

        class DeadClient:
            def send_message(self, *args, **kwargs):
                raise ConstantaTransportError('нет сети')

        dead = SiteRequestNotifier(DeadClient(), ['direct:1']).notify({'name': 'A'})
        self.assertEqual((dead['delivered'], dead['failed']), (0, 1))
        self.assertEqual(dead['deliveries'][0]['error'], 'ConstantaTransportError')

    def test_requires_recipients(self):
        with self.assertRaises(ValueError):
            SiteRequestNotifier(FakeBotClient(), [])


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeBotClient()
        self.notifier = SiteRequestNotifier(self.client, ['direct:1'])
        self.server = create_server('127.0.0.1', 0, self.notifier, secret='topsecret')
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            raw = response.read()
            return response.status, dict(response.getheaders()), raw
        finally:
            conn.close()

    def post_json(self, payload, *, signed=True, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        request_headers = {'Content-Type': 'application/json'}
        if signed:
            request_headers['X-Constanta-Signature'] = sign_body('topsecret', body)
        request_headers.update(headers or {})
        return self.request('POST', '/site-request', body, request_headers)

    def test_healthz_and_404_and_405(self):
        status, _, raw = self.request('GET', '/healthz')
        self.assertEqual((status, json.loads(raw)), (200, {'status': 'ok'}))
        status, _, raw = self.request('GET', '/nope')
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(raw)['error']['code'], 'not_found')
        status, headers, raw = self.request('GET', '/site-request')
        self.assertEqual(status, 405)
        self.assertEqual(headers.get('Allow'), 'POST')
        self.assertEqual(json.loads(raw)['error']['code'], 'method_not_allowed')
        status, _, raw = self.request('PUT', '/site-request', b'{}')
        self.assertEqual(status, 405)

    def test_successful_delivery_and_replay(self):
        status, _, raw = self.post_json({'id': 1, 'name': 'Иван', 'message': 'Привет'})
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['delivered'], 1)
        self.assertEqual(payload['deliveries'][0]['message_id'], 'msg-1')
        self.assertIn('Новая заявка с сайта', self.client.sent[0]['content'])
        status, _, raw = self.post_json({'id': 1, 'name': 'Иван'})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)['deliveries'][0]['replayed'])
        self.assertEqual(len(self.client.sent), 1)

    def test_signature_required(self):
        status, _, raw = self.post_json({'name': 'Иван'}, signed=False)
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(raw)['error']['code'], 'invalid_signature')
        status, _, raw = self.request(
            'POST', '/site-request', b'{"name":"A"}',
            {'Content-Type': 'application/json', 'X-Constanta-Signature': 'sha256=bad'},
        )
        self.assertEqual(status, 401)
        self.assertEqual(self.client.sent, [])

    def test_bad_requests(self):
        status, _, raw = self.request('POST', '/site-request', b'{}', {'Content-Type': 'text/plain'})
        self.assertEqual(status, 415)
        self.assertEqual(json.loads(raw)['error']['code'], 'unsupported_media_type')

        body = b'not json'
        headers = {'Content-Type': 'application/json', 'X-Constanta-Signature': sign_body('topsecret', body)}
        status, _, raw = self.request('POST', '/site-request', body, headers)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'invalid_json')

        status, _, raw = self.post_json({'nothing': 'useful'})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'validation_error')

        status, _, raw = self.request('POST', '/other', b'{}', {'Content-Type': 'application/json'})
        self.assertEqual(status, 404)

    def test_invalid_content_length(self):
        status, _, raw = self.request(
            'POST', '/site-request', b'{}',
            {'Content-Type': 'application/json', 'Content-Length': 'abc'},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'invalid_request')

    def test_too_large_payload(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.putrequest('POST', '/site-request')
            conn.putheader('Content-Type', 'application/json')
            conn.putheader('Content-Length', str(MAX_BODY_BYTES + 1))
            conn.endheaders()
            response = conn.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, 413)
            self.assertEqual(payload['error']['code'], 'payload_too_large')
        finally:
            conn.close()

    def test_all_recipients_failed_returns_502(self):
        notifier = SiteRequestNotifier(FakeBotClient(fail_keys={'direct:1'}), ['direct:1'])
        server = create_server('127.0.0.1', 0, notifier)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            body = json.dumps({'name': 'Иван'}).encode()
            conn.request('POST', '/site-request', body=body, headers={'Content-Type': 'application/json'})
            response = conn.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, 502)
            self.assertEqual(payload['error']['code'], 'delivery_failed')
            self.assertEqual(payload['error']['details']['deliveries'][0]['error'], 'forbidden')
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class CliTests(unittest.TestCase):
    def test_parser_defaults_and_commands(self):
        parser = build_parser()
        args = parser.parse_args(['serve', '--host', '0.0.0.0', '--port', '9000', '--secret', 's'])
        self.assertEqual((args.command, args.host, args.port, args.secret), ('serve', '0.0.0.0', 9000, 's'))
        args = parser.parse_args(['notify', '--file', 'x.json'])
        self.assertEqual((args.command, args.file), ('notify', 'x.json'))

    def test_run_notify_from_file(self):
        notifier = SiteRequestNotifier(FakeBotClient(), ['direct:1'])
        parser = build_parser()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'request.json')
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump({'name': 'Иван'}, handle)
            args = parser.parse_args(['notify', '--file', path])
            out = io.StringIO()
            with redirect_stdout(out):
                code = run_notify(args, notifier)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())['delivered'], 1)

            bad_path = os.path.join(tmpdir, 'bad.json')
            with open(bad_path, 'w', encoding='utf-8') as handle:
                handle.write('not json')
            args = parser.parse_args(['notify', '--file', bad_path])
            with redirect_stderr(io.StringIO()):
                self.assertEqual(run_notify(args, notifier), 2)

            empty_path = os.path.join(tmpdir, 'empty.json')
            with open(empty_path, 'w', encoding='utf-8') as handle:
                json.dump({}, handle)
            args = parser.parse_args(['notify', '--file', empty_path])
            with redirect_stderr(io.StringIO()):
                self.assertEqual(run_notify(args, notifier), 2)

    def test_main_requires_token_and_recipients(self):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['serve', '--token', '', '--recipients', 'direct:1']), 2)
        self.assertIn('токен', err.getvalue())
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['serve', '--token', 'ct_x', '--recipients', '']), 2)
        self.assertIn('получател', err.getvalue())


if __name__ == '__main__':
    unittest.main()
