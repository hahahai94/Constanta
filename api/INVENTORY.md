# Constanta API — инвентаризация после перехода на JSON-only

Дата: 2026-12-20. Состояние: этап 1 завершён (все JSON-ответы и WS-события
отдают данные, HTML-рендер убран из API и перенесён в `static/js/chat-render.js`).

## 1. HTTP-эндпоинты

### 1.1. JSON API (текущие пути, до `/api/v1/`)

| Метод и путь | Назначение | Аутентификация | Тело/параметры | Ответ | Лимит |
|---|---|---|---|---|---|
| `POST /api/send/` | Отправить личное/групповое сообщение | сессия или API-ключ (`Authorization: Bearer`, `X-API-Key`) | multipart/form или form: `content`, `user_id` \| `group_id`, `reply_to_id`, `attachment`, `client_key` | `{status:"ok", message, message_id, cursor, preview, peer_id}`; ошибки `{status:"error", message}` | 20/60с |
| `GET /api/poll/?user_id=\|group_id=\|channel_id=&after=` | Догнать новые сообщения/посты | сессия или API-ключ | `after` — курсор `ISO8601\|uuid`; без `after` — хвост из `POLL_MAX_MESSAGES=30` | `{messages:[Message], preview, peer_id, count, cursor}` | 300/60с |
| `GET /api/chat-list/` | Список личных чатов для сайдбара | сессия | `active_user_id` (или `user_id`) | `{chats:[ChatListItem], unread_total}` | — |
| `POST /api/channel/<uuid>/post/` | Опубликовать пост канала | сессия или API-ключ; роль owner/admin | `content`, `reply_to_id`, `attachment`, `client_key` | `{status:"ok", message, message_id, cursor}` | 10/60с |
| `POST /api/message/<uuid>/delete/` | Мягко удалить сообщение | сессия или API-ключ; автор или право `delete_messages` в группе | — | `{status:"ok"}` | 30/60с |
| `GET /api/heartbeat/` | Отметить присутствие | сессия | — | `{status:"ok", online_count}` (см. `api.py`) | 60/60с |
| `POST /api/set-role/` | Сменить роль/права участника группы | сессия | JSON или form: `group_id`, `user_id`, `role`, `permissions` | `{status:"ok"}` | 10/60с |
| `POST /api/mute-member/` | Заблокировать/разблокировать участника | сессия | `group_id`, `user_id`, `muted` | `{status:"ok"}` | 10/60с |
| `POST /api/remove-member/` | Исключить участника группы | сессия | `group_id`, `user_id` | `{status:"ok"}` | 10/60с |
| `POST /api/add-member/` | Добавить участника в группу | сессия | `group_id`, `username` | `{status:"ok"}` | 10/60с |
| `POST /groups/<uuid>/settings/` | Изменить название/описание/аватар группы | сессия | multipart: `name`, `description`, `avatar`, `remove_avatar` | `{status:"ok"}` | 10/60с |
| `GET /api/me/` | Проверка ключа/сессии | сессия или API-ключ | — | `{status:"ok", id, username, nick}` | — |
| `GET /notifications/poll/?since=` | Недавние непрочитанные уведомления и счётчики | сессия | `since` — ISO8601 | `{events:[NotificationEvent], cursor, unread_*_count}` | 120/60с |
| `GET /download/<uuid>/` | Скачать/показать вложение (`?inline=1&thumb=1`) | сессия или API-ключ, проверка доступа к чату | — | файл (`FileResponse`) / 404 | — |

### 1.2. XHR-фрагменты на страницах (временные, до `/api/v1/`)

Раньше возвращали `html`. Сейчас возвращают JSON:

| Метод и путь | Заголовок | Ответ |
|---|---|---|
| `GET /?user_id=<id>&before=<cursor>` | `X-Requested-With: XMLHttpRequest` | `{messages:[Message], has_earlier, earlier_url}` |
| `GET /group/<uuid>/?before=<cursor>` | `X-Requested-With: XMLHttpRequest` | `{messages:[Message], has_earlier, earlier_url}` |
| `GET /channel/<uuid>/?before=<cursor>` | `X-Requested-With: XMLHttpRequest` + `before` в query | `{posts:[Message(kind=channel)], has_earlier, before}` |

Эти ручки привязаны к HTML-страницам и должны уйти в `/api/v1/` (история
сообщений) при переходе на версионированный контракт; страницы продолжают
рендерить начальное окно серверными шаблонами.

### 1.3. HTML-страницы и формы (не API)

`/`, `/auth/`, `/logout/`, `/profile/`, `/profile/api-key/`, `/users/`,
`/notifications/`, `/notifications/read-all/`, `/notifications/<uuid>/`,
`/groups/`, `/group/<uuid>/`, `/channels/`, `/channel/<uuid>/`, формы
создания/редактирования/подписки/приглашений и `/admin/`. Отдают HTML и
редиректы; в контракт `/api/v1/` не входят.

## 2. Формы данных (черновые, этап 1)

### `Message`

```
id: uuid string
kind: "direct" | "group" | "channel"
cursor: string                  // ISO8601|uuid
sender: {id, username, display_name, avatar_url}
content: string
created_at: ISO8601             // UTC/смещение из БД
created_time: "HH:MM"           // часовой пояс проекта (для шаблонного вида)
created_label: "dd.mm.YYYY HH:MM"
mentions: [int]                 // id упомянутых
is_mentioned: bool
is_own: bool
show_sender: bool               // группа и не своё
can_delete: bool
preview: string                 // Message.preview_text
reply_to: null | {id, sender_username, preview, content, is_deleted}
attachment: null | {
  type, url, download_url, inline_url, thumb_url,
  original_name, name, size
}
```

### `ChatListItem`

```
user: {id, username, display_name, avatar_url}
href, conversation_key: "direct:<id>"
unread_count: int
preview: string                 // Message.preview_text последнего
is_active: bool
```

### `NotificationEvent`

```
id, type, conversation_key, title, message, url, icon,
count, unread_count
```

### WS-события (Channels, слой Django)

| Событие | Кому | Поля |
|---|---|---|
| `message.created` | участникам чата, персонально каждому | `type, message_id, conversation_key, cursor, preview, peer_id, sender_id, message: Message` |
| `message.deleted` | участникам чата | `type, message_id, conversation_key` |
| `typing` | другим участникам личного чата/группы (не канал) | `type, user_id, display_name, conversation_key, active` |
| `pong` | отправителю `ping` | `type` |

Персональная сериализация в consumer: `message` считается под конкретного
получателя (своё/чужое, право удаления, показать отправителя, упоминание).

## 3. Polling, WebSocket и курсоры

- Курсор = `created_at.isoformat() + "|" + uuid`. Сравнение лексикографически
  по времени (микросекунды) и uuid как tie-breaker; старые курсоры без `|id`
  поддерживаются.
- `api_poll` без `after` отдаёт последние `POLL_MAX_MESSAGES=30` в
  хронологическом порядке (не начало истории). С `after` — следующие 30
  старейших новее курсора. При непустом ответе чат (кроме неподписанного
  публичного канала) помечается прочитанным.
- Клиент (`chat-messages.js`, `channel.js`) при получении WS-событий
  подставляет `message` в DOM (дедуп по `data-message-id`, лимит окна
  `MESSAGE_DOM_LIMIT=90`, фильтр `filterMessagesAfterCursor`), а polling
  остаётся резервом и догоном; интервал 5с при живом WS, 2с без него с
  экспоненциальным backoff до 30с, в скрытой вкладке опрос остановлен.
- Догон — до `CATCHUP_PAGES=20` страниц по 30 сообщений с паузой 200мс;
  при 429/ошибке повтор через 2с.
- `notification_poll` — курсор `since` (ISO8601), отдаёт до 20 групп
  уведомлений с `updated_at > since`, счётчики и новый `cursor`.
- WS-группы: `chat_direct_<min>_<max>`, `chat_group_<uuid без дефисов>`,
  `chat_channel_<uuid без дефисов>`. Авторизация — Django-сессия через
  `AuthMiddlewareStack` + проверка членства/видимости и ревокации при каждом
  событии; закрытие кодом `4401`/`4403`.

## 4. Что дублируется / мёртвое / временное

- Две формы сообщений: шаблоны `templates/parts/*.html` (для начального
  рендера страниц) и `static/js/chat-render.js` (для динамики). Это
  сознательный дубль на время перехода: серверные шаблоны остаются для
  первого экрана, JSON — источник для обновлений.
- `chat/serializers.py::serialize_notification_event` пока не используется:
  `notification_poll` собирает событие вручную в `users/views/notifications.py`.
- XHR-фрагменты (`main_chat`, `group_chat`, `channel_view`) — временные ручки,
  дублирующие будущий `GET /api/v1/conversations/.../messages`.
- `api_heartbeat` — простой in-memory/кэш-счётчик онлайна; не входит в
  переносимый контракт без отдельного решения.
- Единый ключ `User.api_key_hash` (один на аккаунт, без срока/устройства)
  заменяется токенами устройств в этапе 4; старый ключ нужно сохранить для
  обратной совместимости на время миграции.
- Формат ошибок сейчас разный: `{status:"error", message}` в chat-API и
  `{status:"error", message}`/HTML-429 у rate-limit. В контракте — единый
  `{error:{code, message, details}}`.
- `Message.mentions` хранится JSON-строкой, наружу отдаётся списком id.
- Полей ботов (`is_bot`, привязка к аккаунту, запрет входа паролем) и
  отдельного `/openapi/v1/` пока нет.

## 5. Кандидаты в контракт и порядок переноса

1. Системное API `/api/v1/` (Bearer устройства, владелец — аккаунт):
   `me`, `send`, `poll`/sync, `chat-list`, история диалогов/групп/каналов,
   `channel post`, `delete`, управление группой, `notifications/poll`,
   вложения.
2. Открытое API `/openapi/v1/` (боты и интеграции): те же сообщения/события
   через API-ключ бота, привязка к владельцу, отдельные scopes.
3. Realtime: WebSocket-контракт с `event_id`, `type`, `data`, resume по
   курсору; Django-слой Channels остаётся эталоном на время переноса в Go.
4. Для strangler-переноса в Go в первую очередь: `auth/me`, `send`, `poll`,
   `chat-list`, `notifications/poll`, затем остальные.

## 6. Хранилище и совместимость

- Владелец схемы — Django; миграции только аддитивные (новые таблицы/поля,
  без удаления и переименования существующих).
- Данные сообщений, курсоры (`created_at`, uuid) и `client_key` в
  `MessageClientRequest` не меняются.
- Для токенов устройств и ботов добавляются отдельные таблицы; старые
  сессии и `User.api_key_hash` продолжают работать до отключения.
