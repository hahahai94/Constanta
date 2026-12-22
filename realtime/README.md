# Constanta Realtime (Go)

Go-сервис WebSocket-контракта `/ws/v1/` (этап 5 плана перехода API на Go).
Он принимает WebSocket-соединения, проверяет токены устройств/ботов и доступ
к чатам по общей БД, подписывается на Redis pub/sub `constanta:events` и
доставляет события по контракту [`api/contracts/ws.md`](../api/contracts/ws.md).

HTTP API (`/api/v1/`, `/openapi/v1/`) пока остаётся на Django; сервис
вызывает Django только для cookie-аутентификации (`/internal/ws-auth/`)
и читает/пишет БД напрямую для проверки доступа, `read`/`typing` и resume.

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

## nginx

На время миграции:

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

# Go realtime
location /ws/v1/ {
    proxy_pass http://127.0.0.1:8081;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 3600s;
    proxy_buffering off;
}

# Унаследованный Django WebSocket (веб-клиент на время миграции)
location /ws/chat/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 3600s;
    proxy_buffering off;
}
```

Остальные маршруты (`/`, `/api/`, статика, админка) пока идут в Django.
Откат realtime — убрать `location /ws/v1/` (трафик вернётся в Django) или
переключить его на Django; Go-сервис не хранит собственных данных.

## Как устроено

* `internal/server/server.go` — HTTP-листенер, `/healthz`, `/ws/v1/`,
  JSON-ошибки handshake (`401`/`403`/`405`/`426`, `WWW-Authenticate: Bearer`).
* `internal/server/auth.go` — выбор токена из `Authorization`,
  субпротокола `constanta.v1` + `bearer.<token>` или cookie-сессии Django;
  проверка `Origin`; аутентификация через Django `/internal/ws-auth/` для
  cookie-сессии.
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

Данные пишет Django (HTTP-мутации публикуют события в Redis). Go-сервис
дополнительно обновляет отметку прочитанного/`last_seen` и журнал resume,
но схемой БД не владеет.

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
