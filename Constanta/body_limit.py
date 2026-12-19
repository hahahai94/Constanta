"""Не даёт телу запроса больше лимита вложения осесть на диске целиком."""

import json

from django.conf import settings
from django.core.files.uploadhandler import FileUploadHandler
from django.http import HttpResponse, JsonResponse

TOO_LARGE_MESSAGE = 'Файл слишком большой'
# Запас на поля формы и границы multipart, чтобы файл чуть меньше лимита
# всё ещё доходил до проверки типа.
BODY_OVERHEAD = 256 * 1024


def max_request_body():
    return settings.FILE_UPLOAD_MAX_MEMORY_SIZE + BODY_OVERHEAD


class UploadTooLarge(Exception):
    """Файл перешёл лимит, пока его разбирали в upload handler."""


class LimitedUploadHandler(FileUploadHandler):
    """Обрывает разбор файла, как только его байты перешли лимит вложения."""

    def __init__(self, request=None):
        super().__init__(request)
        self.received = 0

    def file_complete(self, file_size):
        return None

    def receive_data_chunk(self, raw_data, start):
        self.received += len(raw_data)
        if self.received > settings.FILE_UPLOAD_MAX_MEMORY_SIZE:
            request = self.request
            if request is not None:
                for handler in getattr(request, 'upload_handlers', ()):
                    if handler is self:
                        continue
                    try:
                        handler.upload_interrupted()
                    except Exception:
                        pass
            raise UploadTooLarge(TOO_LARGE_MESSAGE)
        return raw_data


def too_large_response(request=None):
    path = ''
    wants_json = False
    if request is not None:
        path = getattr(request, 'path', '') or ''
        wants_json = (
            path.startswith('/api/')
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        )
    if path.startswith('/api/') or wants_json or request is None:
        return JsonResponse(
            {'status': 'error', 'message': TOO_LARGE_MESSAGE}, status=400,
        )
    return HttpResponse(
        TOO_LARGE_MESSAGE, status=400, content_type='text/plain; charset=utf-8',
    )


class UploadLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        raw_length = request.META.get('CONTENT_LENGTH')
        declared = _content_length(
            str(raw_length).encode('ascii', 'ignore') if raw_length else None
        )
        if declared is not None and declared > max_request_body():
            return too_large_response(request)
        return self.get_response(request)

    def process_exception(self, request, exception):
        if isinstance(exception, UploadTooLarge):
            return too_large_response(request)
        return None


class LimitedBodyASGI:
    """Читает HTTP-тело только до лимита. Лишнее не пишется во временный файл."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http':
            await self.app(scope, receive, send)
            return

        limit = max_request_body()
        headers = {
            key.lower(): value
            for key, value in scope.get('headers', ())
        }
        declared = _content_length(headers.get(b'content-length'))
        if declared is not None and declared > limit:
            # Тело гигантского ролика не дочитываем: ответ уже можно отдать,
            # а соединение закроется, не складывая файл на диск.
            await _send_too_large(send)
            return

        chunks = []
        total = 0
        too_big = False
        while True:
            message = await receive()
            if message.get('type') == 'http.disconnect':
                return
            chunk = message.get('body') or b''
            total += len(chunk)
            if total > limit:
                too_big = True
                break
            if chunk:
                chunks.append(chunk)
            if not message.get('more_body', False):
                break

        if too_big:
            chunks.clear()
            await _send_too_large(send)
            return

        body = b''.join(chunks)
        chunks.clear()
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            # Тело уже отдано: дальше ждём настоящее следующее событие,
            # обычно http.disconnect. Повторный http.request ломает Django.
            return await receive()

        await self.app(scope, replay, send)


def _content_length(raw):
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def _send_too_large(send):
    payload = json.dumps(
        {'status': 'error', 'message': TOO_LARGE_MESSAGE},
        ensure_ascii=False,
    ).encode('utf-8')
    await send({
        'type': 'http.response.start',
        'status': 400,
        'headers': [
            (b'content-type', b'application/json; charset=utf-8'),
            (b'content-length', str(len(payload)).encode('ascii')),
            (b'connection', b'close'),
        ],
    })
    await send({
        'type': 'http.response.body',
        'body': payload,
        'more_body': False,
    })
