import json
import unittest

from clients.sdk import (
    RealtimeClient,
    RealtimeClosed,
    RealtimeCommandError,
    RealtimeError,
)
from clients.sdk.realtime import RealtimeProtocolError


class FakeClosed(Exception):
    def __init__(self, code, reason=''):
        super().__init__(reason)
        self.code = code
        self.reason = reason


class FakeWebSocket:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = False

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout=None):
        if not self.frames:
            raise TimeoutError()
        frame = self.frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        if isinstance(frame, str):
            return frame
        return json.dumps(frame)

    def close(self):
        self.closed = True


def ready():
    return {'type': 'session.ready', 'event_id': 'session:1', 'data': {'user_id': 42}}


class RealtimeClientTests(unittest.TestCase):
    def make(self, frames):
        ws = FakeWebSocket(frames)
        calls = []

        def connector(url, headers, timeout):
            calls.append((url, headers, timeout))
            return ws

        rt = RealtimeClient('ws://example/ws/v1/', 'ct_token', connector=connector)
        return rt, ws, calls

    def test_open_reads_session_ready_and_headers(self):
        rt, ws, calls = self.make([ready()])
        session = rt.open()
        self.assertEqual(session, {'user_id': 42})
        url, headers, _ = calls[0]
        self.assertEqual(url, 'ws://example/ws/v1/')
        self.assertEqual(headers['Authorization'], 'Bearer ct_token')
        self.assertEqual(rt.last_event_id, 'session:1')
        rt.close()
        self.assertTrue(ws.closed)

    def test_open_wrong_first_frame(self):
        rt, ws, _ = self.make([{'type': 'message.created'}])
        with self.assertRaises(RealtimeProtocolError):
            rt.open()

    def test_open_invalid_json_and_non_object(self):
        rt, ws, _ = self.make(['not json'])
        with self.assertRaises(RealtimeProtocolError):
            rt.open()
        rt, ws, _ = self.make(['[1, 2]'])
        with self.assertRaises(RealtimeProtocolError):
            rt.open()

    def test_subscribe_collects_ack_and_queues_events(self):
        event = {'type': 'message.created', 'event_id': 'e1', 'data': {'x': 1}}
        ack = {
            'type': 'ack',
            'event_id': 'ack:sub-1',
            'data': {'request_id': 'sub-1', 'command': 'subscribe', 'ok': True,
                     'subscriptions': [{'conversation_key': 'direct:2', 'replayed': 0,
                                        'resync_required': False}]},
        }
        rt, ws, _ = self.make([ready(), event, ack])
        rt.open()
        data = rt.subscribe(['direct:2'], after='cursor', after_event_id='ev')
        self.assertTrue(data['ok'])
        sent = ws.sent[-1]
        self.assertEqual(sent['type'], 'subscribe')
        self.assertEqual(sent['conversation_keys'], ['direct:2'])
        self.assertEqual(sent['after'], 'cursor')
        self.assertEqual(sent['after_event_id'], 'ev')
        self.assertEqual(sent['request_id'], 'sub-1')
        queued = rt.next_event(timeout=0.1)
        self.assertEqual(queued['event_id'], 'e1')

    def test_ack_failure_raises_command_error(self):
        ack = {
            'type': 'ack',
            'data': {'request_id': 'unsub-1', 'command': 'unsubscribe', 'ok': False,
                     'error': {'code': 'forbidden', 'message': 'Нельзя'}},
        }
        rt, ws, _ = self.make([ready(), ack])
        rt.open()
        with self.assertRaises(RealtimeCommandError) as ctx:
            rt.unsubscribe(['direct:2'])
        self.assertEqual(ctx.exception.code, 'forbidden')

    def test_error_event_raises_command_error(self):
        rt, ws, _ = self.make([
            ready(),
            {'type': 'error', 'data': {'code': 'invalid_command', 'message': 'Плохо'}},
        ])
        rt.open()
        with self.assertRaises(RealtimeCommandError) as ctx:
            rt.mark_read('direct:2', 'cursor')
        self.assertEqual(ctx.exception.code, 'invalid_command')
        self.assertEqual(ctx.exception.message, 'Плохо')

    def test_next_event_skips_pong_and_late_ack(self):
        frames = [
            ready(),
            {'type': 'pong'},
            {'type': 'ack', 'data': {'request_id': 'other', 'ok': True}},
            {'type': 'message.created', 'event_id': 'e2'},
        ]
        rt, ws, _ = self.make(frames)
        rt.open()
        event = rt.next_event(timeout=0.1)
        self.assertEqual(event['event_id'], 'e2')
        self.assertIn('other', rt._acks)

    def test_next_event_timeout(self):
        rt, ws, _ = self.make([ready()])
        rt.open()
        with self.assertRaises(TimeoutError):
            rt.next_event(timeout=0.001)

    def test_closed_connection_reports_code(self):
        rt, ws, _ = self.make([ready(), FakeClosed(4401, 'token revoked')])
        rt.open()
        with self.assertRaises(RealtimeClosed) as ctx:
            rt.next_event(timeout=0.1)
        self.assertEqual(ctx.exception.code, 4401)
        self.assertIn('token revoked', ctx.exception.reason)

    def test_ping_waits_for_pong(self):
        rt, ws, _ = self.make([ready(), {'type': 'message.created', 'event_id': 'e1'}, {'type': 'pong'}])
        rt.open()
        self.assertTrue(rt.ping())
        self.assertEqual(ws.sent[-1]['type'], 'ping')
        self.assertEqual(rt.next_event()['event_id'], 'e1')

    def test_typing_and_context_manager_close(self):
        ack = {'type': 'ack', 'data': {'request_id': 'typing-1', 'ok': True}}
        rt, ws, _ = self.make([ready(), ack])
        with rt as opened:
            self.assertEqual(opened.session, {'user_id': 42})
            data = rt.typing('direct:2', True)
            self.assertTrue(data['ok'])
            self.assertEqual(ws.sent[-1], {
                'type': 'typing', 'conversation_key': 'direct:2', 'active': True,
                'request_id': 'typing-1',
            })
        self.assertTrue(ws.closed)

    def test_command_requires_open_connection(self):
        rt = RealtimeClient('ws://example/ws/v1/', 'token')
        with self.assertRaises(RealtimeClosed):
            rt.subscribe(['direct:2'])


if __name__ == '__main__':
    unittest.main()
