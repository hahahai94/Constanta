"""Клиент WebSocket-контракта ``/ws/v1/`` (``api/contracts/ws.md``)."""

from __future__ import annotations

import json
import uuid

from .errors import ConstantaError


class RealtimeError(ConstantaError):
    """Базовая ошибка realtime."""


class RealtimeClosed(RealtimeError):
    """Соединение закрыто сервером или клиентом."""

    def __init__(self, code=None, reason=''):
        super().__init__(f'WebSocket закрыт: {code} {reason}'.strip())
        self.code = code
        self.reason = reason


class RealtimeCommandError(RealtimeError):
    """Команда отклонена: событие ``error`` или ``ack.ok=false``."""

    def __init__(self, code, message, details=None):
        super().__init__(f'{code}: {message}')
        self.code = code
        self.message = message
        self.details = details


class RealtimeProtocolError(RealtimeError):
    """Сервер прислал некорректный кадр."""


def _default_connector(url, headers, open_timeout):
    try:
        from websockets.sync.client import connect
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise RealtimeError(
            'Для WebSocket нужен пакет websockets (uv sync)'
        ) from exc
    return connect(
        url,
        additional_headers=headers,
        open_timeout=open_timeout,
        max_size=None,
    )


class RealtimeClient:
    """Синхронное подключение к ``/ws/v1/`` с подписками и resume."""

    def __init__(
        self,
        url,
        token,
        *,
        connector=None,
        open_timeout=10.0,
        extra_headers=None,
    ):
        self.url = url
        self.token = token
        self.open_timeout = open_timeout
        self.connector = connector or _default_connector
        self.extra_headers = dict(extra_headers or {})
        self._ws = None
        self._pending = []
        self._acks = {}
        self._counter = 0
        self.session = None
        self.last_event_id = None

    def open(self):
        headers = {'Authorization': f'Bearer {self.token}'}
        headers.update(self.extra_headers)
        self._ws = self.connector(self.url, headers, self.open_timeout)
        ready = self._recv(timeout=self.open_timeout)
        if ready.get('type') != 'session.ready':
            raise RealtimeProtocolError(
                f'Ожидалось session.ready, получено {ready.get("type")!r}'
            )
        self.session = ready.get('data') or {}
        return self.session

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # pragma: no cover - закрытие уже закрытого сокета
                pass

    def _next_request_id(self, prefix):
        self._counter += 1
        return f'{prefix}-{self._counter}'

    def _send(self, payload):
        if self._ws is None:
            raise RealtimeClosed()
        self._ws.send(json.dumps(payload, ensure_ascii=False))

    def _recv(self, timeout=None):
        if self._ws is None:
            raise RealtimeClosed()
        try:
            if timeout is None:
                raw = self._ws.recv()
            else:
                raw = self._ws.recv(timeout=timeout)
        except TimeoutError:
            raise
        except Exception as exc:
            code = getattr(exc, 'code', None)
            reason = getattr(exc, 'reason', str(exc))
            rcvd = getattr(exc, 'rcvd', None)
            if rcvd is not None:
                code = getattr(rcvd, 'code', code)
                reason = getattr(rcvd, 'reason', reason)
            raise RealtimeClosed(code, reason) from exc
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RealtimeProtocolError('Кадр не является JSON') from exc
        if not isinstance(event, dict):
            raise RealtimeProtocolError('Кадр должен быть JSON-объектом')
        if event.get('event_id'):
            self.last_event_id = event['event_id']
        return event

    def _command(self, payload, *, prefix, timeout=10.0):
        request_id = payload.setdefault('request_id', self._next_request_id(prefix))
        self._send(payload)
        while True:
            if request_id in self._acks:
                ack = self._acks.pop(request_id)
                data = ack.get('data') or {}
                if not data.get('ok', True):
                    error = data.get('error') or {}
                    raise RealtimeCommandError(
                        error.get('code', 'command_failed'),
                        error.get('message', 'Команда отклонена'),
                        error.get('details'),
                    )
                return data
            event = self._recv(timeout=timeout)
            event_type = event.get('type')
            if event_type == 'ack':
                data = event.get('data') or {}
                if data.get('request_id') == request_id:
                    if not data.get('ok', True):
                        error = data.get('error') or {}
                        raise RealtimeCommandError(
                            error.get('code', 'command_failed'),
                            error.get('message', 'Команда отклонена'),
                            error.get('details'),
                        )
                    return data
                self._acks[data.get('request_id')] = event
            elif event_type == 'error':
                data = event.get('data') or {}
                if data.get('request_id') in (None, request_id):
                    raise RealtimeCommandError(
                        data.get('code', 'command_failed'),
                        data.get('message', 'Команда отклонена'),
                        data.get('details'),
                    )
                self._pending.append(event)
            elif event_type == 'pong':
                continue
            else:
                self._pending.append(event)

    def subscribe(self, conversation_keys, *, after=None, after_event_id=None, timeout=10.0):
        payload = {
            'type': 'subscribe',
            'conversation_keys': list(conversation_keys),
            'after': after,
            'after_event_id': after_event_id,
        }
        return self._command(payload, prefix='sub', timeout=timeout)

    def unsubscribe(self, conversation_keys, *, timeout=10.0):
        payload = {'type': 'unsubscribe', 'conversation_keys': list(conversation_keys)}
        return self._command(payload, prefix='unsub', timeout=timeout)

    def mark_read(self, conversation_key, cursor, *, timeout=10.0):
        payload = {'type': 'read', 'conversation_key': conversation_key, 'cursor': cursor}
        return self._command(payload, prefix='read', timeout=timeout)

    def typing(self, conversation_key, active=True, *, timeout=10.0):
        payload = {'type': 'typing', 'conversation_key': conversation_key, 'active': active}
        return self._command(payload, prefix='typing', timeout=timeout)

    def ping(self, *, timeout=10.0):
        payload = {'type': 'ping', 'request_id': self._next_request_id('ping')}
        self._send(payload)
        while True:
            event = self._recv(timeout=timeout)
            event_type = event.get('type')
            if event_type == 'pong':
                return True
            if event_type == 'ack' and (event.get('data') or {}).get('request_id') == payload['request_id']:
                continue
            self._pending.append(event)

    def next_event(self, timeout=None):
        """Следующее событие (кроме ``pong``); ``TimeoutError`` по таймауту."""
        if self._pending:
            return self._pending.pop(0)
        while True:
            event = self._recv(timeout=timeout)
            if event.get('type') == 'pong':
                continue
            if event.get('type') == 'ack':
                data = event.get('data') or {}
                self._acks[data.get('request_id')] = event
                continue
            return event

    @staticmethod
    def new_event_id():
        return str(uuid.uuid4())
