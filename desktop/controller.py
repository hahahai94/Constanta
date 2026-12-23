"""Логика десктоп-клиента без GUI.

Работает поверх ``clients.sdk.UserClient`` (контракт ``/api/v1/``) и не
зависит от Django/Tkinter, поэтому покрывается обычными unit-тестами.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
from collections import OrderedDict
from dataclasses import asdict, dataclass, fields

from clients.sdk import (
    ConstantaAPIError,
    ConstantaError,
    UserClient,
    generate_client_key,
)

DEFAULT_BASE_URL = 'http://127.0.0.1:8000'
DEFAULT_CONFIG_PATH = os.path.join('~', '.constanta-desktop.json')
CONFIG_ENV = 'CONSTANTA_DESKTOP_CONFIG'
BASE_URL_ENV = 'CONSTANTA_API_URL'
DEFAULT_TIMEOUT = 15.0

logger = logging.getLogger(__name__)


class DesktopError(Exception):
    """Базовая ошибка десктоп-клиента."""


class NotAuthenticated(DesktopError):
    """Нет активной сессии: нужно войти."""


class SessionExpired(DesktopError):
    """Сохранённый токен больше не действует."""


def is_auth_error(exc):
    """401 от API — токен истёк, отозван или неверен."""
    return isinstance(exc, ConstantaAPIError) and exc.status == 401


def default_device_name():
    hostname = ''
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ''
    name = f'Constanta Desktop ({hostname})' if hostname else 'Constanta Desktop'
    return name[:100]


def default_config_path():
    path = os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH
    return os.path.abspath(os.path.expanduser(path))


@dataclass
class DesktopConfig:
    """Настройки клиента, сохраняемые между запусками."""

    base_url: str = DEFAULT_BASE_URL
    token: str = ''
    username: str = ''
    user_id: int | None = None
    display_name: str = ''
    device_id: str = ''
    last_conversation: str = ''
    poll_limit: int = 50

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, raw):
        if not isinstance(raw, dict):
            return cls()
        names = {item.name for item in fields(cls)}
        data = {key: value for key, value in raw.items() if key in names}
        base_url = data.get('base_url')
        config = cls(base_url=base_url.strip().rstrip('/') if isinstance(base_url, str) and base_url.strip() else DEFAULT_BASE_URL)
        for key in ('token', 'username', 'display_name', 'device_id', 'last_conversation'):
            value = data.get(key)
            if isinstance(value, str):
                setattr(config, key, value)
        user_id = data.get('user_id')
        if isinstance(user_id, int) and not isinstance(user_id, bool):
            config.user_id = user_id
        poll_limit = data.get('poll_limit')
        if isinstance(poll_limit, int) and not isinstance(poll_limit, bool) and poll_limit > 0:
            config.poll_limit = min(poll_limit, 200)
        return config


class ConfigStore:
    """Чтение/запись JSON-конфига (права 0600 на POSIX)."""

    def __init__(self, path=None):
        self.path = path or default_config_path()

    def exists(self):
        return os.path.isfile(self.path)

    def load(self):
        if not self.exists():
            return DesktopConfig()
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                raw = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning('Не удалось прочитать конфиг %s: %s', self.path, exc)
            return DesktopConfig()
        return DesktopConfig.from_dict(raw)

    def save(self, config, *, include_token=True):
        data = config.to_dict()
        if not include_token:
            data['token'] = ''
        directory = os.path.dirname(os.path.abspath(self.path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
        # Не используем tempfile.mkstemp: на Windows при отказе доступа к
        # каталогу он перебирает до 10 тысяч имён и окно «зависает».
        temp_path = None
        fd = None
        basename = os.path.basename(self.path)
        for _ in range(8):
            candidate = os.path.join(
                directory or '.',
                f'.{basename}.{secrets.token_hex(8)}.tmp',
            )
            try:
                fd = os.open(
                    candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                continue
            temp_path = candidate
            break
        if fd is None or temp_path is None:
            raise PermissionError(f'Не удалось создать временный файл в {directory}')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
            try:
                os.chmod(temp_path, 0o600)
            except OSError:
                pass
            os.replace(temp_path, self.path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise


class DesktopController:
    """Состояние и действия десктоп-клиента: вход, чаты, история, отправка."""

    def __init__(
        self,
        *,
        config=None,
        store=None,
        client=None,
        transport=None,
        timeout=DEFAULT_TIMEOUT,
    ):
        self.store = store or ConfigStore()
        self.config = config if config is not None else self.store.load()
        self.timeout = timeout
        self.transport = transport
        self.client = client
        self.conversations = OrderedDict()
        self.messages = {}
        self.cursors = {}
        self.history_state = {}
        self.active_key = ''
        self._remember = True
        if self.client is None and self.config.token:
            self.client = self._build_client(self.config.base_url, self.config.token)

    # --- служебное -------------------------------------------------------
    def _build_client(self, base_url, token):
        return UserClient(
            base_url, token, transport=self.transport, timeout=self.timeout
        )

    def _ensure_client(self):
        if self.client is None or not self.config.token:
            raise NotAuthenticated('Нужно войти в аккаунт')
        return self.client

    def _reset_state(self):
        self.conversations.clear()
        self.messages.clear()
        self.cursors.clear()
        self.history_state.clear()
        self.active_key = ''

    def _save_config(self, *, include_token=True):
        try:
            self.store.save(self.config, include_token=include_token)
        except OSError as exc:
            logger.warning(
                'Не удалось сохранить конфиг %s: %s', self.store.path, exc
            )

    @property
    def logged_in(self):
        return self.client is not None and bool(self.config.token)

    @property
    def unread_total(self):
        return sum(int(item.get('unread_count') or 0) for item in self.conversations.values())

    def profile(self):
        return {
            'id': self.config.user_id,
            'username': self.config.username,
            'display_name': self.config.display_name or self.config.username,
        }

    def conversation_list(self):
        return list(self.conversations.values())

    def conversation(self, conversation_key):
        return self.conversations.get(conversation_key)

    # --- сессия ----------------------------------------------------------
    def login(
        self,
        username,
        password,
        *,
        base_url=None,
        device_name=None,
        platform='desktop',
        remember=True,
        scopes=None,
        expires_in_days=None,
    ):
        username = (username or '').strip()
        if not username:
            raise ValueError('Введите логин')
        if not password:
            raise ValueError('Введите пароль')
        url = (base_url or self.config.base_url or DEFAULT_BASE_URL).strip().rstrip('/')
        if not url:
            raise ValueError('Укажите адрес сервера')
        device = (device_name or default_device_name()).strip()[:100]
        client, payload = UserClient.login(
            url,
            username,
            password,
            device_name=device or default_device_name(),
            platform=platform or 'desktop',
            scopes=scopes,
            expires_in_days=expires_in_days,
            transport=self.transport,
            timeout=self.timeout,
        )
        user = payload.get('user') or {}
        device_info = payload.get('device') or {}
        self.client = client
        self.config.base_url = url
        self.config.token = payload.get('token') or client.token or ''
        self.config.username = user.get('username') or username
        self.config.user_id = user.get('id') if isinstance(user.get('id'), int) else None
        self.config.display_name = user.get('display_name') or self.config.username
        self.config.device_id = device_info.get('id') or ''
        self._remember = bool(remember)
        self._reset_state()
        if self._remember:
            self._save_config()
        elif self.store.exists():
            # Не оставляем старый токен на диске, если вход без запоминания.
            self._save_config(include_token=False)
        return self.profile()

    def restore(self):
        """Проверяет сохранённый токен через ``/me/``."""
        if not self.config.token:
            return False
        client = self._ensure_client()
        try:
            payload = client.me()
        except ConstantaAPIError as exc:
            if is_auth_error(exc):
                self.forget_session()
                raise SessionExpired('Сессия истекла, войдите заново') from exc
            raise
        self._apply_profile(payload)
        if self._remember:
            self._save_config()
        return True

    def refresh_profile(self):
        payload = self._ensure_client().me()
        self._apply_profile(payload)
        return self.profile()

    def _apply_profile(self, payload):
        user = (payload or {}).get('user') or {}
        auth = (payload or {}).get('auth') or {}
        if user.get('username'):
            self.config.username = user['username']
        if isinstance(user.get('id'), int):
            self.config.user_id = user['id']
        self.config.display_name = user.get('display_name') or self.config.username
        if auth.get('device_id'):
            self.config.device_id = auth['device_id']

    def forget_session(self):
        """Забывает токен и локальное состояние (без запроса к серверу)."""
        self.client = None
        self.config.token = ''
        self.config.user_id = None
        self.config.display_name = ''
        self.config.device_id = ''
        self._reset_state()
        if self.store.exists():
            self._save_config(include_token=False)

    def logout(self):
        """Отзывает токен на сервере (best effort) и очищает сессию."""
        revoked = True
        if self.client is not None and self.config.token:
            try:
                self.client.logout()
            except ConstantaError as exc:
                logger.warning('Не удалось отозвать токен на сервере: %s', exc)
                revoked = False
        self.forget_session()
        return revoked

    # --- чаты и история --------------------------------------------------
    def refresh_conversations(self, active_conversation_key=None):
        client = self._ensure_client()
        active = active_conversation_key or self.active_key or None
        items = client.conversation_items(active)
        fresh = OrderedDict()
        for item in items or []:
            key = item.get('conversation_key')
            if key:
                fresh[key] = dict(item)
        if active and active not in fresh and active in self.conversations:
            # Открытый личный чат без сообщений может не попасть в список.
            fresh[active] = self.conversations[active]
        self.conversations = fresh
        return self.conversation_list()

    def start_direct(self, user):
        """Открывает личный чат с пользователем из ``/users/``."""
        client = self._ensure_client()
        if not isinstance(user, dict) or not user.get('id'):
            raise DesktopError('Некорректный пользователь')
        key = f"direct:{user['id']}"
        if key not in self.conversations:
            self.conversations[key] = {
                'conversation_key': key,
                'kind': 'direct',
                'id': str(user['id']),
                'title': user.get('display_name') or user.get('username') or key,
                'avatar_url': user.get('avatar_url') or '',
                'direct_peer': {
                    'id': user['id'],
                    'username': user.get('username') or '',
                    'display_name': user.get('display_name') or user.get('username') or '',
                    'avatar_url': user.get('avatar_url') or '',
                },
                'role': None,
                'permissions': [],
                'unread_count': 0,
                'last_message_id': None,
                'last_message_preview': '',
                'last_message_at': None,
                'is_active': False,
            }
        self.open_conversation(key)
        return key

    def find_users(self, query):
        client = self._ensure_client()
        return client.users((query or '').strip())

    def open_direct(self, username):
        username = (username or '').strip()
        if not username:
            raise ValueError('Введите имя пользователя')
        users = self.find_users(username)
        if not users:
            raise DesktopError(f'Пользователь «{username}» не найден')
        lowered = username.lower()
        target = next(
            (
                item
                for item in users
                if (item.get('username') or '').lower() == lowered
            ),
            users[0],
        )
        return self.start_direct(target)

    @staticmethod
    def _dedupe_messages(messages):
        seen = set()
        result = []
        for item in messages or []:
            message = dict(item)
            message_id = message.get('id')
            if message_id:
                if message_id in seen:
                    continue
                seen.add(message_id)
            result.append(message)
        return result

    def _merge_messages(self, conversation_key, batch):
        existing = self.messages.setdefault(conversation_key, [])
        known = {item.get('id') for item in existing if item.get('id')}
        added = []
        for item in batch or []:
            message = dict(item)
            message_id = message.get('id')
            if message_id:
                if message_id in known:
                    continue
                known.add(message_id)
            existing.append(message)
            added.append(message)
        return added

    def open_conversation(self, conversation_key, *, limit=30):
        client = self._ensure_client()
        page = client.history(conversation_key, limit=limit)
        messages = self._dedupe_messages(page.get('messages') or [])
        self.messages[conversation_key] = messages
        self.history_state[conversation_key] = {
            'has_earlier': bool(page.get('has_earlier')),
            'earlier_cursor': page.get('earlier_cursor'),
        }
        latest = page.get('latest_cursor')
        if not latest and messages:
            latest = messages[-1].get('cursor')
        self.cursors[conversation_key] = latest or None
        self.active_key = conversation_key
        self.config.last_conversation = conversation_key
        item = self.conversations.get(conversation_key)
        if item is not None:
            item['unread_count'] = 0
        for key, value in self.conversations.items():
            value['is_active'] = key == conversation_key
        if self._remember:
            self._save_config()
        return list(messages)

    def load_earlier(self, conversation_key=None, *, limit=30):
        key = conversation_key or self.active_key
        if not key:
            raise DesktopError('Чат не открыт')
        self._ensure_client()
        state = self.history_state.get(key) or {}
        before = state.get('earlier_cursor')
        if not state.get('has_earlier') or not before:
            return []
        page = self.client.history(key, before=before, limit=limit)
        existing = self.messages.setdefault(key, [])
        known = {item.get('id') for item in existing if item.get('id')}
        older = []
        for item in page.get('messages') or []:
            message = dict(item)
            message_id = message.get('id')
            if message_id and message_id in known:
                continue
            if message_id:
                known.add(message_id)
            older.append(message)
        self.messages[key] = older + existing
        self.history_state[key] = {
            'has_earlier': bool(page.get('has_earlier')),
            'earlier_cursor': page.get('earlier_cursor'),
        }
        return older

    # --- отправка и синхронизация ---------------------------------------
    def send_message(
        self, conversation_key, content, *, client_key=None, reply_to_id=None
    ):
        self._ensure_client()
        if not conversation_key:
            raise ValueError('Не выбран чат')
        text = (content or '').strip()
        if not text:
            raise ValueError('Пустое сообщение')
        key_value = client_key or generate_client_key('desktop')
        response = self.client.send_message(
            conversation_key,
            text,
            client_key=key_value,
            reply_to_id=reply_to_id,
        )
        message = response.get('message')
        if not isinstance(message, dict):
            profile = self.profile()
            message = {
                'id': response.get('message_id'),
                'content': text,
                'sender': {
                    'id': profile['id'],
                    'username': profile['username'],
                    'display_name': profile['display_name'],
                    'avatar_url': '',
                },
                'created_at': '',
                'created_time': '',
                'cursor': response.get('cursor') or '',
                'is_own': True,
                'can_delete': True,
            }
        self._merge_messages(conversation_key, [message])
        cursor = response.get('cursor') or message.get('cursor')
        if cursor:
            self.cursors[conversation_key] = cursor
        item = self.conversations.get(conversation_key)
        if item is not None:
            item['last_message_preview'] = text[:120]
            item['last_message_id'] = response.get('message_id') or message.get('id')
        response.setdefault('message_id', message.get('id'))
        response.setdefault('replayed', False)
        return response

    def delete_message(self, message_id):
        self._ensure_client()
        response = self.client.delete_message(message_id)
        for key, messages in list(self.messages.items()):
            self.messages[key] = [
                item for item in messages if item.get('id') != message_id
            ]
        return response

    def poll_once(self, *, limit=None):
        """Обновляет список чатов и синхронизирует активный чат.

        ``messages/sync`` помечает чат прочитанным на сервере, поэтому
        опрашивается только открытый чат; остальные чаты обновляют счётчики
        непрочитанных через список чатов.
        """
        client = self._ensure_client()
        page_limit = int(limit or self.config.poll_limit or 50)
        self.refresh_conversations(self.active_key or None)
        new_messages = []
        key = self.active_key
        if key:
            if key not in self.cursors:
                self.cursors[key] = None
            after = self.cursors.get(key)
            for _ in range(10):
                page = client.sync_messages(key, after=after, limit=page_limit)
                batch = page.get('messages') or []
                new_messages.extend(self._merge_messages(key, batch))
                cursor = page.get('cursor') or self.cursors.get(key)
                if not cursor and batch:
                    cursor = batch[-1].get('cursor')
                if cursor:
                    self.cursors[key] = cursor
                has_more = bool(page.get('has_more'))
                next_after = self.cursors.get(key)
                if not has_more or not batch or next_after == after:
                    break
                after = next_after
            item = self.conversations.get(key)
            if item is not None:
                item['unread_count'] = 0
        return new_messages
