"""HTTP-клиент контракта Constanta API v1 (только стандартная библиотека).

Клиент не знает о Django: он работает с любым сервером, реализующим
`api/contracts/openapi.yaml` (Django или Go).
"""

from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .errors import ConstantaAPIError, ConstantaTransportError

DEFAULT_TIMEOUT = 30.0


def _ascii_token_allowed(ch):
    return ('A' <= ch <= 'Z') or ('a' <= ch <= 'z') or ('0' <= ch <= '9') or ch in '._:-'


def generate_client_key(prefix='client'):
    """Ключ идемпотентности 8-64 символа ``[A-Za-z0-9._:-]``."""
    safe = ''.join(ch for ch in str(prefix) if _ascii_token_allowed(ch))
    suffix = secrets.token_hex(12)
    # Случайный суффикс должен сохраняться целиком: иначе длинный префикс
    # вытесняет его при обрезке до 64 символов и ключи начинают повторяться.
    safe = safe[:64 - 1 - len(suffix)]
    if not safe:
        return f'ck-{suffix}'
    return f'{safe}-{suffix}'


class UrllibTransport:
    """Транспорт по умолчанию: ``urllib.request`` без зависимостей."""

    def request(self, method, url, *, headers=None, body=None, timeout=DEFAULT_TIMEOUT):
        request = urllib.request.Request(url, data=body, method=method)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
                return exc.code, dict(exc.headers.items()), body
            finally:
                exc.close()
        except urllib.error.URLError as exc:
            raise ConstantaTransportError(f'Не удалось выполнить запрос: {exc.reason}') from exc
        except TimeoutError as exc:
            raise ConstantaTransportError('Таймаут запроса к API') from exc
        except OSError as exc:
            raise ConstantaTransportError(f'Сетевая ошибка: {exc}') from exc


class ConstantaClient:
    """Базовый клиент JSON API (Bearer-токен, ``/api/v1/`` по умолчанию)."""

    prefix = '/api/v1'

    def __init__(self, base_url, token=None, *, transport=None, timeout=DEFAULT_TIMEOUT):
        if not base_url:
            raise ValueError('base_url обязателен')
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.transport = transport or UrllibTransport()
        self.timeout = timeout

    def _url(self, path, query=None):
        url = f'{self.base_url}{self.prefix}{path}'
        if query:
            params = {k: v for k, v in query.items() if v is not None}
            if params:
                url = f'{url}?{urllib.parse.urlencode(params)}'
        return url

    def request(self, method, path, *, query=None, json_body=None, headers=None):
        body = None
        request_headers = {'Accept': 'application/json'}
        if self.token:
            request_headers['Authorization'] = f'Bearer {self.token}'
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
            request_headers['Content-Type'] = 'application/json'
        if headers:
            request_headers.update(headers)
        status, response_headers, raw = self.transport.request(
            method,
            self._url(path, query),
            headers=request_headers,
            body=body,
            timeout=self.timeout,
        )
        if status >= 400:
            raise self._build_error(status, response_headers, raw)
        if status == 204 or not raw:
            return {}
        try:
            return json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConstantaTransportError(
                f'Ответ не является JSON (HTTP {status})'
            ) from exc

    @staticmethod
    def _build_error(status, headers, raw):
        code = f'http_{status}'
        message = f'HTTP {status}'
        details = None
        try:
            payload = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
            error = payload['error']
            code = error.get('code') or code
            message = error.get('message') or message
            details = error.get('details')
        retry_after = None
        for name, value in (headers or {}).items():
            if name.lower() == 'retry-after':
                retry_after = value
        return ConstantaAPIError(
            status, code, message, details, retry_after=retry_after
        )

    def get(self, path, **query):
        return self.request('GET', path, query=query or None)

    def post(self, path, body=None, **query):
        return self.request('POST', path, query=query or None, json_body=body or {})

    def patch(self, path, body=None):
        return self.request('PATCH', path, json_body=body or {})

    def delete(self, path):
        return self.request('DELETE', path)


class MessagingMixin:
    """Общие для пользователя и бота ручки сообщений/списков/уведомлений."""

    def me(self):
        return self.get('/me/')

    def users(self, query=''):
        payload = self.get('/users/', q=query or None)
        return payload.get('users', [])

    def conversations(self, active_conversation_key=None):
        return self.get(
            '/conversations/',
            active_conversation_key=active_conversation_key or None,
        )

    def conversation_items(self, active_conversation_key=None):
        return self.conversations(active_conversation_key).get('items', [])

    def send_message(self, conversation_key, content, *, client_key=None, reply_to_id=None):
        body = {'conversation_key': conversation_key, 'content': content}
        body['client_key'] = client_key or generate_client_key('msg')
        if reply_to_id:
            body['reply_to_id'] = reply_to_id
        return self.post('/messages/', body)

    def sync_messages(self, conversation_key, *, after=None, limit=None):
        return self.get(
            '/messages/sync/',
            conversation_key=conversation_key,
            after=after or None,
            limit=limit,
        )

    def history(self, conversation_key, *, before=None, limit=None):
        return self.get(
            '/messages/history/',
            conversation_key=conversation_key,
            before=before or None,
            limit=limit,
        )

    def delete_message(self, message_id):
        return self.delete(f'/messages/{message_id}/')

    def poll_notifications(self, *, since=None):
        return self.get('/notifications/poll/', since=since or None)

    def read_all_notifications(self):
        return self.post('/notifications/read-all/')


class UserClient(MessagingMixin, ConstantaClient):
    """Системное API ``/api/v1/``: пользователь и его устройства."""

    prefix = '/api/v1'

    @classmethod
    def login(
        cls,
        base_url,
        username,
        password,
        *,
        device_name='Python client',
        platform='python',
        scopes=None,
        expires_in_days=None,
        transport=None,
        timeout=DEFAULT_TIMEOUT,
    ):
        """Вход по паролю: возвращает ``(client, login_response)``."""
        body = {
            'username': username,
            'password': password,
            'device_name': device_name,
            'platform': platform,
        }
        if scopes:
            body['scopes'] = list(scopes)
        if expires_in_days is not None:
            body['expires_in_days'] = int(expires_in_days)
        anonymous = cls(base_url, transport=transport, timeout=timeout)
        payload = anonymous.post('/auth/login/', body)
        return (
            cls(base_url, payload['token'], transport=transport, timeout=timeout),
            payload,
        )

    def logout(self):
        return self.post('/auth/logout/')

    def devices(self):
        return self.get('/me/devices/')

    def create_device(self, name, platform='python', scopes=None):
        body = {'name': name, 'platform': platform}
        if scopes:
            body['scopes'] = list(scopes)
        return self.post('/me/devices/', body)

    def revoke_device(self, device_id):
        return self.delete(f'/me/devices/{device_id}/')

    def bots(self):
        return self.get('/me/bots/')

    def create_bot(self, username, display_name=None, bio=None):
        body = {'username': username}
        if display_name is not None:
            body['display_name'] = display_name
        if bio is not None:
            body['bio'] = bio
        return self.post('/me/bots/', body)

    def update_bot(self, bot_id, **fields):
        allowed = {k: v for k, v in fields.items() if k in {'display_name', 'bio', 'is_active'}}
        return self.patch(f'/me/bots/{bot_id}/', allowed)

    def rotate_bot_key(self, bot_id):
        return self.post(f'/me/bots/{bot_id}/rotate-key/')

    def delete_bot(self, bot_id):
        return self.delete(f'/me/bots/{bot_id}/')

    def create_channel_post(self, channel_id, content, *, client_key=None):
        body = {'content': content, 'client_key': client_key or generate_client_key('post')}
        return self.post(f'/channels/{channel_id}/posts/', body)


class BotClient(MessagingMixin, ConstantaClient):
    """Открытое API ``/openapi/v1/`` с ключом бота ``ct_...``."""

    prefix = '/openapi/v1'

    def create_channel_post(self, channel_id, content, *, client_key=None):
        body = {'content': content, 'client_key': client_key or generate_client_key('post')}
        return self.post(f'/channels/{channel_id}/posts/', body)
