"""ИИ-агент в чате Constanta.

Бот слушает новые сообщения (WebSocket ``/ws/v1/`` или опрос
``/openapi/v1/messages/sync/``), отвечает в личных чатах и в группах при
упоминании ``@username``, хранит контекст последних сообщений и отправляет
ответ с детерминированным ``client_key`` (повтор не создаёт дубль).

Провайдер по умолчанию — ``echo`` (демо без внешних сервисов). Для настоящей
модели используется OpenAI-совместимый ``/chat/completions`` (Ollama, vLLM и т.п.).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass

from clients.bots.common import configure_logging, split_csv
from clients.sdk import (
    BotClient,
    ConstantaError,
    ConstantaTransportError,
    RealtimeClient,
    RealtimeClosed,
    RealtimeError,
)
from clients.sdk.http import UrllibTransport

DEFAULT_SYSTEM_PROMPT = (
    'Ты — полезный ИИ-ассистент в мессенджере Constanta. '
    'Отвечай кратко и по делу, на языке собеседника.'
)


class ProviderError(Exception):
    """Ошибка обращения к LLM."""


class EchoProvider:
    """Локальный провайдер для демонстрации и тестов."""

    def generate(self, messages):
        last = ''
        for item in reversed(messages):
            if item.get('role') == 'user':
                last = item.get('content', '')
                break
        return f'Эхо: {last}'


class OpenAICompatibleProvider:
    """Провайдер для OpenAI-совместимого ``POST /chat/completions``."""

    def __init__(
        self,
        base_url,
        api_key='',
        model='',
        *,
        timeout=60.0,
        temperature=0.3,
        transport=None,
    ):
        if not base_url:
            raise ValueError('Нужен base_url LLM-сервиса')
        if not model:
            raise ValueError('Нужна модель LLM')
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key or ''
        self.model = model
        self.timeout = timeout
        self.temperature = temperature
        self.transport = transport or UrllibTransport()

    @property
    def url(self):
        return f'{self.base_url}/chat/completions'

    def generate(self, messages):
        body = json.dumps(
            {
                'model': self.model,
                'messages': messages,
                'temperature': self.temperature,
            },
            ensure_ascii=False,
        ).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        try:
            status, response_headers, raw = self.transport.request(
                'POST', self.url, headers=headers, body=body, timeout=self.timeout
            )
        except ConstantaTransportError as exc:
            raise ProviderError(str(exc)) from exc
        if status >= 400:
            snippet = raw.decode('utf-8', errors='replace')[:300]
            raise ProviderError(f'LLM вернул HTTP {status}: {snippet}')
        try:
            payload = json.loads(raw.decode('utf-8'))
            content = payload['choices'][0]['message']['content']
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError('Некорректный ответ LLM') from exc
        return str(content or '').strip()


def _ascii_token(text):
    return ''.join(
        ch for ch in str(text)
        if ('A' <= ch <= 'Z') or ('a' <= ch <= 'z') or ('0' <= ch <= '9') or ch in '._:-'
    )


def deterministic_client_key(prefix, identifier):
    """Стабильный ключ идемпотентности из префикса и идентификатора."""
    safe = _ascii_token(f'{prefix}-{identifier}')
    if 8 <= len(safe) <= 64:
        return safe
    digest = hashlib.sha256(f'{prefix}:{identifier}'.encode('utf-8')).hexdigest()[:40]
    safe_prefix = _ascii_token(prefix)
    if not safe_prefix:
        return digest
    max_prefix = 64 - 1 - len(digest)
    return f'{safe_prefix[:max_prefix]}-{digest}'


@dataclass
class AgentConfig:
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    max_history: int = 12
    max_reply_chars: int = 2000
    allowed_conversations: tuple = ()
    remember_limit: int = 2048


class AIAgent:
    """Логика агента: когда отвечать, что помнить и как отвечать."""

    def __init__(self, client, provider, *, config=None, logger=None):
        self.client = client
        self.provider = provider
        self.config = config or AgentConfig()
        self.logger = logger or logging.getLogger(__name__)
        self._identity = None
        self._seen = OrderedDict()

    def identity(self):
        if self._identity is None:
            payload = self.client.me()
            info = payload.get('bot') or payload.get('user') or {}
            if not info.get('id'):
                raise RuntimeError('Не удалось определить аккаунт бота из /me/')
            self._identity = {
                'id': info['id'],
                'username': info.get('username') or '',
                'display_name': info.get('display_name') or info.get('username') or '',
            }
        return self._identity

    def is_allowed(self, conversation_key):
        allowed = self.config.allowed_conversations
        return not allowed or conversation_key in allowed

    def _already_handled(self, message_id):
        return message_id in self._seen

    def _remember(self, message_id):
        if not message_id:
            return
        self._seen[message_id] = True
        while len(self._seen) > max(1, self.config.remember_limit):
            self._seen.popitem(last=False)

    def should_respond(self, message, conversation_key=None):
        if not isinstance(message, dict):
            return False
        if conversation_key and not self.is_allowed(conversation_key):
            return False
        sender = message.get('sender') or {}
        if sender.get('id') == self.identity()['id'] or message.get('is_own'):
            return False
        content = (message.get('content') or '').strip()
        if not content:
            return False
        kind = message.get('kind')
        if kind == 'direct':
            return True
        if kind == 'group':
            if message.get('is_mentioned'):
                return True
            username = self.identity()['username']
            return bool(username) and f'@{username}'.lower() in content.lower()
        # Посты каналов пишут администраторы, а не собеседники: не встреваем.
        return False

    def _history_messages(self, conversation_key, current_message):
        messages = []
        try:
            page = self.client.history(conversation_key, limit=self.config.max_history)
            messages = list(page.get('messages') or [])
            if current_message.get('id'):
                messages = [
                    m for m in messages if m.get('id') != current_message.get('id')
                ]
            messages.append(current_message)
        except ConstantaError as exc:
            self.logger.warning('Не удалось загрузить историю %s: %s', conversation_key, exc)
            messages = [current_message]
        return messages

    def build_prompt_messages(self, conversation_key, current_message):
        messages = self._history_messages(conversation_key, current_message)
        limit = max(1, int(self.config.max_history))
        kind = current_message.get('kind')
        chat = [{'role': 'system', 'content': self.config.system_prompt}]
        map_roles = {'system': 'system', 'user': 'user', 'assistant': 'assistant'}
        for item in messages[-limit:]:
            content = (item.get('content') or '').strip()
            if not content:
                continue
            sender = item.get('sender') or {}
            if sender.get('id') == self.identity()['id']:
                role, text = 'assistant', content
            else:
                role = 'user'
                name = sender.get('display_name') or sender.get('username') or 'Пользователь'
                text = content if kind == 'direct' else f'{name}: {content}'
            chat.append({'role': map_roles.get(role, 'user'), 'content': text})
        return chat

    def handle_event(self, event):
        if not isinstance(event, dict) or event.get('type') != 'message.created':
            return None
        data = event.get('data') or {}
        message = data.get('message') or {}
        message_id = message.get('id') or data.get('message_id')
        conversation_key = data.get('conversation_key') or ''
        if not message_id or not conversation_key:
            return None
        if not self.is_allowed(conversation_key):
            return None
        if self._already_handled(message_id):
            return None
        if not self.should_respond(message, conversation_key):
            return None
        prompt = self.build_prompt_messages(conversation_key, message)
        reply = (self.provider.generate(prompt) or '').strip()
        if not reply:
            return None
        reply = reply[: max(1, int(self.config.max_reply_chars))]
        client_key = deterministic_client_key('ai-reply', message_id)
        response = self.client.send_message(
            conversation_key,
            reply,
            client_key=client_key,
            reply_to_id=message_id,
        )
        self._remember(message_id)
        result = {
            'conversation_key': conversation_key,
            'in_reply_to': message_id,
            'message_id': response.get('message_id'),
            'replayed': bool(response.get('replayed')),
        }
        self.logger.info(
            'Ответ в %s на %s -> %s', conversation_key, message_id, result['message_id']
        )
        return result

    def handle_event_safely(self, event):
        try:
            return self.handle_event(event)
        except Exception as exc:  # noqa: BLE001 - агент не должен падать от одного события
            self.logger.exception('Ошибка обработки события: %s', exc)
            return None


def _latest_cursor(agent, conversation_key, logger):
    try:
        page = agent.client.history(conversation_key, limit=1)
    except ConstantaError as exc:
        logger.warning('Не удалось получить курсор %s: %s', conversation_key, exc)
        return None
    return page.get('latest_cursor')


def _event_from_message(conversation_key, message):
    return {
        'type': 'message.created',
        'data': {'conversation_key': conversation_key, 'message': message},
    }


class PollingRunner:
    """Запасной режим доставки событий: опрос ``messages/sync``."""

    def __init__(self, agent, *, interval=2.0, limit=50, logger=None):
        self.agent = agent
        self.interval = interval
        self.limit = limit
        self.logger = logger or logging.getLogger(__name__)
        self.cursors = {}

    def prime(self):
        """Запоминает текущие курсоры, чтобы не отвечать на старую переписку."""
        for item in self.agent.client.conversation_items():
            key = item.get('conversation_key')
            if key and key not in self.cursors:
                self.cursors[key] = _latest_cursor(self.agent, key, self.logger)

    def poll_once(self):
        replies = []
        for item in self.agent.client.conversation_items():
            key = item.get('conversation_key')
            if not key:
                continue
            if key not in self.cursors:
                self.cursors[key] = _latest_cursor(self.agent, key, self.logger)
                continue
            after = self.cursors.get(key)
            if after is None:
                # Курсор ещё не известен (например, история была недоступна):
                # не тянем хвост чата, чтобы не отвечать на старую переписку.
                latest = _latest_cursor(self.agent, key, self.logger)
                if latest:
                    self.cursors[key] = latest
                continue
            for _ in range(10):
                page = self.agent.client.sync_messages(key, after=after, limit=self.limit)
                messages = page.get('messages') or []
                for message in messages:
                    result = self.agent.handle_event_safely(
                        _event_from_message(key, message)
                    )
                    if result:
                        replies.append(result)
                new_cursor = page.get('cursor')
                if not messages:
                    if new_cursor:
                        self.cursors[key] = new_cursor
                    break
                if new_cursor:
                    self.cursors[key] = new_cursor
                elif messages[-1].get('cursor'):
                    self.cursors[key] = messages[-1]['cursor']
                after = self.cursors.get(key)
                if not page.get('has_more'):
                    break
        return replies

    def run_forever(self, stop_event=None):
        self.prime()
        while not (stop_event and stop_event.is_set()):
            try:
                self.poll_once()
            except ConstantaError as exc:
                self.logger.warning('Опрос не удался: %s', exc)
            except Exception as exc:  # noqa: BLE001 - цикл не должен падать
                self.logger.exception('Ошибка цикла опроса: %s', exc)
            if stop_event:
                stop_event.wait(self.interval)
            else:
                time.sleep(self.interval)


def _catch_up(agent, conversation_key, cursor, logger):
    if cursor is None:
        cursor = _latest_cursor(agent, conversation_key, logger)
    for _ in range(10):
        page = agent.client.sync_messages(conversation_key, after=cursor, limit=50)
        messages = page.get('messages') or []
        for message in messages:
            agent.handle_event_safely(_event_from_message(conversation_key, message))
        new_cursor = page.get('cursor') or (
            messages[-1].get('cursor') if messages else cursor
        )
        if not messages or not page.get('has_more'):
            return new_cursor
        cursor = new_cursor
    return cursor


def run_realtime(
    agent,
    ws_url,
    *,
    stop_event=None,
    connector=None,
    reconnect_delay=1.0,
    max_delay=30.0,
    logger=None,
):
    """Подключение к ``/ws/v1/`` с переподключением и resume."""
    logger = logger or logging.getLogger(__name__)
    delay = reconnect_delay
    last_event_id = None
    cursors = {}
    while not (stop_event and stop_event.is_set()):
        try:
            keys = [
                item['conversation_key']
                for item in agent.client.conversation_items()
                if item.get('conversation_key')
            ]
        except ConstantaError as exc:
            logger.warning('Не удалось получить список чатов: %s', exc)
            keys = []
        if not keys:
            if stop_event:
                stop_event.wait(reconnect_delay)
            else:
                time.sleep(reconnect_delay)
            continue
        try:
            with RealtimeClient(ws_url, agent.client.token, connector=connector) as rt:
                ack = rt.subscribe(keys, after_event_id=last_event_id)
                delay = reconnect_delay
                logger.info('Подписан на чаты: %s', ', '.join(keys))
                for subscription in ack.get('subscriptions') or []:
                    key = subscription.get('conversation_key')
                    if subscription.get('resync_required') and key:
                        logger.warning('Нужен resync для %s', key)
                        cursors[key] = _catch_up(
                            agent, key, cursors.get(key), logger
                        )
                while not (stop_event and stop_event.is_set()):
                    try:
                        event = rt.next_event(timeout=1.0)
                    except TimeoutError:
                        continue
                    if event.get('event_id'):
                        last_event_id = event['event_id']
                    if event.get('type') == 'message.created':
                        data = event.get('data') or {}
                        key = data.get('conversation_key')
                        cursor = (data.get('message') or {}).get('cursor')
                        if key and cursor:
                            cursors[key] = cursor
                    agent.handle_event_safely(event)
        except RealtimeClosed as exc:
            logger.warning('Realtime закрыт: %s', exc)
            if exc.code in (4401, 4403):
                return
        except RealtimeError as exc:
            logger.warning('Ошибка realtime: %s', exc)
        except Exception as exc:  # noqa: BLE001 - переподключение важнее падения
            logger.exception('Ошибка realtime-цикла: %s', exc)
        if stop_event:
            stop_event.wait(delay)
        else:
            time.sleep(delay)
        delay = min(delay * 2, max_delay)


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m clients.bots.ai_agent',
        description='ИИ-агент в чате Constanta',
    )
    parser.add_argument(
        '--base-url',
        default=os.environ.get('CONSTANTA_API_URL', 'http://127.0.0.1:8000'),
    )
    parser.add_argument(
        '--token',
        default=os.environ.get('CONSTANTA_BOT_TOKEN', ''),
        help='API-ключ бота ct_... (или CONSTANTA_BOT_TOKEN)',
    )
    parser.add_argument(
        '--ws-url', default=os.environ.get('CONSTANTA_WS_URL', '')
    )
    parser.add_argument(
        '--mode',
        choices=('auto', 'ws', 'poll'),
        default=os.environ.get('AI_AGENT_MODE', 'auto'),
    )
    parser.add_argument(
        '--provider',
        choices=('echo', 'openai'),
        default=os.environ.get('AI_AGENT_PROVIDER', 'echo'),
    )
    parser.add_argument(
        '--ai-base-url', default=os.environ.get('AI_BASE_URL', '')
    )
    parser.add_argument(
        '--ai-api-key', default=os.environ.get('AI_API_KEY', '')
    )
    parser.add_argument('--model', default=os.environ.get('AI_MODEL', ''))
    parser.add_argument(
        '--system-prompt', default=os.environ.get('AI_SYSTEM_PROMPT', '')
    )
    parser.add_argument(
        '--conversations',
        default=os.environ.get('AI_AGENT_CONVERSATIONS', ''),
        help='белый список conversation_key через запятую (пусто — все доступные)',
    )
    parser.add_argument(
        '--history', type=int, default=int(os.environ.get('AI_AGENT_HISTORY', '12'))
    )
    parser.add_argument(
        '--poll-interval',
        type=float,
        default=float(os.environ.get('AI_AGENT_POLL_INTERVAL', '2')),
    )
    parser.add_argument(
        '--log-level', default=os.environ.get('AI_AGENT_LOG_LEVEL', 'INFO')
    )
    return parser


def build_provider(args):
    if args.provider == 'echo':
        return EchoProvider()
    return OpenAICompatibleProvider(
        args.ai_base_url, args.ai_api_key, args.model
    )


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level)
    logger = logging.getLogger('ai_agent_bot')
    if not args.token:
        print('Не задан токен бота (--token или CONSTANTA_BOT_TOKEN)', file=sys.stderr)
        return 2
    try:
        provider = build_provider(args)
    except ValueError as exc:
        print(f'Ошибка провайдера: {exc}', file=sys.stderr)
        return 2
    config = AgentConfig(
        system_prompt=args.system_prompt or DEFAULT_SYSTEM_PROMPT,
        max_history=max(1, args.history),
        allowed_conversations=tuple(split_csv(args.conversations)),
    )
    agent = AIAgent(BotClient(args.base_url, args.token), provider, config=config)
    try:
        identity = agent.identity()
    except ConstantaError as exc:
        print(f'Не удалось авторизоваться ботом: {exc}', file=sys.stderr)
        return 1
    logger.info('Бот @%s (id=%s) запущен', identity['username'], identity['id'])
    use_ws = args.mode == 'ws' or (args.mode == 'auto' and bool(args.ws_url))
    if use_ws:
        if not args.ws_url:
            print('Для режима ws нужен --ws-url', file=sys.stderr)
            return 2
        try:
            run_realtime(agent, args.ws_url, logger=logger)
        except KeyboardInterrupt:
            logger.info('Остановка')
    else:
        runner = PollingRunner(agent, interval=args.poll_interval, logger=logger)
        try:
            runner.run_forever()
        except KeyboardInterrupt:
            logger.info('Остановка')
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
