"""Интеграция SDK и ботов с реальным Django API (через тестовый клиент)."""

import json
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase

from clients.bots.ai_agent import AIAgent, EchoProvider
from clients.bots.site_requests import SiteRequestNotifier
from clients.sdk import BotClient, UserClient

User = get_user_model()


class DjangoTestTransport:
    """Транспорт SDK поверх ``django.test.Client`` — без сокетов."""

    def __init__(self, django_client=None):
        self.client = django_client or Client()

    def request(self, method, url, *, headers=None, body=None, timeout=None):
        parsed = urlsplit(url)
        path = parsed.path + (f'?{parsed.query}' if parsed.query else '')
        kwargs = {}
        content_type = None
        for name, value in (headers or {}).items():
            lowered = name.lower()
            if lowered == 'content-type':
                content_type = value
            elif lowered == 'accept':
                kwargs['HTTP_ACCEPT'] = value
            else:
                kwargs['HTTP_' + name.upper().replace('-', '_')] = value
        if body:
            kwargs['data'] = body
            kwargs['content_type'] = content_type or 'application/json'
        response = self.client.generic(method.upper(), path, **kwargs)
        return (
            response.status_code,
            {key: value for key, value in response.headers.items()},
            response.content,
        )


class BotClientsIntegrationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.transport = DjangoTestTransport()
        self.alice = User.objects.create_user(
            username='alice', password='alice-pass-123'
        )

    def test_login_create_bot_chat_agent_and_site_requests(self):
        alice, login = UserClient.login(
            'http://testserver',
            'alice',
            'alice-pass-123',
            device_name='Laptop',
            platform='desktop',
            transport=self.transport,
        )
        self.assertTrue(login['token'].startswith('ctd_'))
        self.assertEqual(alice.me()['user']['id'], self.alice.id)

        created = alice.create_bot(
            'helper_bot', display_name='Helper', bio='Отвечает на заявки'
        )
        bot_id = created['bot']['id']
        bot_key = created['api_key']
        self.assertTrue(bot_key.startswith('ct_'))
        bot = BotClient('http://testserver', bot_key, transport=self.transport)
        self.assertEqual(bot.me()['bot']['id'], bot_id)

        # Пользователь пишет боту в личный чат.
        sent = alice.send_message(
            f'direct:{bot_id}', 'Привет, бот!', client_key='alice-to-bot-0001'
        )
        self.assertFalse(sent['replayed'])
        keys = [
            item['conversation_key'] for item in bot.conversation_items()
        ]
        self.assertIn(f'direct:{self.alice.id}', keys)
        page = bot.history(f'direct:{self.alice.id}')
        incoming = [m for m in page['messages'] if m['content'] == 'Привет, бот!']
        self.assertTrue(incoming)
        msg = incoming[-1]

        # ИИ-агент отвечает на событие, ответ доходит до пользователя.
        agent = AIAgent(bot, EchoProvider())
        event = {
            'type': 'message.created',
            'data': {
                'conversation_key': f'direct:{self.alice.id}',
                'message': msg,
            },
        }
        result = agent.handle_event(event)
        self.assertIsNotNone(result)
        self.assertFalse(result['replayed'])
        self.assertIsNone(agent.handle_event(event))

        sync = alice.sync_messages(f'direct:{bot_id}', after=sent['cursor'])
        replies = [m for m in sync['messages'] if m['content'].startswith('Эхо:')]
        self.assertTrue(replies)
        self.assertEqual(replies[0]['sender']['id'], bot_id)

        # Бот рассылает заявку с сайта; повтор идемпотентен.
        notifier = SiteRequestNotifier(bot, [f'direct:{self.alice.id}'])
        payload = {
            'id': 42,
            'name': 'Иван',
            'phone': '+7 900 000-00-00',
            'message': 'Хочу заказать',
        }
        delivery = notifier.notify(payload)
        self.assertEqual(delivery['failed'], 0)
        self.assertEqual(delivery['delivered'], 1)
        self.assertFalse(delivery['deliveries'][0]['replayed'])

        sync2 = alice.sync_messages(f'direct:{bot_id}', after=sync['cursor'])
        requests = [
            m for m in sync2['messages'] if 'Новая заявка с сайта' in m['content']
        ]
        self.assertTrue(requests)
        self.assertIn('Телефон: +7 900 000-00-00', requests[0]['content'])
        self.assertEqual(requests[0]['sender']['id'], bot_id)

        again = notifier.notify(payload)
        self.assertTrue(again['deliveries'][0]['replayed'])
        sync3 = alice.sync_messages(f'direct:{bot_id}', after=sync2['cursor'])
        self.assertFalse(
            [m for m in sync3['messages'] if 'Новая заявка с сайта' in m['content']]
        )
