# Итог аудита Constanta

Аудит проводился только чтением кода. Тесты на момент проверки: Django — **827 OK (21 skipped)**, Go `go test ./...` — **ok**, `go vet` без замечаний. Критических уязвимостей вроде SQL-инъекций, RCE, обхода авторизации или XSS не найдено; основные находки — функциональные баги, гонки и несогласованности между Django- и Go-реализациями.

---

## Средний приоритет

### 1. Теряются уведомления, если между опросами изменилось больше 20
- **Django:** `api/services.py:619-626` (`sync_notifications`)
- **Go:** `realtime/internal/server/rest_handlers.go:474-483` (`handlePollNotifications`)
- Выборка: `updated_at > since AND updated_at <= cursor ORDER BY updated_at DESC LIMIT 20`, при этом клиенту возвращается `cursor = now`.
- Если изменилось 21+ непрочитанных уведомления, 21-е и более старые по `updated_at` не попадут в ответ, но курсор уйдёт вперёд — при следующем запросе они уже никогда не будут отданы. Счётчики (`summary`) при этом обновятся, поэтому пользователь увидит расхождение «счётчик есть, события нет».
- **Рекомендация:** возвращать курсор по минимальному/последнему фактически отданному `updated_at` либо пагинировать до опустошения, либо не двигать курсор дальше `LIMIT`-окна.

### 2. Нельзя обновить бота, отправив его текущий `display_name`
- **Django:** `api/account_services.py:286-315` (`_validate_display_name`), `378-383` (`update_bot`)
- **Go:** `realtime/internal/server/rest_account.go:544-567` (`validateDisplayName`), `handleBots` (обновление)
- Проверка уникальности ника: `User.objects.filter(nick=nick).exists()` / `SELECT 1 FROM users WHERE nick = ?` не исключает самого редактируемого бота.
- Любой клиент, который делает `PATCH` с полным объектом (включая неизменённый `display_name`), получает `409 nick_taken`.
- **Рекомендация:** исключать `id = bot.id` (или проверять «ник изменился»).

### 3. Django-реплей `client_key` не проверяет, к какому чату относится ключ
- **Django:** `chat/views/api.py:99-111` (`_replay_client_message`), вызовы в `send_message` (~195-197) и `api_channel_post`
- **Go:** `realtime/internal/server/rest_messages.go` (`replayClientMessage`) — наоборот, сверяет `conv.Kind` и возвращает `409 client_key_conflict`.
- В Django повторная отправка того же `client_key`, но с другим `user_id`/`group_id`/каналом вернёт исходное старое сообщение (из другого чата) как успешный ответ. Утечки чужих данных нет — запись принадлежит тому же `user`, — но API нарушает контракт идемпотентности: клиент считает, что сообщение ушло в новый чат.
- **Рекомендация:** хранить/сверять целевой чат (или проверять `replayed.receiver_id/group_id/channel_id`).

### 4. Список устройств может скрывать активные токены, а лимит устройств подвержен гонке
- **Django:** `api/account_services.py:137-143` (`issue_device_token`), `207-212` (`list_devices`)
- **Go:** `realtime/internal/server/rest_account.go:415-419` (`handleDevices`), `issueDevice`
- `list_devices`/`handleDevices` берут последние 50 записей **включая отозванные**, а лимит `MAX_DEVICES_PER_USER = 50` считается только по активным. Если у пользователя накопились отозванные устройства, старый, но всё ещё действующий токен выпадает из списка и его нельзя отозвать через UI/API.
- В обеих реализациях проверка лимита и создание устройства не защищены транзакцией/блокировкой: параллельные запросы могут превысить лимит в 50.
- **Рекомендация:** сортировать/фильтровать список активных отдельно (или не ограничивать отозванные), а проверку лимита делать под `transaction.atomic()` + блокировкой либо уникальным ограничением.

### 5. `Content-Disposition` и inline Content-Type
- **Django:** `chat/views/api.py:160-176` (`_safe_filename`, `_content_disposition_header`), `721-757` (`download_attachment`)
- **Go:** `realtime/internal/server/rest_attachments.go:206-275` (`safeFilename`, `contentDispositionHeader`), `handleAttachment`
- **Обратный слэш `\` не вырезается** из имени в обоих бэкендах. В `filename="..."` это ломает разбор заголовка некоторыми клиентами (экранирование кавычек внутри quoted-string).
- В Django `_safe_filename` regex `[^\x20-\x7E\u0080-\uFFFF]` **оставляет управляющие символы C1** (`U+0080–U+009F`), Go их удаляет — расхождение поведения и лишние управляющие символы в заголовке.
- `inline` Content-Type определяется по **клиентскому `original_name`** (`mimetypes.guess_type` / `guessContentType`), а не по нормализованному расширению/содержимому. PNG с именем `x.svg` отдаётся как `image/svg+xml`. `X-Content-Type-Options: nosniff` снижает риск эксплуатации, но тип ответа неверный; для не-inline Go берёт тип по серверному пути, а Django — по имени.
- **Рекомендация:** удалять `\` и C1, брать Content-Type из серверного расширения/фактического типа, а не из пользовательского имени.

### 6. `handleSearchUsers` загружает всю таблицу пользователей
- **Go:** `realtime/internal/server/rest_handlers.go:70-109`
- Запрос `SELECT ... FROM users WHERE is_active = 1 AND banned_at IS NULL ORDER BY username` без `LIKE` и `LIMIT`; фильтрация по `q` и лимит 50 — уже в Go. На большой базе каждый поиск читает всех пользователей; при пустом `q` читает до 51-й строки, но при редком совпадении — всю таблицу.
- **Рекомендация:** перенести фильтрацию и `LIMIT 50` в SQL (`LOWER(username) LIKE ? OR LOWER(nick) LIKE ?`).

### 7. Гонки при создании ботов и проверке лимитов групп/каналов
- **Django:** `api/account_services.py:344-371` (`create_bot`), `api/chat_services.py` (`create_group`, `create_channel`)
- **Go:** `realtime/internal/server/rest_account.go:593-680` (`handleBots`), `rest_groups.go:324+` (`handleCreateGroup`), `rest_channels.go:225+` (`handleCreateChannel`)
- `COUNT` лимитов выполняется до `transaction.atomic()`/`BeginTx`, поэтому параллельные запросы обходят лимиты 50 ботов/групп/каналов.
- Дополнительно:
  - Django `create_bot`: любая `IntegrityError` (в т.ч. конфликт `nick`) маскируется под `409 username_taken` (`account_services.py:369-370`).
  - Go `handleBots` при `INSERT`: любая `isUniqueViolation` также маппится в `username_taken` (~строка 663).
- **Рекомендация:** проверять лимит внутри транзакции с блокировкой или отделять конфликт `nick` от `username`.

---

## Низкий приоритет / несогласованности

### 8. `can_delete` для сообщений каналов всегда `false`
- **Django:** `chat/serializers.py:142-158` — `can_delete = kind != 'channel' and (...)`.
- **Go:** `realtime/internal/server/rest_serialize.go` (`serializeMessage`, `kind != "channel" && ...`).
- При этом `delete_message` в Django (`chat/views/api.py:683-694` → `can_delete_message`) и Go `handleDeleteMessage` разрешают автору удалить свой пост канала. Клиент не показывает кнопку удаления, хотя API-запрос пройдёт.
- **Рекомендация:** убрать запрет по `kind == "channel"` либо отключить удаление автором в бэкенде — привести к одному контракту.

### 9. Сброс rate-limit при успешном логине в Go
- **Go:** `realtime/internal/server/rest_account.go:348` — `limiter.clear(limiterKey)` после успешного входа.
- **Django:** `users/views/auth.py` — комментарий прямо говорит, что счётчики не сбрасываются успешным входом (защита от подбора с чередованием успешных/неуспешных попыток).
- **Рекомендация:** убрать `clear` для соответствия Django-политике.

### 10. Rate limiter в Go fail-open при недоступности Redis
- **Go:** `realtime/internal/server/rest_ratelimit.go` (`redisAllow`) возвращает `true` при ошибке Redis/декодирования. Это осознанно по комментарию, но при отказе Redis лимиты логина/отправки полностью отключаются.
- **Рекомендация:** хотя бы для `auth_login`/`send` при ошибке Redis переходить на локальный in-memory лимитер, а не разрешать всё.

### 11. `authenticateDevice` пишет в БД на каждый запрос
- **Go:** `realtime/internal/server/rest.go:309` — `UPDATE device_tokens SET last_used_at = ? WHERE id = ?` на каждый аутентифицированный REST-запрос, включая `GET`.
- **Рекомендация:** обновлять `last_used_at` с троттлингом (например, если прошло > 60 секунд) или батчем/асинхронно.

### 12. Go `validateImageBytes` принимает TIFF/ICO, которых нет в `imageExtensions`
- **Go:** `realtime/internal/server/rest_uploads.go:233+` (`validateImageBytes`) и `imageExtensions`.
- Валидатор распознаёт TIFF/ICO как изображение, но при последующем определении расширения они не поддерживаются → пользователь получает вводящее в заблуждение «Неподдерживаемый формат изображения».
- **Рекомендация:** синхронизировать списки форматов или явно отклонять их в валидаторе.

### 13. Наивное время трактуется по-разному в разных эндпоинтах
- Уведомления (`since`): Django `api/services.py:615-616` и Go `rest_handlers.go:465-469` трактуют наивное время как **UTC**.
- Курсоры сообщений/WS (`parse_poll_cursor` / `parsePollCursor`): как **Asia/Vladivostok**.
- Обе пары Django↔Go согласованы между собой, но единый ISO-контракт без таймзоны даёт сдвиг на 10 часов в зависимости от ручки.
- **Рекомендация:** требовать таймзону или документировать разное поведение.

### 14. Мелочи контракта и модели
- **Django `_parse_expires_at`** (`api/account_services.py`) принимает float `1.0` как целое число дней, Go `parseExpiresAt` строже — расхождение валидации.
- **Django `channel_join_by_invite`** (`api/views.py`) требует scope `channels:manage`, хотя присоединение по инвайту логичнее относить к `channels:read`/отдельному scope. Возможна странность для клиентов с минимальными правами.
- **Go `handleGroupMembersAdd`** (`rest_groups.go`) записывает `permissionKeysJSON()` (все права) даже участнику с ролью `member`. Сейчас безвредно, т.к. `groupPermissionsFor` отдаёт права только owner/admin, но данные избыточны и при изменении логики могут стать дырой.
- **Django `_publish_created_notifications`** (`chat/utils/notifications.py`) берёт `before_id` глобально и затем выбирает `id__gt=before_id AND user_id__in` — при параллельных вставках может опубликовать чужие/ещё не закоммиченные уведомления.
- **Django `notify_message_recipients`**: чтение `existing_ids` без блокировки + `bulk_create`; fallback `_claim_message_notification` ловит `IntegrityError`, вероятность потери счётчика мала, но логика хрупкая.
- **Django `create_task_list`** (`tasks/views.py`) — проверка лимита списков вне транзакции (мелкая гонка).
- **Django `download_attachment`**: основной ответ без `Cache-Control`, Go ставит `no-store`; превью в Django кешируется на сутки (`private, max-age=86400`).
- **Django `login`/`api_send` и др.**: мелкие расхождения лимитов/периодов между Django и Go стоит проверить отдельно, если планируется переключение трафика между бэкендами.

---

## Что проверено и признано корректным

- **XSS/шаблоны:** в `templates/` нет `|safe`, `mark_safe`, `autoescape off`; `static/js/*` используют `textContent`/DOM API, `escapeHtml`, проверку `isSafeLocalUrl`; `render_mentions` экранирует HTML.
- **Доступ к сообщениям/вложениям:** `_user_can_access_message`, `can_delete_message`, Go `CheckConversationAccess`, `userCanAccessAttachmentMessage` (удалённые отсекаются, приватный канал требует членства).
- **Загрузки:** `normalize_upload`/`normalize_avatar` определяют тип по содержимому, лимит пикселей 30M в Go; аватары групп валидируются.
- **Права групп/каналов:** `handleGroupMembersAdd`, `handleUpdateGroupMember`, `handleRemoveGroupMember`, `handleChannelJoin*`, `handleChannelLeave`, `handleChannelInviteRegenerate`, `handleChannelMembers` — проверки прав/владельца на месте.
- **Устройства/боты:** привязка устройства к `user_id` в `handleDeviceDelete`; отзыв токена и `publishControl(disconnect)`; `handleAuthLogout` отзывает текущий токен.
- **Задачи (`tasks/views.py`):** запросы скоупятся по владельцу/списку, `select_for_update` для лимита задач, IDOR не найдено.
- **Клиентский JS:** `chat-socket.js` (переподключение, обработка 4401/4403), `chat-common.js`, `channel.js`, `app.js`, `theme.js` — опасного `innerHTML` с пользовательскими данными нет; `viewerImg.src`/`viewerDownload.href` получают только серверные URL.

## Что осталось вне глубокого аудита

- `clients/sdk`, `clients/bots`, `desktop/*` — глубоко не проверялись на логические баги/утечки; при необходимости можно пройти отдельно.
- Поведение при реальных параллельных запросах (гонки из п. 4 и 7) подтверждено чтением кода, а не нагрузочным тестом.
