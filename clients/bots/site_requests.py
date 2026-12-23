"""Бот уведомлений о заявках с сайта.

Принимает заявку (JSON) двумя способами:
* HTTP-вебхук ``POST /site-request`` (режим ``serve``) с необязательной
  HMAC-подписью ``X-Constanta-Signature: sha256=<hex>``;
* разовый запуск ``notify`` из cron/формы (JSON из файла или stdin).

Заявка отправляется от имени бота (``ct_...``) в настроенные чаты через
``POST /openapi/v1/messages/``. Ключ идемпотентности детерминированный,
поэтому повторная доставка той же заявки не создаёт дублей.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from clients.bots.common import configure_logging, split_csv
from clients.sdk import BotClient, ConstantaError

MAX_BODY_BYTES = 64 * 1024
MAX_MESSAGE_CHARS = 2000

_TEXT_FIELDS = (
    'name',
    'contact',
    'phone',
    'email',
    'subject',
    'message',
    'source',
    'page',
    'url',
)
_ID_FIELDS = ('id', 'number')
_FORMAT_LABELS = (
    ('name', 'Имя'),
    ('contact', 'Контакт'),
    ('phone', 'Телефон'),
    ('email', 'Email'),
    ('subject', 'Тема'),
    ('message', 'Сообщение'),
    ('source', 'Источник'),
    ('page', 'Страница'),
    ('url', 'Ссылка'),
)


def normalize_payload(raw: Any) -> dict:
    """Проверяет и нормализует заявку; ValueError при ошибке входа."""
    if not isinstance(raw, dict):
        raise ValueError('Заявка должна быть JSON-объектом')
    if isinstance(raw.get('request'), dict):
        raw = raw['request']
    result = {}
    for key in _ID_FIELDS:
        value = raw.get(key)
        if value in (None, ''):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError(f'Поле {key} должно быть строкой или числом')
        text = str(value).strip()[:64]
        if text:
            result[key] = text
    for key in _TEXT_FIELDS:
        value = raw.get(key)
        if value in (None, '') or isinstance(value, bool):
            continue
        if not isinstance(value, (int, float, str)):
            raise ValueError(f'Поле {key} должно быть строкой')
        text = str(value).strip()
        if not text:
            continue
        limit = 1500 if key == 'message' else 200
        if len(text) > limit:
            text = text[: limit - 1] + '…'
        result[key] = text
    if not any(
        key in result for key in ('name', 'contact', 'phone', 'email', 'subject', 'message')
    ):
        raise ValueError('В заявке нет ни одного содержательного поля')
    return result


def request_client_key(payload: dict, conversation_key: str | None = None) -> str:
    """Детерминированный ключ идемпотентности (8-64 символа).

    Ключ уникален для пары «заявка + чат»: сервер считает повтор ключа в
    другом чате конфликтом ``409 client_key_conflict``, а одна заявка может
    рассылаться нескольким получателям.
    """
    ident = payload.get('number') or payload.get('id')
    if ident:
        material = f'id:{ident}'
    else:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        material = f'json:{canonical}'
    if conversation_key:
        material = f'{material}|to:{conversation_key}'
    digest = hashlib.sha256(material.encode('utf-8')).hexdigest()[:40]
    return f'site-request-{digest}'


def format_notification(payload: dict) -> str:
    """Текст сообщения для чата (не длиннее 2000 символов)."""
    payload = normalize_payload(payload)
    lines = ['Новая заявка с сайта']
    ident = payload.get('number') or payload.get('id')
    if ident:
        lines.append(f'№ {ident}')
    for key, label in _FORMAT_LABELS:
        value = payload.get(key)
        if value:
            lines.append(f'{label}: {value}')
    text = '\n'.join(lines)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 1] + '…'
    return text


def sign_body(secret: str, body: bytes) -> str:
    digest = hmac.new(str(secret).encode('utf-8'), body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


def verify_signature(secret: str, body: bytes, header_value: str | None) -> bool:
    if not secret:
        return True
    if not header_value:
        return False
    return hmac.compare_digest(header_value.strip(), sign_body(secret, body))


class SiteRequestNotifier:
    """Рассылает заявку указанным получателям от имени бота."""

    def __init__(self, client, recipients, *, logger=None):
        cleaned = [str(r).strip() for r in (recipients or []) if str(r).strip()]
        if not cleaned:
            raise ValueError('Нужен хотя бы один получатель (conversation_key)')
        self.client = client
        self.recipients = cleaned
        self.logger = logger or logging.getLogger(__name__)

    def notify(self, raw_payload: Any) -> dict:
        payload = normalize_payload(raw_payload)
        text = format_notification(payload)
        deliveries = []
        for conversation_key in self.recipients:
            client_key = request_client_key(payload, conversation_key)
            try:
                response = self.client.send_message(
                    conversation_key, text, client_key=client_key
                )
                message = response.get('message') or {}
                deliveries.append({
                    'conversation_key': conversation_key,
                    'ok': True,
                    'message_id': response.get('message_id') or message.get('id'),
                    'replayed': bool(response.get('replayed')),
                })
            except ConstantaError as exc:
                self.logger.warning(
                    'Не удалось отправить заявку в %s: %s', conversation_key, exc
                )
                deliveries.append({
                    'conversation_key': conversation_key,
                    'ok': False,
                    'error': getattr(exc, 'code', type(exc).__name__),
                    'message': str(exc),
                })
        delivered = sum(1 for item in deliveries if item['ok'])
        return {
            'deliveries': deliveries,
            'delivered': delivered,
            'failed': len(deliveries) - delivered,
        }


def _error_payload(code, message, details=None):
    error = {'code': code, 'message': message}
    if details is not None:
        error['details'] = details
    return {'error': error}


class SiteRequestHandler(BaseHTTPRequestHandler):
    server_version = 'ConstantaSiteRequestBot/1.0'
    notifier: SiteRequestNotifier = None
    secret = ''
    logger = logging.getLogger(__name__)

    def log_message(self, fmt, *args):  # noqa: A003 - сигнатура базового класса
        self.logger.info('%s - %s', self.address_string(), fmt % args)

    def _send_json(self, status, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _method_not_allowed(self, allow):
        self._send_json(
            405,
            _error_payload('method_not_allowed', 'Метод не поддерживается'),
            {'Allow': allow},
        )

    def do_GET(self):  # noqa: N802 - имя задано BaseHTTPRequestHandler
        path = urlsplit(self.path).path.rstrip('/') or '/'
        if path == '/healthz':
            self._send_json(200, {'status': 'ok'})
        elif path == '/site-request':
            self._method_not_allowed('POST')
        else:
            self._send_json(404, _error_payload('not_found', 'Не найдено'))

    def do_POST(self):  # noqa: N802
        path = urlsplit(self.path).path.rstrip('/') or '/'
        if path != '/site-request':
            self._send_json(404, _error_payload('not_found', 'Не найдено'))
            return
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            self._send_json(400, _error_payload('invalid_request', 'Некорректный Content-Length'))
            return
        if length < 0:
            self._send_json(400, _error_payload('invalid_request', 'Некорректный Content-Length'))
            return
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, _error_payload('payload_too_large', 'Тело запроса слишком большое'))
            return
        content_type = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if content_type != 'application/json':
            self._send_json(415, _error_payload('unsupported_media_type', 'Нужен application/json'))
            return
        body = self.rfile.read(length) if length else b''
        if self.secret and not verify_signature(
            self.secret, body, self.headers.get('X-Constanta-Signature')
        ):
            self._send_json(401, _error_payload('invalid_signature', 'Неверная подпись запроса'))
            return
        try:
            payload = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, _error_payload('invalid_json', 'Тело не является JSON'))
            return
        try:
            result = self.notifier.notify(payload)
        except ValueError as exc:
            self._send_json(400, _error_payload('validation_error', str(exc)))
            return
        except Exception as exc:  # pragma: no cover - защита обработчика
            self.logger.exception('Ошибка обработки заявки: %s', exc)
            self._send_json(500, _error_payload('internal_error', 'Внутренняя ошибка'))
            return
        if result['delivered'] == 0 and result['failed'] > 0:
            self._send_json(
                502,
                _error_payload(
                    'delivery_failed',
                    'Не удалось доставить уведомление',
                    {'deliveries': result['deliveries']},
                ),
            )
            return
        self._send_json(200, {'ok': True, **result})

    def do_PUT(self):  # noqa: N802
        self._method_not_allowed('GET, POST')

    def do_PATCH(self):  # noqa: N802
        self._method_not_allowed('GET, POST')

    def do_DELETE(self):  # noqa: N802
        self._method_not_allowed('GET, POST')


def make_handler(notifier, secret='', logger=None):
    logger = logger or logging.getLogger(__name__)

    class Handler(SiteRequestHandler):
        pass

    Handler.notifier = notifier
    Handler.secret = secret or ''
    Handler.logger = logger
    return Handler


class SiteRequestServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(host, port, notifier, *, secret='', logger=None):
    handler = make_handler(notifier, secret=secret, logger=logger)
    return SiteRequestServer((host, int(port)), handler)


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m clients.bots.site_requests',
        description='Бот уведомлений о заявках с сайта Constanta',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    serve = sub.add_parser('serve', help='Принимать заявки по HTTP-вебхуку')
    notify = sub.add_parser('notify', help='Отправить одну заявку из файла или stdin')
    for cmd in (serve, notify):
        cmd.add_argument(
            '--base-url',
            default=os.environ.get('CONSTANTA_API_URL', 'http://127.0.0.1:8000'),
        )
        cmd.add_argument(
            '--token',
            default=os.environ.get('CONSTANTA_BOT_TOKEN', ''),
            help='API-ключ бота ct_... (или CONSTANTA_BOT_TOKEN)',
        )
        cmd.add_argument(
            '--recipients',
            default=os.environ.get('SITE_REQUEST_RECIPIENTS', ''),
            help='conversation_key получателей через запятую',
        )
    serve.add_argument('--host', default=os.environ.get('SITE_REQUEST_HOST', '127.0.0.1'))
    serve.add_argument(
        '--port', type=int, default=int(os.environ.get('SITE_REQUEST_PORT', '8090'))
    )
    serve.add_argument(
        '--secret',
        default=os.environ.get('SITE_REQUEST_SECRET', ''),
        help='Секрет HMAC для заголовка X-Constanta-Signature',
    )
    notify.add_argument(
        '--file', default='', help='Файл с JSON заявки (по умолчанию stdin)'
    )
    return parser


def run_notify(args, notifier):
    if args.file:
        with open(args.file, 'r', encoding='utf-8') as handle:
            raw = handle.read()
    else:
        raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print('Тело не является JSON', file=sys.stderr)
        return 2
    try:
        result = notifier.notify(payload)
    except ValueError as exc:
        print(f'Ошибка заявки: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['failed'] == 0 else 1


def main(argv=None):
    args = build_parser().parse_args(argv)
    configure_logging('INFO')
    logger = logging.getLogger('site_requests_bot')
    if not args.token:
        print('Не задан токен бота (--token или CONSTANTA_BOT_TOKEN)', file=sys.stderr)
        return 2
    recipients = split_csv(args.recipients)
    if not recipients:
        print('Не заданы получатели (--recipients или SITE_REQUEST_RECIPIENTS)', file=sys.stderr)
        return 2
    client = BotClient(args.base_url, args.token)
    notifier = SiteRequestNotifier(client, recipients, logger=logger)
    if args.command == 'notify':
        return run_notify(args, notifier)
    server = create_server(
        args.host, args.port, notifier, secret=args.secret, logger=logger
    )
    host, port = server.server_address[:2]
    logger.info('Вебхук заявок слушает http://%s:%s/site-request', host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info('Остановка')
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
