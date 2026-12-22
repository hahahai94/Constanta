# Constanta WebSocket API v1 — контракт событий

Статус: версия 1.0 (2026-12-20). Транспорт — WebSocket, кадры — JSON-текст
(UTF-8). Бинарная кодировка (msgpack/protobuf) зарезервирована как
оптимизация и в v1 не используется.

HTTP API (`/api/v1/`, `/openapi/v1/`) остаётся каноническим источником
истины и истории. WebSocket — канал уведомлений о событиях; после разрыва
или `resync_required` клиент обязан догнать состояние через
`GET /api/v1/messages/sync/` (или `/openapi/v1/messages/sync/`) и
`GET /api/v1/notifications/poll/`.

## 1. Подключение

### 1.1. Строгий endpoint v1

```
GET /ws/v1/
```

Авторизация (одна из):

| Способ | Заголовок/параметр | Кто |
|---|---|---|
| Заголовок | `Authorization: Bearer ctd_...` | устройство (`/api/v1/`) |
| Заголовок | `Authorization: Bearer ct_...` | бот (`/openapi/v1/`) |
| Субпротокол | `Sec-WebSocket-Protocol: constanta.v1, bearer.<token>` | клиенты, не умеющие задать заголовок |
| Cookie сессии Django | `sessionid` (same-origin) | веб-клиент во время миграции |

Токен устройства должен быть активным, не отозванным и не истёкшим; ключ
бота — принадлежать активному боту (`is_bot=true`). Забаненный или
отключённый аккаунт отклоняется.

Сервер выбирает субпротокол `constanta.v1`, если клиент его предложил.

При отказе в авторизации до апгрейда сервер отвечает HTTP `401`/`403` с
JSON-телом `{"error":{"code","message","details"}}` (`ErrorResponse`):

* `401 unauthorized` / `401 invalid_token` / `401 token_revoked` — с
  заголовком `WWW-Authenticate: Bearer`;
* `403 forbidden` — аккаунт отключён/забанен или чужой `Origin` для
  cookie-аутентификации (без `WWW-Authenticate`).

Не-WS запросы (без заголовков апгрейда) получают JSON-ошибки: `401`
без токена, `405 method_not_allowed` для не-GET и `426 upgrade_required`
для GET с валидным токеном, но без апгрейда.

Если апгрейд уже состоялся — закрытие сокета кодом `4401`
(нет/неверный/отозванный токен) или `4403` (бот отключён/удалён,
аккаунт забанен).

Рекомендация клиенту: при кодах `4401`, `4403` не переподключаться
бесконечно; обновить токен или показать ошибку.

### 1.2. Унаследованный endpoint (Django, на время миграции)

```
GET /ws/chat/direct/<user_id>/
GET /ws/chat/group/<group_id>/
GET /ws/chat/channel/<channel_id>/
```

Аутентификация — сессия Django; события те же по смыслу, но без
конверта `event_id`/`data` (плоские объекты из раздела 7). На время
перехода nginx может направлять `/ws/chat/` в Django, а `/ws/v1/` — в Go.
После перевода веб-клиента на `/ws/v1/` унаследованный путь удаляется.

## 2. Конверт события

Все серверные события, кроме `pong`, имеют единый конверт:

```json
{
  "event_id": "msg:1b5c4f08-b576-4e98-826c-de8f0a1b2c3d:created",
  "type": "message.created",
  "ts": "2026-12-20T10:15:00.123456Z",
  "data": { }
}
```

| Поле | Тип | Назначение |
|---|---|---|
| `event_id` | string | Детерминированный идентификатор события; используется для дедупликации и resume |
| `type` | string | Тип события (`message.created`, ...) |
| `ts` | string | ISO-8601 UTC (`Z`) момента публикации |
| `data` | object | Полезная нагрузка события |

`event_id` детерминирован для одного и того же изменения состояния:

| Событие | `event_id` |
|---|---|
| `message.created` | `msg:<message_id>:created` |
| `message.updated` | `msg:<message_id>:updated:<updated_at_utc>` |
| `message.deleted` | `msg:<message_id>:deleted` |
| `notification.created` | `notification:<notification_id>:<updated_at_utc>` |
| `read` | `read:<conversation_key>:<user_id>:<read_cursor>` |
| `typing` | не детерминирован; `typing:<uuid4>` |
| `session.ready` | `session:<uuid4>` |
| `ack` | `ack:<request_id>` |
| `error` | `error:<uuid4>` |

Клиент хранит виденные `event_id` (например, за последние 24 часа или
последние N на чат) и игнорирует повторы.

## 3. Команды клиента

Все команды — JSON-объекты с полем `type`. Необязательное поле
`request_id` (строка до 64 символов) включает подтверждение `ack` с тем же
`request_id`. Неизвестный `type` или некорректный JSON приводит к событию
`error` с кодом `invalid_command` / `invalid_json` (сокет не закрывается).

### 3.1. `subscribe`

```json
{
  "type": "subscribe",
  "request_id": "sub-1",
  "conversation_keys": ["direct:2", "group:1b5c4f08-b576-4e98-826c-de8f0a1b2c3d"],
  "after": "2026-12-20T10:14:55.000000Z|1b5c4f08-b576-4e98-826c-de8f0a1b2c3d",
  "after_event_id": null
}
```

* `conversation_keys` — от 1 до 50 ключей (`direct:<id>`, `group:<uuid>`,
  `channel:<uuid>`). На один сокет можно подписаться максимум на 50 чатов;
  клиент получает только чаты, к которым у него есть доступ на момент
  подключения и на момент события.
* `after` — курсор сообщения (`ISO-8601|uuid`), с которого нужно
  воспроизвести пропущенные события (`message.created`/`message.deleted`).
* `after_event_id` — альтернатива: последний полученный `event_id`.
* Если история событий для resume недоступна (устарела/не найдена),
  сервер не присылает пропуски, а помечает в `ack`:
  `data.resync_required = true`; клиент обязан выполнить HTTP
  `messages/sync` по каждому ключу, используя свой последний курсор.

Подтверждение:

```json
{
  "event_id": "ack:sub-1",
  "type": "ack",
  "ts": "2026-12-20T10:15:00Z",
  "data": {
    "request_id": "sub-1",
    "command": "subscribe",
    "ok": true,
    "subscriptions": [
      {
        "conversation_key": "direct:2",
        "cursor": "2026-12-20T10:14:55.000000Z|...",
        "replayed": 0,
        "resync_required": false
      }
    ]
  }
}
```

Если доступа к чату нет — для этого ключа `ok=false`, `error`:
`{"code": "forbidden", "message": "..."}`; остальные ключи подписки
обрабатываются независимо. Коды ошибок по ключу:

* `invalid_conversation_key` — ключ не соответствует формату
  `direct:<int>`, `group:<uuid>` или `channel:<uuid>`;
* `not_found` — несуществующий собеседник/группа/канал;
* `forbidden` — пользователь не участник группы/канала, приватный
  канал или закрытый доступ;
* `too_many_subscriptions` — исчерпан лимит 50 подписок на соединение.

В `ack` поле `data.ok=true`, только если все ключи подписались успешно;
порядок `data.subscriptions` соответствует порядку ключей в команде.

### 3.2. `unsubscribe`

```json
{"type": "unsubscribe", "request_id": "unsub-1", "conversation_keys": ["direct:2"]}
```

Подтверждение — `ack` с `command="unsubscribe"`, `unsubscribed=[...]`.

### 3.3. `read`

Явная отметка чата прочитанным (сервер также помечает чат прочитанным
при доставке `message.created` на активный сокет и по HTTP-запросам
истории/sync):

```json
{
  "type": "read",
  "request_id": "r-1",
  "conversation_key": "direct:2",
  "cursor": "2026-12-20T10:14:55.000000Z|..."
}
```

Сервер проверяет доступ, обновляет `Notification`/`Message` и рассылает
событие `read` всем сокетам этого пользователя (включая инициатора).

### 3.4. `typing`

```json
{"type": "typing", "conversation_key": "direct:2", "active": true}
```

Разрешено в личных чатах и группах (не в каналах и не для `muted`);
активные события троттлятся сервером до 1 раза в секунду на соединение.
Остановка (`active=false`) не троттлится. На `typing` с `request_id`
приходит `ack` (`command="typing"`, `data.ok=true`; при троттлинге
добавляется `"throttled": true`). В канале или `muted`-чате команда
отклоняется `error` с кодом `forbidden` и
`details.conversation_key`.

### 3.5. `ping`

```json
{"type": "ping"}
```

Ответ: `{"type": "pong"}` (без конверта и `event_id`, чтобы клиенты могли
использовать этот кадр для keepalive). Сервер шлёт ping-кадры WebSocket
протокола (RFC 6455) не реже раза в 25 секунд; при отсутствии ответа в
течение 60 секунд соединение закрывается кодом `4408`.

## 4. Серверные события

### 4.1. `message.created`

```json
{
  "event_id": "msg:1b5c4f08-b576-4e98-826c-de8f0a1b2c3d:created",
  "type": "message.created",
  "ts": "2026-12-20T10:15:00.123456Z",
  "data": {
    "conversation_key": "direct:2",
    "message_id": "1b5c4f08-b576-4e98-826c-de8f0a1b2c3d",
    "cursor": "2026-12-20T10:15:00.123456Z|1b5c4f08-b576-4e98-826c-de8f0a1b2c3d",
    "peer_id": 2,
    "sender_id": 1,
    "preview": "Привет",
    "message": {
      "id": "1b5c4f08-b576-4e98-826c-de8f0a1b2c3d",
      "kind": "direct",
      "cursor": "2026-12-20T10:15:00.123456Z|1b5c4f08-b576-4e98-826c-de8f0a1b2c3d",
      "sender": {"id": 1, "username": "alice", "display_name": "Alice", "avatar_url": ""},
      "content": "Привет",
      "created_at": "2026-12-20T10:15:00.123456Z",
      "created_time": "20:15",
      "created_label": "20.12.2026 20:15",
      "mentions": [],
      "is_mentioned": false,
      "is_own": false,
      "show_sender": false,
      "can_delete": false,
      "preview": "Привет",
      "reply_to": null,
      "attachment": null
    }
  }
}
```

`message` — объект `Message` из OpenAPI (`components.schemas.Message`),
сериализованный персонально для получателя: `is_own`, `is_mentioned`,
`can_delete`, `show_sender` и URL вложений
(`/attachments/<message_id>/` для `/api/v1/`, `/openapi/v1/` для ботов)
зависят от того, кому идёт событие. `peer_id` присутствует только для
личных чатов (`null` для групп/каналов).

### 4.2. `message.updated`

Зарезервировано под редактирование/закрепление. Форма:

```json
{
  "event_id": "msg:<message_id>:updated:<updated_at_utc>",
  "type": "message.updated",
  "ts": "...",
  "data": {
    "conversation_key": "group:<uuid>",
    "message_id": "<uuid>",
    "cursor": "<ISO-8601>|<uuid>",
    "message": { }
  }
}
```

До появления редактирования сервер это событие не отправляет; клиенты
обязаны уметь его обработать (заменить сообщение по `id`).

### 4.3. `message.deleted`

```json
{
  "event_id": "msg:<message_id>:deleted",
  "type": "message.deleted",
  "ts": "...",
  "data": {
    "conversation_key": "direct:2",
    "message_id": "<uuid>"
  }
}
```

Отправляется только тем, у кого есть доступ к чату на момент удаления.
Клиент удаляет сообщение из локального кэша (или показывает заглушку).

### 4.4. `notification.created`

```json
{
  "event_id": "notification:42:2026-12-20T10:15:00Z",
  "type": "notification.created",
  "ts": "...",
  "data": {
    "id": "42",
    "event_id": "42:2026-12-20T10:15:00Z",
    "type": "message",
    "conversation_key": "group:<uuid>",
    "title": "Новое сообщение",
    "message": "bob: привет",
    "url": "/group/<uuid>/",
    "icon": "message",
    "count": 1,
    "unread_count": 1,
    "updated_at": "2026-12-20T10:15:00Z"
  }
}
```

События уведомлений адресные: пользователь получает только свои
уведомления; бот — только уведомления своего аккаунта-бота.

### 4.5. `read`

```json
{
  "event_id": "read:direct:2:1:2026-12-20T10:16:00Z|<uuid>",
  "type": "read",
  "ts": "...",
  "data": {
    "conversation_key": "direct:2",
    "user_id": 1,
    "cursor": "2026-12-20T10:16:00Z|<uuid>",
    "read_at": "2026-12-20T10:16:00Z"
  }
}
```

### 4.6. `typing`

```json
{
  "event_id": "typing:<uuid4>",
  "type": "typing",
  "ts": "...",
  "data": {
    "conversation_key": "direct:2",
    "user_id": 1,
    "display_name": "Alice",
    "active": true
  }
}
```

Отправителю собственного `typing` событие не возвращается.

### 4.7. `session.ready`

Приходит сразу после успешного апгрейда, до `ack` на команды:

```json
{
  "event_id": "session:<uuid4>",
  "type": "session.ready",
  "ts": "...",
  "data": {
    "user_id": 1,
    "is_bot": false,
    "connection_id": "<uuid4>",
    "heartbeat_seconds": 25,
    "max_subscriptions": 50
  }
}
```

### 4.8. `ack`

Подтверждение команды (см. 3.1, 3.2): `data` содержит `request_id`,
`command`, `ok` и результат команды (`subscriptions`, `unsubscribed`).

### 4.9. `error`

Ошибка команды или событие превышения лимитов:

```json
{
  "event_id": "error:<uuid4>",
  "type": "error",
  "ts": "...",
  "data": {
    "request_id": "sub-1",
    "code": "forbidden",
    "message": "Нет доступа к чату",
    "details": {"conversation_key": "direct:99"}
  }
}
```

Коды ошибок совпадают с кодами HTTP API (`unauthorized`, `invalid_token`,
`token_revoked`, `forbidden`, `not_found`, `invalid_conversation_key`,
`invalid_cursor`, `rate_limited`, `internal_error`, ...) и дополнены
WS-специфичными: `invalid_command`, `invalid_json`, `message_too_big`,
`too_many_subscriptions`, `upgrade_required`.

Для ошибок доступа действуют те же правила, что и в HTTP API:
`not_found` — несуществующий собеседник/группа/канал, `forbidden` —
нет прав (не участник группы/канала, приватный канал, `muted`,
канал для `typing`). В `details` по возможности указывается
`conversation_key`; при наличии `request_id` он дублируется в `error`
и в `ack`/`error` используется соответствующий `event_id`.

## 5. Resume и порядок

1. Клиент подключается, получает `session.ready`.
2. Отправляет `subscribe` с `after` (последний курсор по чату) или
   `after_event_id`.
3. Сервер подтверждает подписку `ack` и досылает пропущенные события в
   порядке возрастания курсора/времени.
4. Далее события приходят в реальном времени.

Гарантии:

* Порядок событий одного чата — по `(created_at, id)` /= порядку курсора.
  Событие с большим курсором не может прийти раньше события с меньшим в
  рамках одного сокета.
* Доставка — at-least-once: один и тот же `event_id` может прийти дважды
  (например, при переподписке). Клиент дедуплицирует по `event_id`.
* Пропуск событий при разрыве не гарантируется, если буфер resume
  истёк: сервер выставляет `resync_required=true`, клиент делает
  HTTP delta-sync.
* HTTP (`messages/sync`, `notifications/poll`) всегда возвращает
  актуальное состояние независимо от WS.

## 6. Лимиты и закрытие соединения

* Максимальный размер входящего кадра — 64 KiB; превышение — `4409`
  (`message_too_big`).
* Максимум 50 подписок на соединение; лишние ключи в `subscribe`
  отклоняются с `too_many_subscriptions`.
* Максимум 20 команд в секунду на соединение (кроме `pong`); превышение —
  `error` с кодом `rate_limited`, при злоупотреблении — закрытие `4429`.
* Медленный потребитель: если буфер отправки переполнен, сервер закрывает
  сокет `4429 slow_consumer`; клиент переподключается и делает resume.

| Код | Значение |
|---|---|
| `1000` | нормальное закрытие |
| `1001` | сервер уходит (перезапуск/деплой) |
| `1008` | нарушение политики |
| `1011` | внутренняя ошибка сервера |
| `4401` | нет/неверный/отозванный/просроченный токен |
| `4403` | нет доступа (аккаунт отключён/забанен, чужая подписка) |
| `4408` | ping timeout |
| `4409` | кадр слишком большой |
| `4429` | слишком много команд / медленный потребитель |

## 7. Унаследованные события Django `/ws/chat/...`

На время миграции Django отдаёт плоские JSON-события (без конверта).
Они соответствуют новым событиям по смыслу:

| Унаследованный кадр | Новый тип | Отличие |
|---|---|---|
| `{"type":"message.created","message_id","conversation_key","cursor","preview","peer_id","sender_id","message"}` | `message.created` | те же поля находятся в `data`; добавляется `event_id`/`ts` |
| `{"type":"message.deleted","message_id","conversation_key"}` | `message.deleted` | поля в `data` + `event_id` |
| `{"type":"typing","user_id","display_name","conversation_key","active"}` | `typing` | поля в `data` + `event_id` |
| `{"type":"pong"}` | `pong` | без изменений |

События `notification.created`, `read`, `message.updated`, `session.ready`,
`ack`, `error` в унаследованном endpoint не отправляются; уведомления
веб-клиент получает через `GET /api/v1/notifications/poll/` (legacy
`/api/notifications/...`).

## 8. Совместимость и владение

* Контракт v1 стабилен в пределах major-версии `/ws/v1/`.
* Go-реализация (этап 5) обязана соблюдать этот документ и проходить
  контрактные тесты `api/tests/contract/test_ws_contract.py` (запускаются
  против `WS_URL`).
* Источник событий — HTTP-мутации Django/Go, публикующие изменения в
  Redis pub/sub (канал `constanta:events`); WS-сервис только доставляет
  события и проверяет доступ/токены. При недоступности Redis HTTP API
  продолжает работать, а клиенты догоняют состояние polling/sync.
