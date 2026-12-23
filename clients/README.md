# Клиенты и боты Constanta

Всё в этой папке построено по готовому контракту API v1
(`api/contracts/openapi.yaml`, `api/contracts/ws.md`) и не зависит от HTML
веб-интерфейса. Серверные изменения для работы ботов не требуются.

```
clients/
├── sdk/                 # Python SDK без внешних зависимостей (stdlib)
│   ├── http.py          # UserClient (/api/v1/), BotClient (/openapi/v1/)
│   ├── realtime.py      # RealtimeClient (/ws/v1/)
│   └── errors.py
├── bots/
│   ├── site_requests.py # бот уведомлений о заявках с сайта
│   └── ai_agent.py      # ИИ-агент в чате
└── tests/               # модульные тесты SDK и ботов
```

## 1. Создание бота

Права администратора не нужны. Бота создаёт обычный пользователь своим
токеном устройства (scope `bots:manage`, по умолчанию входит в набор
scopes при входе):

```python
from clients.sdk import UserClient

client, login = UserClient.login(
    'http://127.0.0.1:8000', 'alice', 'пароль',
    device_name='Мой скрипт', platform='python',
)
created = client.create_bot('helper_bot', display_name='Helper', bio='Бот заявок')
print(created['api_key'])  # ct_... — показывается один раз
```

Ключ бота передаётся в `Authorization: Bearer ct_...` и работает только с
`/openapi/v1/`. Вход по паролю для бота запрещён. Лимит — 50 ботов на
пользователя.

## 2. SDK

```python
from clients.sdk import BotClient, UserClient, RealtimeClient

bot = BotClient('http://127.0.0.1:8000', 'ct_...')
bot.me()                                        # GET /openapi/v1/me/
bot.send_message('direct:1', 'Привет', client_key='msg-00000001')
bot.sync_messages('direct:1', after='<cursor>', limit=30)
bot.history('direct:1', limit=30)
bot.poll_notifications(since=None)
```

* `UserClient` работает с `/api/v1/`, `BotClient` — с `/openapi/v1/`.
* Ошибки API — `ConstantaAPIError` (`status`, `code`, `message`, `details`,
  `retry_after`), сетевые — `ConstantaTransportError`.
* `generate_client_key()` создаёт допустимый ключ идемпотентности
  (`[A-Za-z0-9._:-]{8,64}`).
* `RealtimeClient` — синхронный клиент `/ws/v1/`: `open()`, `subscribe(...)`,
  `next_event(timeout=...)`, `mark_read`, `typing`, `ping`; требует пакет
  `websockets` (есть в dev-зависимостях проекта). Без него бот может
  работать опросом.

## 3. Бот уведомлений о заявках с сайта

Принимает заявку в формате JSON и отправляет её от имени бота в один или
несколько чатов. Ключ идемпотентности детерминированный (зависит от заявки и
чата), поэтому повторный вебхук не создаёт дублей.

Поля заявки: `id`/`number`, `name`, `contact`, `phone`, `email`, `subject`,
`message`, `source`, `page`, `url`. Достаточно любого из смысловых полей
(`name`/`contact`/`phone`/`email`/`subject`/`message`).

### Режим вебхука

```powershell
$env:CONSTANTA_API_URL='http://127.0.0.1:8000'
$env:CONSTANTA_BOT_TOKEN='ct_...'
$env:SITE_REQUEST_RECIPIENTS='direct:1,group:1b5c4f08-b576-4e98-826c-de8f0a1b2c3d'
$env:SITE_REQUEST_SECRET='длинный-секрет'   # необязательно
uv run python -m clients.bots.site_requests serve --host 127.0.0.1 --port 8090
```

* `POST /site-request` — принять заявку (JSON), ответ `200` с результатами
  доставки; `502 delivery_failed`, если не дошло ни до одного получателя.
* `GET /healthz` — проверка живости.
* Если задан `SITE_REQUEST_SECRET`, обязателен заголовок
  `X-Constanta-Signature: sha256=<hex>` — HMAC-SHA256 от сырого тела
  (`clients.bots.site_requests.sign_body`). Без подписи — `401
  invalid_signature`.

Пример curl:

```bash
curl -X POST http://127.0.0.1:8090/site-request \
  -H "Content-Type: application/json" \
  -H "X-Constanta-Signature: sha256=..." \
  -d '{"id":123,"name":"Иван","phone":"+7 900 000-00-00","message":"Хочу заказать"}'
```

### Разовый запуск (cron/форма)

```powershell
uv run python -m clients.bots.site_requests notify --file request.json
# или JSON из stdin:
Get-Content request.json -Raw | uv run python -m clients.bots.site_requests notify
```

## 4. ИИ-агент в чате

Слушает `message.created`, отвечает:
* в личных чатах — всегда;
* в группах — при упоминании `@username_бота` или `is_mentioned`;
* посты каналов не комментирует;
* свои сообщения и сообщения с пустым текстом пропускает;
* ответ отправляется с `client_key = ai-reply-<message_id>` и `reply_to_id`,
  поэтому повторная доставка события не создаёт дубль.

Контекст — последние `--history` сообщений чата (`messages/history`).

```powershell
$env:CONSTANTA_API_URL='http://127.0.0.1:8000'
$env:CONSTANTA_BOT_TOKEN='ct_...'
# Демо без LLM:
uv run python -m clients.bots.ai_agent --provider echo --mode poll
```

С настоящей моделью (OpenAI-совместимый `/chat/completions`, например Ollama
или vLLM):

```powershell
$env:AI_BASE_URL='http://127.0.0.1:11434/v1'
$env:AI_API_KEY=''              # если локальный сервер без ключа
$env:AI_MODEL='qwen3:14b'
$env:AI_SYSTEM_PROMPT='Ты — ассистент Constanta. Отвечай кратко.'
uv run python -m clients.bots.ai_agent --provider openai --mode ws --ws-url ws://127.0.0.1:8081/ws/v1/
```

Режимы: `ws` (WebSocket `/ws/v1/` с переподключением и resume по
`after_event_id`, при `resync_required` — догон через `messages/sync`),
`poll` (опрос `messages/sync` с интервалом `--poll-interval`), `auto` — `ws`,
если задан `--ws-url`, иначе `poll`. Белый список чатов —
`--conversations direct:1,group:<uuid>`.

## 5. Тесты

```powershell
uv run python -m unittest discover -s clients/tests -t .
uv run manage.py test api.tests.test_bot_clients -v
```
