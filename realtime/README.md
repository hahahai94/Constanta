# Constanta Realtime (Go)

Go-сервис WebSocket-контракта `/ws/v1/` и нативная часть HTTP API
`/api/v1/`, `/openapi/v1/` (этапы 5–6 плана перехода API на Go).
Он принимает WebSocket-соединения, проверяет токены устройств/ботов и доступ
к чатам по общей БД, подписывается на Redis pub/sub `constanta:events` и
доставляет события по контракту [`api/contracts/ws.md`](../api/contracts/ws.md).

Нативно в Go перенесены ручки: `me`, `users`, `conversations`,
`messages` (создание/sync/history/удаление), `notifications`
(poll/read-all), `auth/login`, `auth/logout`, `me/devices` (список,
создание, отзыв), `me/bots` (CRUD и `rotate-key`), скачивание вложений
(`/attachments/{id}/`, включая `inline`/`thumb`), группы
(`/api/v1/groups/...`: CRUD, участники, права, аватар) и каналы
(`/api/v1/channels/...`: CRUD, подписка/выход, приглашения, участники,
аватар; посты `POST /api/v1/channels/{id}/posts/` и
`POST /openapi/v1/channels/{id}/posts/`). Остальные маршруты
(`/internal/...`, legacy API) прозрачно проксируются в Django через
`DJANGO_INTERNAL_URL`.

## Сборка и запуск

Нужен Go 1.22+ (проверено на 1.27) и доступный Redis.

```powershell
cd realtime
go build -o ..\.tmp\constanta-ws.exe .\cmd\ws
```

Переменные окружения:

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `WS_ADDR` | `127.0.0.1:8081` | адрес HTTP/WS-листенера |
| `DATABASE_URL` | `sqlite:///db.sqlite3` | БД Django: `sqlite:///path`, `mysql://user:pass@host:3306/db` |
| `WS_REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis pub/sub и журнал resume |
| `DJANGO_INTERNAL_URL` | `http://127.0.0.1:8000` | Django для cookie-сессии (`/internal/ws-auth/`) |
| `WS_INTERNAL_SECRET` | `SECRET_KEY` | общий секрет заголовка `X-Internal-Secret` с Django |
| `WS_ALLOWED_ORIGINS` | — | дополнительные разрешённые `Origin` через запятую (кроме `Host`) |
| `WS_MAX_FRAME_BYTES` | `65536` | лимит входящего WS-кадра (`64 KiB`) |
| `WS_MAX_SUBSCRIPTIONS` | `50` | максимум подписок на соединение |
| `WS_MAX_COMMANDS_PER_SECOND` | `20` | команд в секунду на соединение |
| `WS_RATE_LIMIT_HARD_CLOSE` | `50` | порог закрытия `4429` за злоупотребление |
| `WS_HEARTBEAT_SECONDS` | `25` | период WS ping |
| `WS_PONG_TIMEOUT_SECONDS` | `60` | таймаут закрытия `4408` |
| `WS_REVALIDATE_SECONDS` | `10` | период перепроверки токена/доступа |
| `WS_SEND_QUEUE` | `256` | размер очереди исходящих кадров на сокет |
| `WS_EVENT_LOG_MAX` | `200` | длина журнала resume на пользователя и чат |
| `WS_EVENT_LOG_TTL` | `86400` | TTL журнала resume в Redis, секунд |
| `WS_EVENTS_ENABLED` | `true` | публиковать события REST-мутаций в Redis для WS |
| `MAX_MESSAGE_LENGTH` | `2000` | предельная длина текста сообщения |
| `FILE_UPLOAD_MAX_MEMORY_SIZE` | `10485760` | лимит вложения (совпадает с Django) |
| `MEDIA_ROOT` | `../media` | корень вложений/превью (если пусто — поиск `media`, `../media`) |
| `USE_X_FORWARDED_FOR` | `false` | доверять `X-Forwarded-For` от доверенных прокси для IP-лимитов |
| `TRUSTED_PROXIES` | — | список IP доверенных прокси через запятую |
| `DJANGO_SECRET_KEY` | `SECRET_KEY` | ключ для локальной проверки подписи cookie-сессий |
| `CACHE_BACKEND`, `CACHE_LOCATION` | — | если backend redis (как у Django) — `CACHE_LOCATION` становится адресом общих лимитов |
| `RATE_LIMIT_REDIS_URL` | из `CACHE_LOCATION` | явный Redis для общих с Django лимитов частоты |
| `RATE_LIMIT_KEY_PREFIX` | `:1:ratelimit:` | префикс ключей `django_redis` (совпадает с Django) |
| `MIGRATE_ON_START` | `false` | применить миграции схемы Go перед стартом `cmd/ws` |

Для общего с Django Redis-кэша включите `CACHE_BACKEND=django_redis.cache.RedisCache`
и `CACHE_LOCATION=redis://127.0.0.1:6379/1` (или задайте `RATE_LIMIT_REDIS_URL`).
Go пишет счётчики тем же pickle-форматом, что `django_redis`, поэтому лимит
сохраняется при переключении backend между Django и Go.

Пример локального запуска (Django с общей БД и Redis):

```powershell
# Django: события и внутренняя авторизация
$env:DATABASE_URL='sqlite:///db.sqlite3'
$env:WS_EVENTS_ENABLED='1'
$env:WS_INTERNAL_SECRET='local-ws-secret'
uv run manage.py runserver 127.0.0.1:8000

# Go realtime
cd realtime
$env:DATABASE_URL='sqlite:///../db.sqlite3'
$env:WS_REDIS_URL='redis://127.0.0.1:6379/0'
$env:DJANGO_INTERNAL_URL='http://127.0.0.1:8000'
$env:WS_INTERNAL_SECRET='local-ws-secret'
$env:WS_ADDR='127.0.0.1:8081'
go run .\cmd\ws
```

Проверка:

```powershell
Invoke-WebRequest http://127.0.0.1:8081/healthz -UseBasicParsing
# {"status":"ok"}
```

Для `DATABASE_URL` на MySQL (как в `docker-compose.yml`) сервис использует
`github.com/go-sql-driver/mysql`; SQLite — `modernc.org/sqlite` (без CGO).

## nginx и переключение

Готовые конфиги лежат в [`deploy/nginx/`](../deploy/nginx):

* `constanta.conf` — включается в `http{}`; проксирует `/api/v1/` и
  `/openapi/v1/` на переключаемый upstream `constanta_api`, `/ws/v1/` и
  `/healthz` — всегда на Go, остальное (`/ws/chat/`, `/`, `/media/`,
  админка) — на Django. `client_max_body_size 25m`, `X-Forwarded-For`
  перезаписывается `$remote_addr` (подмена клиентом не проходит).
* `api-upstream-go.conf` — `upstream constanta_api` смотрит в Go (`127.0.0.1:8081`).
* `api-upstream-django.conf` — откат `upstream constanta_api` в Django (`127.0.0.1:8000`).

Установка и переключение (nginx должен видеть каталог `/etc/nginx/constanta`):

```bash
mkdir -p /etc/nginx/constanta
cp /etc/nginx/constanta/api-upstream-go.conf /etc/nginx/constanta/api-upstream.conf
nginx -t && nginx -s reload
```

Откат API на Django:

```bash
cp /etc/nginx/constanta/api-upstream-django.conf /etc/nginx/constanta/api-upstream.conf
nginx -t && nginx -s reload
```

Обратно на Go — тем же способом с `api-upstream-go.conf`. Оба сервиса
работают с одной БД и общим `MEDIA_ROOT`; Go не хранит состояния между
запросами, а превью вложений, созданные одним backend, отдаются другим.

Для работы за nginx задайте обоим сервисам одинаковые
`USE_X_FORWARDED_FOR=1` и `TRUSTED_PROXIES=127.0.0.1`, а также общий
`RATE_LIMIT_REDIS_URL`/`CACHE_LOCATION` (см. таблицу выше).

## Как устроено

* `internal/server/server.go` — HTTP-листенер, `/healthz`, `/ws/v1/`,
  JSON-ошибки handshake (`401`/`403`/`405`/`426`, `WWW-Authenticate: Bearer`).
* `internal/server/auth.go` — выбор токена из `Authorization`,
  субпротокола `constanta.v1` + `bearer.<token>` или cookie-сессии Django;
  проверка `Origin`; cookie-сессия проверяется локально.
* `internal/server/django_session.go` — локальная проверка Django-сессии
  (`django_session`, подпись/сжатие `session_data`, метка пароля, активность,
  бан) без обращения к Django по HTTP.
* `internal/server/store.go` — доступ к БД: проверка токенов/ботов, доступ к
  чатам, `MarkConversationRead`, курсоры сообщений.
* `internal/server/hub.go` — Redis pub/sub `constanta:events`, доставка по
  socket_id/user_id/subscriptions, control-команды `disconnect`, журнал
  resume `constanta:ws:log:<user_id>:<key>`.
* `internal/server/conn.go` — протокол: `session.ready`, команды
  `subscribe/unsubscribe/read/typing/ping`, `ack`/`error`, лимиты и коды
  закрытия (`4401`, `4403`, `4408`, `4409`, `4429`), `computeReplay`.
* `internal/server/protocol.go` — разбор `conversation_key`, курсоров,
  сравнение курсоров и валидация кадров.
* `internal/server/rest.go` — маршрутизация `/api/v1/` и `/openapi/v1/`,
  Bearer-аутентификация, лимиты частоты, IP-клиент с учётом прокси,
  прозрачный прокси в Django для непереведённых ручек.
* `internal/server/rest_handlers.go`, `rest_messages.go`, `rest_notify.go`,
  `rest_serialize.go`, `rest_uploads.go` — нативные ручки `me`/`users`/
  `conversations`, сообщения, уведомления, сериализация и загрузка файлов.
* `internal/server/rest_account.go`, `rest_passwords.go` — логин/логаут,
  устройства, боты и проверка Django-хэшей паролей (`pbkdf2_sha256`,
  `pbkdf2_sha1`, `md5`).
* `internal/server/rest_attachments.go`, `previews.go` — отдача вложений,
  генерация JPEG-превью нативно в Go и проверка доступа к сообщению.
* `internal/server/rest_groups.go`, `rest_channels.go` — группы, участники и
  права, каналы, приглашения, аватары и посты в каналы.
* `internal/server/rest_ratelimit.go`, `django_cache.go` — окна лимитов,
  совпадающие с Django, общий Redis-счётчик в формате `django_redis`.
* `internal/db/` — открытие БД и встроенные версионируемые миграции
  SQLite/MySQL (`migrate.go`, `sql/sqlite`, `sql/mysql`).
* `cmd/migrate/main.go` — CLI `migrate up|status [-json] [-to N] [-database-url ...]`.

Данные пишет Django и нативные ручки Go в общей БД; Go-сервис обновляет
отметку прочитанного/`last_seen`/`last_used_at` и журнал resume, а мутации
публикуют события в Redis. Непереведённые маршруты Go проксирует в Django;
для API-контура Go сам отдаёт JSON-ошибки `404`/`405` и обслуживает WS без
внешних вызовов Django (токены — из БД, cookie-сессия — локально).

## Схема БД и миграции

Go владеет версионированной схемой в `internal/db/sql/{sqlite,mysql}`:
`0001` — идемпотентный baseline (`CREATE TABLE/INDEX IF NOT EXISTS`) для
таблиц `users`, `users_bannedip`, `device_tokens`, `django_session`, `groups`,
`group_members`, `channels`, `channel_members`, `messages`,
`direct_conversations`, `notifications`, `message_client_requests`; `0002` —
дополнительный индекс `idx_go_messages_sender_created`. Учёт применённых
миграций и контрольных сумм хранится в `go_schema_migrations`.

```powershell
cd realtime
go run .\cmd\migrate status
go run .\cmd\migrate up
# или на старте сервиса:
$env:MIGRATE_ON_START='1'; go run .\cmd\ws
```

Baseline можно применять поверх существующей БД, созданной Django: таблицы и
данные сохраняются, `django_migrations` не затрагивается. Отдельная схема Go
расширяется новыми файлами `0003_*.sql`, `0004_*.sql` и т.д. одновременно для
SQLite и MySQL; проверка идёт на обоих драйверах.

## Тесты

```powershell
cd realtime
go test ./...
go vet ./...
```

Контрактные тесты WebSocket (чёрный ящик, против запущенных Go + Django + Redis):

```powershell
$env:BASE_URL='http://127.0.0.1:8000'
$env:WS_URL='ws://127.0.0.1:8081/ws/v1/'
$env:CONTRACT_USER_A='contract_alice'
$env:CONTRACT_USER_B='contract_bob'
$env:CONTRACT_USER_C='contract_stranger'
uv run python -m unittest api.tests.contract.test_ws_contract -v
```

Без `WS_URL`/`BASE_URL` тесты пропускаются и не трогают локальные серверы.

REST-контракт (чёрный ящик, один набор против Django и против Go):

```powershell
$env:BASE_URL='http://127.0.0.1:8081'   # Go; для Django — http://127.0.0.1:8000
uv run python -m unittest api.tests.contract.test_contract -v
```

Переменные `CONTRACT_USER_A/B/C`, `CONTRACT_PASSWORD` и `BASE_URL` описаны в
шапке [`api/tests/contract/test_contract.py`](../api/tests/contract/test_contract.py).
Против Go учётные записи обычно должны уже существовать в общей БД (или
передаются готовые `CONTRACT_TOKEN_A`/`CONTRACT_TOKEN_B`).

Автоматические прогоны (артефакты пишутся в `api/tests/contract/artifacts/`):

```powershell
# Один контракт против Django и Go на общей SQLite-БД и общем Redis-лимитере
$env:CONTRACT_CACHE_LOCATION='redis://127.0.0.1:6379/1'
uv run python api/tests/contract/run_dual.py

# Живой nginx: прокси, откат на Django, общие превью и лимитер, 413/большие ответы
uv run python api/tests/contract/run_nginx_live.py

# Проверка миграций Go на MySQL/MariaDB (иначе тест пропускается)
$env:TEST_MYSQL_URL='mysql://root:pass@127.0.0.1:3306/constanta_test'
go test ./internal/db -run MySQL -v
```

`go test ./internal/server` также включает живой тест REST→Redis→WS и
control-команды `disconnect`; он пропускается, если Redis недоступен
(`TEST_WS_REDIS_URL`, по умолчанию `redis://127.0.0.1:6379/11`).
