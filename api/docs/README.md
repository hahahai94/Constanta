# Constanta API — документация

Версия контракта: **1.0** (2026-12-20).

* `api/contracts/openapi.yaml` — машиночитаемая спецификация OpenAPI 3.1.
* `api/contracts/ws.md` — WebSocket-события и команды.
* `api/examples/` — примеры запросов, ответов и ошибок.
* `api/tests/contract/` — чёрный ящик-тесты по `BASE_URL` с валидацией
  ответов по OpenAPI-схеме.

## 1. Два API

| Префикс | Назначение | Аутентификация |
|---|---|---|
| `/api/v1/` | системное API (пользователь, его устройства, боты, чаты) | Bearer-токен устройства `ctd_...` |
| `/openapi/v1/` | открытое API для ботов и интеграций | Bearer-ключ бота `ct_...` |

Сессии Django и старый ключ `User.api_key_hash` (`X-API-Key` /
`Authorization: Bearer ct_...` на старых путях `/api/...`) продолжают
работать на legacy-эндпоинтах и в веб-интерфейсе. В `/api/v1/` ключ бота
не принимается (`403 bot_token_forbidden`), в `/openapi/v1/` ключ обычного
пользователя не принимается (`403 bot_token_required`).

Все ответы — `application/json` (UTF-8), кроме скачивания вложений
(`GET .../attachments/{message_id}/`, которое отдаёт файл). Ошибки,
включая 404/405/415/429/500, — всегда JSON.

## 2. Аутентификация устройств

1. `POST /api/v1/auth/login/` с `username`, `password`, параметрами
   устройства (`device_name`, `platform`, `scopes`, `expires_in_days`)
   возвращает `token` (`ctd_...`) и карточку устройства.
   Вход бота и забаненного/отключённого аккаунта запрещён
   (`401 invalid_credentials`).
2. Токен передаётся в заголовке `Authorization: Bearer ctd_...`.
3. `POST /api/v1/me/devices/` с действующим токеном (scope
   `devices:manage`) создаёт ещё одно устройство; секрет показывается
   один раз.
4. `GET /api/v1/me/devices/` — список устройств, `DELETE
   /api/v1/me/devices/{id}/` — отзыв (идемпотентно).
5. `POST /api/v1/auth/logout/` отзывает текущее устройство.

Задел под 2FA: выдача токена сосредоточена в
`api/account_services.py::issue_device_token`; будущая проверка второго
фактора не меняет контракт клиента (поле `token` появится только после
подтверждения).

## 3. Скоупы токена

| Scope | Что разрешает |
|---|---|
| `profile:read` | `/me/`, поиск пользователей `/users/` |
| `devices:manage` | список/создание/отзыв устройств |
| `bots:manage` | CRUD ботов и ротация ключа |
| `messages:read` | история, sync, вложения, список чатов |
| `messages:write` | отправка и удаление сообщений, посты каналов |
| `groups:read` | список/карточка групп, участники |
| `groups:manage` | создание/изменение/удаление групп, аватар, участники |
| `channels:read` | список/карточка каналов, участники |
| `channels:manage` | создание/изменение/удаление, аватар, join/leave, инвайт |
| `notifications:read` | poll уведомлений и отметка прочитанными |

По умолчанию при входе/создании устройства выдаются все scopes; можно
запросить подмножество (`scopes: [...]`). При нехватке scope —
`403 insufficient_scope` с `details.required_scopes`. У ботов проверка
scopes не применяется.

Ограничения частоты (429 `rate_limited`, заголовок `Retry-After`):
вход — 20/5 мин на IP и 5 неудач/15 мин на username, устройства —
60/мин, боты — 60/мин, сообщения — 60/мин, чтение —
120–300/мин, refresh-poll — 300/мин.

## 4. Ошибки

```json
{
  "error": {
    "code": "insufficient_scope",
    "message": "Недостаточно прав у токена",
    "details": {"required_scopes": ["messages:write"]}
  }
}
```

`code` стабилен и перечислен в `ErrorResponse.error.code` OpenAPI-схемы.
HTTP-статусы:

| Статус | Типичные коды |
|---|---|
| 400 | `validation_error`, `invalid_json`, `invalid_conversation_key`, `invalid_client_key`, `invalid_cursor`, `invalid_reply_to`, `invalid_attachment`, `empty_message`, `message_too_long` |
| 401 | `unauthorized`, `invalid_token`, `token_revoked`, `token_expired`, `invalid_credentials` |
| 403 | `insufficient_scope`, `forbidden`, `account_disabled`, `bot_token_required`, `bot_token_forbidden`, `invite_required` |
| 404 | `not_found`, `attachment_not_found`, `preview_unavailable` |
| 405 | `method_not_allowed` (заголовок `Allow`) |
| 409 | `client_key_conflict`, `username_taken`, `nick_taken`, `device_limit_reached`, `bot_limit_reached`, `group_limit_reached`, `already_member` |
| 415 | `unsupported_media_type` |
| 429 | `rate_limited` (заголовок `Retry-After`) |
| 500 | `internal_error` |

## 5. Форматы данных

* Время — ISO-8601 UTC с суффиксом `Z` (`2026-12-20T10:15:00.123456Z`).
* Идентификаторы сообщений, групп, каналов, устройств — UUID-строки.
  Идентификаторы пользователей и ботов — целые числа.
* `conversation_key`: `direct:<user_id>`, `group:<uuid>`,
  `channel:<uuid>`.
* Сообщение (`Message`) содержит `cursor` (`<created_at>|<uuid>`),
  `sender`, `content`, персональные флаги `is_own`, `is_mentioned`,
  `can_delete`, `show_sender`, `reply_to`, `attachment`.
* Вложения: `attachment` в `Message` имеет URL
  `<base>/attachments/<message_id>/`, `?inline=1` (предпросмотр) и
  `?inline=1&thumb=1` (JPEG-превью изображения).

## 6. Идемпотентность и синхронизация

* `POST /api/v1/messages/` (и `/openapi/v1/messages/`, посты каналов)
  принимают `client_key` (8–64 символов `[A-Za-z0-9._:-]`). Повтор с тем
  же ключом в том же чате возвращает `200` с `replayed=true` и тем же
  сообщением. Ключ, использованный в другом чате или для удалённого
  сообщения, — `409 client_key_conflict`. Хранится 24 часа (до 200 ключей
  на пользователя).
* `POST /api/v1/messages/` возвращает `201` с `message`, `message_id`,
  `conversation_key`, `cursor`, `event_id`, `replayed`.
* `GET /api/v1/messages/sync/?conversation_key=...&after=<cursor>&limit=30`
  — сообщения строго новее курсора, по возрастанию, `has_more`; без
  `after` — хвост чата.
* `GET /api/v1/messages/history/?conversation_key=...&before=<cursor>&limit=30`
  — страница старых сообщений до курсора: `has_earlier`,
  `earlier_cursor`, `latest_cursor`.
* `GET /api/v1/notifications/poll/?since=<ISO-8601>` — до 20 сгруппированных
  событий с `updated_at > since`, новый `cursor` и счётчики шапки.
* `POST /api/v1/notifications/read-all/` — отметить всё прочитанным.
* Клиент хранит сообщения локально и считает `id` + `cursor` ключом
  дедупликации; события WebSocket (`event_id`) дедуплицируются отдельно.

## 7. Боты

1. Владелец (обычный пользователь) с scope `bots:manage` вызывает
   `POST /api/v1/me/bots/` с `username` (5–25 символов) — создаётся
   аккаунт с `is_bot=true`, `bot_owner=<владелец>`, непригодным паролем и
   API-ключом `ct_...`. Ключ показывается один раз.
2. Бот ходит в `/openapi/v1/` с `Authorization: Bearer ct_...`.
3. `PATCH /api/v1/me/bots/{id}/` — `display_name`, `bio`, `is_active`;
   `POST /api/v1/me/bots/{id}/rotate-key/` — новый ключ (старый сразу
   перестаёт работать); `DELETE` — удаление бота.
4. Бот может искать пользователей, читать и отправлять сообщения в личные
   чаты (активным пользователям), в группы, где состоит, и в каналы, где
   он владелец/админ; получать вложения и уведомления.
5. Вход по паролю для бота невозможен (ни через API, ни через веб).

## 8. WebSocket

Строгий endpoint `/ws/v1/` отдаёт Go-сервис (`realtime/`), контракт —
`api/contracts/ws.md`: конверт `{event_id, type, ts, data}`, команды
`subscribe`/`unsubscribe`/`read`/`typing`/`ping`, resume по `after` или
`after_event_id`, `resync_required` при недоступной истории, коды закрытия
`4401`/`4403`/`4408`/`4409`/`4429`. Унаследованный Django `/ws/chat/...`
работает на время миграции (nginx направляет `/ws/v1/` в Go, `/ws/chat/` в
Django); инструкция по запуску — `realtime/README.md`.

## 9. Контрактные тесты

HTTP-контракт (против Django или Go одинаково):

```powershell
# сервер уже запущен на BASE_URL
$env:BASE_URL='http://127.0.0.1:8000'
uv run python -m unittest api.tests.contract.test_contract -v
```

WebSocket-контракт (нужны запущенные Django, Go realtime и Redis):

```powershell
$env:BASE_URL='http://127.0.0.1:8000'
$env:WS_URL='ws://127.0.0.1:8081/ws/v1/'
$env:CONTRACT_USER_A='contract_alice'
$env:CONTRACT_USER_B='contract_bob'
$env:CONTRACT_USER_C='contract_stranger'
uv run python -m unittest api.tests.contract.test_ws_contract -v
```

Переменные окружения:

* `BASE_URL` — адрес сервера (по умолчанию `http://127.0.0.1:8000`).
* `CONTRACT_USER_A`, `CONTRACT_USER_B`, `CONTRACT_PASSWORD` — учётные
  записи для тестов; если не заданы, тест создаёт их через Django ORM
  (только для Django/общей БД).
* `CONTRACT_BOT_OWNER` — необязательно.
* `WS_URL` — для WS-тестов (`ws://host:port/ws/v1/`); без `WS_URL` и
  `BASE_URL` оба набора пропускаются.
* `CONTRACT_SESSION_COOKIE` — необязательно: `sessionid` Django для
  cookie-аутентификации WS (same-origin и чужой `Origin`).

Против Go-реализации тот же набор запускается с тем же `BASE_URL`; для
изолированной БД предварительно создайте пользователей и передайте их
через переменные окружения.
