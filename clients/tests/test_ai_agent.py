import io
import json
import threading
import unittest
from contextlib import redirect_stderr

from clients.bots.ai_agent import (
    AIAgent,
    AgentConfig,
    EchoProvider,
    OpenAICompatibleProvider,
    PollingRunner,
    ProviderError,
    build_parser,
    deterministic_client_key,
    main,
    run_realtime,
)
from clients.sdk import ConstantaTransportError


class FakeClosed(Exception):
    def __init__(self, code, reason=''):
        super().__init__(reason)
        self.code = code
        self.reason = reason


class FakeWebSocket:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout=None):
        if not self.frames:
            raise TimeoutError()
        frame = self.frames.pop(0)
        if isinstance(frame, Exception):
            raise frame
        return json.dumps(frame)

    def close(self):
        pass


class FakeAgentClient:
    token = 'ct_bot_token'

    def __init__(self):
        self.sent = []
        self.histories = {}
        self.history_calls = []
        self.items = []
        self.sync_pages = {}
        self.sync_calls = []
        self._next_id = 0

    def me(self):
        return {
            'bot': {'id': 42, 'username': 'helper_bot', 'display_name': 'Helper'},
            'owner': {'id': 1},
            'auth': {'kind': 'bot'},
        }

    def history(self, conversation_key, *, before=None, limit=None):
        self.history_calls.append({'conversation_key': conversation_key, 'limit': limit})
        messages = list(self.histories.get(conversation_key, []))
        return {
            'conversation_key': conversation_key,
            'messages': messages,
            'has_earlier': False,
            'earlier_cursor': None,
            'latest_cursor': 'cur-latest',
        }

    def send_message(self, conversation_key, content, *, client_key=None, reply_to_id=None):
        self._next_id += 1
        self.sent.append({
            'conversation_key': conversation_key,
            'content': content,
            'client_key': client_key,
            'reply_to_id': reply_to_id,
        })
        return {'message_id': f'reply-{self._next_id}', 'replayed': False}

    def conversation_items(self):
        return list(self.items)

    def sync_messages(self, conversation_key, *, after=None, limit=None):
        self.sync_calls.append({
            'conversation_key': conversation_key, 'after': after, 'limit': limit,
        })
        if self.sync_pages:
            return self.sync_pages.pop(conversation_key, {})
        return {'messages': [], 'cursor': after, 'has_more': False}


class RecordingProvider:
    def __init__(self):
        self.prompts = []

    def generate(self, messages):
        self.prompts.append(messages)
        return 'Ответ агента'


def message(mid, sender_id=7, content='Привет', kind='direct', **extra):
    data = {
        'id': mid,
        'kind': kind,
        'cursor': f'2026-12-20T10:00:00Z|{mid}',
        'sender': {'id': sender_id, 'username': f'user{sender_id}', 'display_name': f'User {sender_id}', 'avatar_url': ''},
        'content': content,
        'is_own': sender_id == 42,
        'is_mentioned': False,
        'can_delete': False,
    }
    data.update(extra)
    return data


def event_for(conversation_key, msg):
    return {
        'event_id': f'msg:{msg["id"]}:created',
        'type': 'message.created',
        'data': {'conversation_key': conversation_key, 'message': msg},
    }


class DeterministicKeyTests(unittest.TestCase):
    def test_uuid_key_short_enough(self):
        key = deterministic_client_key('ai-reply', '1b5c4f08-b576-4e98-826c-de8f0a1b2c3d')
        self.assertEqual(key, 'ai-reply-1b5c4f08-b576-4e98-826c-de8f0a1b2c3d')
        self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')

    def test_bad_identifier_hashed(self):
        key = deterministic_client_key('ai-reply', 'плохой id / 123')
        self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')
        self.assertTrue(key.startswith('ai-reply-'))
        self.assertEqual(key, deterministic_client_key('ai-reply', 'плохой id / 123'))

    def test_bad_or_long_prefix_is_sanitized(self):
        for prefix in ('плохой', 'p' * 100):
            with self.subTest(prefix=prefix):
                key = deterministic_client_key(prefix, 'id-1')
                self.assertRegex(key, r'^[A-Za-z0-9._:-]{8,64}$')
                self.assertEqual(key, deterministic_client_key(prefix, 'id-1'))


class AgentTests(unittest.TestCase):
    def make_agent(self, client=None, config=None, provider=None):
        client = client or FakeAgentClient()
        provider = provider or RecordingProvider()
        agent = AIAgent(client, provider, config=config)
        return agent, client, provider

    def test_direct_message_reply_and_dedupe(self):
        agent, client, provider = self.make_agent()
        client.histories['direct:7'] = [
            message('old-bot', sender_id=42, content='Старый ответ'),
            message('old-user', sender_id=7, content='Старый вопрос'),
        ]
        event = event_for('direct:7', message('m1', content='Как дела?'))
        result = agent.handle_event(event)
        self.assertEqual(result, {
            'conversation_key': 'direct:7',
            'in_reply_to': 'm1',
            'message_id': 'reply-1',
            'replayed': False,
        })
        self.assertEqual(len(client.sent), 1)
        sent = client.sent[0]
        self.assertEqual(sent['conversation_key'], 'direct:7')
        self.assertEqual(sent['content'], 'Ответ агента')
        self.assertEqual(sent['client_key'], 'ai-reply-m1')
        self.assertEqual(sent['reply_to_id'], 'm1')
        prompt = provider.prompts[0]
        self.assertEqual(prompt[0]['role'], 'system')
        self.assertEqual(prompt[1], {'role': 'assistant', 'content': 'Старый ответ'})
        self.assertEqual(prompt[2], {'role': 'user', 'content': 'Старый вопрос'})
        self.assertEqual(prompt[3], {'role': 'user', 'content': 'Как дела?'})
        self.assertEqual(client.history_calls[0]['limit'], 12)

        self.assertIsNone(agent.handle_event(event))
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(len(provider.prompts), 1)

    def test_group_requires_mention_or_is_mentioned(self):
        agent, client, provider = self.make_agent()
        ignored = event_for('group:g1', message('m1', kind='group', content='просто болтаем'))
        self.assertIsNone(agent.handle_event(ignored))
        mentioned = event_for('group:g1', message('m2', kind='group', content='@Helper_Bot помоги'))
        self.assertIsNotNone(agent.handle_event(mentioned))
        flagged = event_for('group:g1', message('m3', kind='group', content='без тега', is_mentioned=True))
        self.assertIsNotNone(agent.handle_event(flagged))
        self.assertEqual(len(client.sent), 2)
        self.assertEqual(provider.prompts[0][-1]['content'], 'User 7: @Helper_Bot помоги')

    def test_ignores_own_empty_channel_and_foreign_events(self):
        config = AgentConfig(allowed_conversations=('direct:7', 'group:g1'))
        agent, client, provider = self.make_agent(config=config)
        self.assertIsNone(agent.handle_event(event_for('direct:7', message('m1', sender_id=42))))
        self.assertIsNone(agent.handle_event(event_for('direct:7', message('m2', sender_id=7, content='   '))))
        self.assertIsNone(agent.handle_event(event_for('channel:c1', message('m3', kind='channel', is_mentioned=True))))
        self.assertIsNone(agent.handle_event(event_for('direct:99', message('m4'))))
        self.assertIsNone(agent.handle_event({'type': 'message.updated', 'data': {}}))
        self.assertIsNone(agent.handle_event('bad'))
        self.assertEqual(client.sent, [])
        self.assertEqual(provider.prompts, [])

    def test_history_failure_falls_back_to_current_message(self):
        class BrokenHistoryClient(FakeAgentClient):
            def history(self, *args, **kwargs):
                from clients.sdk import ConstantaAPIError
                raise ConstantaAPIError(500, 'internal_error', 'boom')

        agent, client, provider = self.make_agent(client=BrokenHistoryClient())
        result = agent.handle_event(event_for('direct:7', message('m1')))
        self.assertIsNotNone(result)
        self.assertEqual(provider.prompts[0][-1], {'role': 'user', 'content': 'Привет'})
        self.assertEqual(len(client.sent), 1)

    def test_provider_failure_contained_and_retried(self):
        class FlakyProvider:
            def __init__(self):
                self.calls = 0

            def generate(self, messages):
                self.calls += 1
                if self.calls == 1:
                    raise ProviderError('LLM недоступна')
                return 'Готово'

        provider = FlakyProvider()
        agent, client, _ = self.make_agent(provider=provider)
        event = event_for('direct:7', message('m1'))
        self.assertIsNone(agent.handle_event_safely(event))
        self.assertEqual(client.sent, [])
        result = agent.handle_event_safely(event)
        self.assertEqual(result['message_id'], 'reply-1')
        self.assertEqual(client.sent[0]['content'], 'Готово')
        self.assertEqual(provider.calls, 2)

    def test_empty_provider_reply_skipped(self):
        class EmptyProvider:
            def generate(self, messages):
                return '   '

        agent, client, _ = self.make_agent(provider=EmptyProvider())
        self.assertIsNone(agent.handle_event(event_for('direct:7', message('m1'))))
        self.assertEqual(client.sent, [])

    def test_reply_truncated_to_max_chars(self):
        class LongProvider:
            def generate(self, messages):
                return 'x' * 5000

        config = AgentConfig(max_reply_chars=100)
        agent, client, _ = self.make_agent(config=config, provider=LongProvider())
        agent.handle_event(event_for('direct:7', message('m1')))
        self.assertEqual(len(client.sent[0]['content']), 100)

    def test_prompt_history_limit_and_empty_messages(self):
        agent, client, provider = self.make_agent(config=AgentConfig(max_history=2))
        client.histories['direct:7'] = [
            message('old', sender_id=7, content='старое'),
        ]
        agent.handle_event(event_for('direct:7', message('m2', content='новое')))
        prompt = provider.prompts[0]
        # system + последние 2 сообщения (старое и текущее)
        self.assertEqual(len(prompt), 3)
        self.assertEqual(prompt[1]['content'], 'старое')
        self.assertEqual(prompt[2]['content'], 'новое')

    def test_identity_cached(self):
        agent, client, _ = self.make_agent()
        self.assertEqual(agent.identity()['id'], 42)
        self.assertIs(agent.identity(), agent.identity())

    def test_echo_provider(self):
        self.assertEqual(
            EchoProvider().generate([{'role': 'user', 'content': 'Привет'}]), 'Эхо: Привет'
        )


class PollingTests(unittest.TestCase):
    def test_prime_and_poll_new_messages_only(self):
        client = FakeAgentClient()
        client.items = [{'conversation_key': 'direct:7'}, {'conversation_key': 'group:g1'}]
        agent = AIAgent(client, RecordingProvider())
        runner = PollingRunner(agent, limit=10)
        runner.prime()
        self.assertEqual(runner.cursors, {'direct:7': 'cur-latest', 'group:g1': 'cur-latest'})
        self.assertEqual(len(client.sync_calls or []), 0)

        incoming = message('m1', sender_id=7, content='Новое')
        own = message('m2', sender_id=42, content='Мой ответ', is_own=True)
        client.sync_pages['direct:7'] = {
            'messages': [incoming, own], 'cursor': 'cur-new', 'has_more': False,
        }
        replies = runner.poll_once()
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]['in_reply_to'], 'm1')
        self.assertEqual(client.sync_calls[0], {'conversation_key': 'direct:7', 'after': 'cur-latest', 'limit': 10})
        self.assertEqual(runner.cursors['direct:7'], 'cur-new')
        self.assertEqual(sum(1 for item in client.sync_calls if item['conversation_key'] == 'group:g1'), 1)

    def test_poll_has_more_pages_and_new_conversation_primed(self):
        client = FakeAgentClient()
        client.items = [{'conversation_key': 'direct:7'}]
        agent = AIAgent(client, RecordingProvider())
        runner = PollingRunner(agent, limit=5)
        runner.cursors = {'direct:7': 'cur0'}
        client.sync_pages['direct:7'] = {
            'messages': [message('m1', content='раз')], 'cursor': 'cur1', 'has_more': False,
        }
        runner.poll_once()
        client.sync_pages['direct:7'] = {
            'messages': [message('m2', content='два')], 'cursor': 'cur2', 'has_more': True,
        }
        runner.poll_once()
        self.assertIn(
            {'conversation_key': 'direct:7', 'after': 'cur1', 'limit': 5},
            client.sync_calls,
        )
        self.assertIn(
            {'conversation_key': 'direct:7', 'after': 'cur2', 'limit': 5},
            client.sync_calls,
        )
        self.assertEqual(runner.cursors['direct:7'], 'cur2')

        client.items.append({'conversation_key': 'direct:8'})
        runner.poll_once()
        self.assertEqual(runner.cursors['direct:8'], 'cur-latest')
        self.assertEqual(len(client.sent), 2)

    def test_poll_handles_sync_error_without_crash(self):
        class ErrorClient(FakeAgentClient):
            def sync_messages(self, *args, **kwargs):
                from clients.sdk import ConstantaAPIError
                raise ConstantaAPIError(500, 'internal_error', 'boom')

        client = ErrorClient()
        client.items = [{'conversation_key': 'direct:7'}]
        agent = AIAgent(client, RecordingProvider())
        runner = PollingRunner(agent)
        runner.cursors = {'direct:7': 'cur0'}
        with self.assertRaises(Exception):
            runner.poll_once()


class RealtimeRunnerTests(unittest.TestCase):
    def test_realtime_subscribes_and_handles_event_then_stops(self):
        client = FakeAgentClient()
        client.items = [{'conversation_key': 'direct:7'}]
        stop = threading.Event()

        class StopProvider:
            def generate(self, messages):
                stop.set()
                return 'Ответ'

        agent = AIAgent(client, StopProvider())
        frames = [
            {'type': 'session.ready', 'data': {'user_id': 42}},
            {'type': 'ack', 'data': {'request_id': 'sub-1', 'ok': True, 'subscriptions': []}},
            event_for('direct:7', message('m1')),
        ]
        ws = FakeWebSocket(frames)

        def connector(url, headers, timeout):
            return ws

        run_realtime(agent, 'ws://test/ws/v1/', stop_event=stop, connector=connector, reconnect_delay=0.01)
        self.assertTrue(ws.sent[0]['type'] == 'subscribe')
        self.assertEqual(ws.sent[0]['conversation_keys'], ['direct:7'])
        self.assertIsNone(ws.sent[0]['after_event_id'])
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0]['content'], 'Ответ')

    def test_realtime_auth_close_stops_loop(self):
        client = FakeAgentClient()
        client.items = [{'conversation_key': 'direct:7'}]
        agent = AIAgent(client, RecordingProvider())
        ws = FakeWebSocket([
            {'type': 'session.ready', 'data': {}},
            FakeClosed(4401, 'token revoked'),
        ])

        def connector(url, headers, timeout):
            return ws

        # Не должен зависнуть: при 4401 цикл завершается сразу.
        run_realtime(agent, 'ws://test/ws/v1/', connector=connector, reconnect_delay=0.01)
        self.assertEqual(client.sent, [])

    def test_resync_required_triggers_catch_up(self):
        client = FakeAgentClient()
        client.items = [{'conversation_key': 'direct:7'}]
        stop = threading.Event()

        class StopProvider:
            def generate(self, messages):
                stop.set()
                return 'Ответ'

        agent = AIAgent(client, StopProvider())
        client.sync_pages['direct:7'] = {
            'messages': [message('m0', content='Пропущенное')],
            'cursor': 'cur1', 'has_more': False,
        }
        frames = [
            {'type': 'session.ready', 'data': {}},
            {'type': 'ack', 'data': {'request_id': 'sub-1', 'ok': True, 'subscriptions': [
                {'conversation_key': 'direct:7', 'resync_required': True},
            ]}},
        ]
        ws = FakeWebSocket(frames)

        def connector(url, headers, timeout):
            return ws

        run_realtime(agent, 'ws://test/ws/v1/', stop_event=stop, connector=connector, reconnect_delay=0.01)
        self.assertEqual(client.sent[0]['reply_to_id'], 'm0')


class OpenAIProviderTests(unittest.TestCase):
    def test_generate_success_and_request_shape(self):
        calls = []

        class Transport:
            def request(self, method, url, *, headers=None, body=None, timeout=None):
                calls.append((method, url, headers, json.loads(body), timeout))
                payload = {'choices': [{'message': {'content': ' Привет!'}}]}
                return 200, {}, json.dumps(payload).encode()

        provider = OpenAICompatibleProvider(
            'http://llm.local/v1', 'secret', 'qwen', transport=Transport(), timeout=5,
        )
        result = provider.generate([{'role': 'user', 'content': 'hi'}])
        self.assertEqual(result, 'Привет!')
        method, url, headers, body, timeout = calls[0]
        self.assertEqual(method, 'POST')
        self.assertEqual(url, 'http://llm.local/v1/chat/completions')
        self.assertEqual(headers['Authorization'], 'Bearer secret')
        self.assertEqual(body['model'], 'qwen')
        self.assertEqual(body['messages'], [{'role': 'user', 'content': 'hi'}])
        self.assertEqual(timeout, 5)

    def test_generate_errors(self):
        with self.assertRaises(ValueError):
            OpenAICompatibleProvider('', '', 'm')
        with self.assertRaises(ValueError):
            OpenAICompatibleProvider('http://x', '', '')

        class Transport:
            def __init__(self, result):
                self.result = result

            def request(self, *args, **kwargs):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        provider = OpenAICompatibleProvider('http://x', '', 'm', transport=Transport((500, {}, b'boom')))
        with self.assertRaises(ProviderError):
            provider.generate([])
        provider = OpenAICompatibleProvider('http://x', '', 'm', transport=Transport((200, {}, b'not json')))
        with self.assertRaises(ProviderError):
            provider.generate([])
        provider = OpenAICompatibleProvider('http://x', '', 'm', transport=Transport((200, {}, b'{"choices": []}')))
        with self.assertRaises(ProviderError):
            provider.generate([])
        provider = OpenAICompatibleProvider(
            'http://x', '', 'm', transport=Transport(ConstantaTransportError('нет сети'))
        )
        with self.assertRaises(ProviderError):
            provider.generate([])


class CliTests(unittest.TestCase):
    def test_parser(self):
        parser = build_parser()
        args = parser.parse_args(['--provider', 'echo', '--conversations', 'direct:1, direct:2'])
        self.assertEqual(args.provider, 'echo')
        self.assertEqual(args.conversations, 'direct:1, direct:2')

    def test_main_errors(self):
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['--token', '']), 2)
        self.assertIn('токен', err.getvalue())
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(['--token', 'ct_x', '--provider', 'openai']), 2)
        self.assertIn('провайдер', err.getvalue().lower())


if __name__ == '__main__':
    unittest.main()
