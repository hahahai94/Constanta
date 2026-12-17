# Инструкция для ИИ-агента: развернуть WebSocket-версию Constanta на другом ПК

Это пошаговый runbook. Его можно дать другому ИИ-агенту, у которого есть доступ к проекту на другом компьютере. Агент должен выполнять шаги по порядку, проверять результат и не удалять пользовательские данные.

---

## 0. Контекст и важное предупреждение

На исходном ПК реализована WebSocket-версия чатов:

- личные чаты, группы и каналы получают новые сообщения в реальном времени;
- в личных чатах и группах показывается статус «печатает…» в шапке;
- HTTP-polling остаётся резервным вариантом, если WebSocket недоступен;
- в каналах индикатора «печатает» нет.

**Важно:** изменения уже закоммичены и запушены в ветку `main`. Поэтому на другом ПК сначала получи обновлённый код:

```powershell
git pull
```

Если `git pull` не подтянул изменения (другая ветка, локальные правки), разберись с этим до установки. Не начинай установку, пока не проверишь наличие файлов из раздела 1.

---

## 1. Pre-flight проверка: новый код на месте?

Открой терминал в корне проекта.

### Windows PowerShell

```powershell
Get-ChildItem chat\consumers.py, chat\realtime.py, chat\routing.py, `
  chat\tests\test_websockets.py, static\js\chat-socket.js
```

### Linux/macOS

```bash
ls -l chat/consumers.py chat/realtime.py chat/routing.py \
  chat/tests/test_websockets.py static/js/chat-socket.js
```

Если файлов нет — **остановись** и попроси обновлённый код. Дальше идти нельзя.

Дополнительно проверь, что настройки действительно новые:

```powershell
Select-String -Path Constanta\settings.py -Pattern "ASGI_APPLICATION|CHANNEL_LAYERS|REDIS_URL"
Select-String -Path Constanta\asgi.py -Pattern "ProtocolTypeRouter|AllowedHostsOriginValidator"
Select-String -Path pyproject.toml -Pattern "channels|daphne|channels-redis"
```

Ожидаемо должны найтись:

- `ASGI_APPLICATION = 'Constanta.asgi.application'`
- `CHANNEL_LAYERS`
- `REDIS_URL`
- `ProtocolTypeRouter`
- `channels`, `daphne`, `channels-redis` в `pyproject.toml`

---

## 2. Сделать резервную копию

Перед изменениями сохрани:

- `.env`;
- `db.sqlite3` (если используется SQLite);
- `media/` (аватары и вложения);
- текущую папку проекта или хотя бы рабочий git-коммит.

Пример для Windows:

```powershell
Copy-Item .env .env.backup
Copy-Item db.sqlite3 db.sqlite3.backup
```

Не перезаписывай `.env` целиком, если на этом ПК уже настроены домен, БД, почта и т.п. Меняй только нужные строки.

---

## 3. Установить зависимости

Проект запускается через `uv`, поэтому отдельно активировать `.venv` не нужно — `uv run` делает это сам.

```powershell
uv sync
```

`uv sync` поставит `channels`, `daphne`, `channels-redis` из `pyproject.toml`/`uv.lock`.

Если `uv` не установлен — поставь его ([инструкция](https://docs.astral.sh/uv/getting-started/installation/)), либо используй venv:

```powershell
.venv\Scripts\Activate.ps1
pip install channels daphne channels-redis
```

Проверка (через `uv`):

```powershell
uv run python -c "import channels, daphne, channels_redis; print('WS deps OK')"
```

Если команда падает — зависимости не установились, дальше идти нельзя.

---

## 4. Настроить `.env`

Открой `.env` и проверь/добавь:

```env
# Хосты, по которым открывается сайт. WebSocket проверяет Origin,
# поэтому домен и IP должны быть здесь.
ALLOWED_HOSTS=127.0.0.1,localhost,ваш-домен.ru,192.168.1.10

# Если сайт открывается по HTTPS/другому домену:
CSRF_TRUSTED_ORIGINS=https://ваш-домен.ru,http://127.0.0.1:8000

# WebSocket channel layer.
# Один процесс (runserver) — можно оставить пустым.
# Несколько процессов/воркеров — обязательно Redis:
REDIS_URL=redis://127.0.0.1:6379/0
```

Правила:

- **Один процесс** — `REDIS_URL=` можно оставить пустым, будет in-memory layer.
- **Несколько процессов/воркеров/инстансов** — без Redis сообщения и «печатает…» не будут расходиться между процессами. Нужен запущенный Redis и `REDIS_URL`.
- Если сайт работает за HTTPS-прокси, проверь также `USE_X_FORWARDED_PROTO`, `TRUSTED_PROXIES`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT`. Они уже описаны в `README.md`.
- Не коммить `.env` с секретами.

Если Redis нужен, проверь его доступность:

```bash
redis-cli ping
# ожидаемо: PONG
```

На Windows нативного Redis обычно нет. Варианты: Memurai, WSL, Docker. Если приложение запускается одним процессом `runserver`, Redis можно не ставить.

---

## 5. Миграции, статика и проверка проекта

```powershell
uv run manage.py migrate --noinput
uv run manage.py collectstatic --noinput
uv run manage.py check
```

Пояснения:

- Новых миграций для WebSocket нет, но `migrate` безопасен и полезен.
- `collectstatic` обязателен: изменились JS/CSS и их версии.
- После деплоя в браузере сделай жёсткое обновление `Ctrl + F5`, иначе старые скрипты могут остаться в кеше.

Опционально можно прогнать тесты WebSocket:

```powershell
uv run manage.py test chat.tests.test_websockets
```

Ожидаемо: все тесты проходят. Если тесты запускаются на боевой БД — используй тестовую среду/копию, Django создаст отдельную тестовую БД.

---

## 6. Запустить сервер (главный шаг)

Запуск — через `uv run manage.py runserver`. При установленном `daphne` команда `runserver` поднимает **ASGI**-сервер, поэтому WebSocket работает сразу, без отдельного Daphne и без `gunicorn`.

```powershell
uv run manage.py runserver 0.0.0.0:8000
```

- `0.0.0.0:8000` — чтобы сайт был доступен не только с localhost (по IP в локальной сети или через nginx).
- Это один процесс, поэтому in-memory channel layer достаточно и `REDIS_URL` не нужен.
- Остановить сервер — `Ctrl + C` в этом терминале.
- Если нужен автоперезапуск при правках кода, он уже включён у `runserver` по умолчанию.

Проверка, что поднялся именно ASGI-вариант: в логе `runserver` будет строка вида `Starting ASGI/Daphne version ... development server`.

**Важно:** обычный `gunicorn Constanta.wsgi` WebSocket не умеет — сайт будет работать, но только через старый HTTP-polling. Если на этом ПК приложение запускается через systemd/supervisor/скрипт с `gunicorn ...wsgi`, замени команду запуска на `uv run manage.py runserver 0.0.0.0:8000` (или на ASGI-сервер `daphne`/`uvicorn`, если нужен настоящий production-режим) и перезапусти сервис.

---

## 7. nginx: проверить и настроить проксирование WebSocket

Раздел нужен, если на ПК/сервере перед приложением стоит nginx. Его тоже нужно проверить: без заголовков `Upgrade`/`Connection` WebSocket не поднимется, и всё молча свалится на polling.

### 7.1. Найти действующий конфиг

```bash
# Все конфиги, которые реально загружены (включая include):
sudo nginx -T

# Обычно файлы лежат здесь:
ls /etc/nginx/nginx.conf /etc/nginx/conf.d/ /etc/nginx/sites-enabled/
```

Найди `server`-блок с `server_name` вашего домена. Дальше правь именно его (а не пример из инструкции).

### 7.2. Что должно быть в конфиге

1. Блок `map` — **в секции `http { }`**, не внутри `server` (иначе `nginx -t` выдаст ошибку):

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
```

2. Проксирование `/ws/` с заголовками `Upgrade`/`Connection`:

```nginx
server {
    listen 80;
    server_name ваш-домен.ru;

    # WebSocket
    location /ws/ {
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

    # Обычный HTTP
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Критичные строки — `proxy_http_version 1.1`, `proxy_set_header Upgrade $http_upgrade`, `proxy_set_header Connection $connection_upgrade`. Без них nginx вернёт 400/426.

3. Если nginx терминирует HTTPS — `listen 443 ssl;` с вашими сертификатами. Браузер сам откроет `wss://`; отдельно в приложении ничего менять не нужно.

4. Если используется Cloudflare/другой CDN — убедись, что WebSocket включён в настройках домена (Cloudflare: Network → WebSockets = On).

### 7.3. Проверить и применить

```bash
sudo nginx -t          # синтаксис; должно быть "syntax is ok" / "test is successful"
sudo systemctl reload nginx
```

Проверка «в обход браузера», что nginx пропускает WebSocket:

```bash
curl -i -N \
  -H "Connection: Upgrade" \
  -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" \
  -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" \
  -H "Origin: https://ваш-домен.ru" \
  https://ваш-домен.ru/ws/chat/direct/1/
```

Ожидаемо:

- `HTTP/1.1 101 Switching Protocols` — всё работает;
- `403` — nginx пропускает, но приложение отклонило запрос (нет авторизации/доступа или `Origin` не в `ALLOWED_HOSTS`). Проверь `ALLOWED_HOSTS` и cookie сессии;
- `400`/`426` — nginx не передал `Upgrade`/`Connection`, вернись к 7.2;
- `404` — неверный путь `/ws/...` или nginx не проксирует `/ws/` на приложение.

Если nginx не используется, раздел можно пропустить.

---

## 8. Проверка после запуска

### 8.1. Сервер

```powershell
uv run manage.py check
```

Не должно быть ошибок.

### 8.2. Браузер

1. Открой сайт.
2. `F12` → вкладка Network → фильтр `WS`.
3. Должен появиться запрос вида `/ws/chat/direct/<id>/` или `/ws/chat/group/<id>/` со статусом **101 Switching Protocols**.
4. Открой два аккаунта в разных браузерах/окнах (или обычное окно + инкогнито).
5. Проверь:
   - новое сообщение появляется без перезагрузки страницы;
   - в личном чате в шапке вместо «онлайн» появляется «печатает…»;
   - в группе в шапке вместо числа участников появляется «Имя печатает…»;
   - после остановки ввода статус возвращается обратно;
   - удалённое сообщение исчезает у обоих;
   - в канале новые посты появляются без перезагрузки, но индикатора «печатает» нет.

### 8.3. Если WebSocket не работает

Сначала проверь, что HTTP-сообщения всё равно доставляются через polling. Это значит, что приложение живо, но WS не подключился.

---

## 9. Диагностика типовых проблем

| Симптом | Вероятная причина | Что делать |
|---|---|---|
| В Network нет WS-запроса | В браузере отключён WebSocket или страница не загрузила `chat-socket.js` | Проверь `collectstatic`, `Ctrl+F5`, консоль браузера |
| WS закрывается с кодом `4401` | Пользователь не авторизован или забанен | Войди заново, проверь сессию и `banned_at` |
| WS закрывается с кодом `4403` | Нет доступа к чату/группе/каналу | Проверь членство в группе/канале и существование собеседника |
| WS отклоняется с 403 | Origin не совпадает с `ALLOWED_HOSTS` | Добавь домен/IP в `ALLOWED_HOSTS` |
| WS подключается (101), но сообщения не приходят | Несколько процессов без Redis | Задай `REDIS_URL`, запусти Redis, перезапусти все процессы |
| Сообщения идут только после перезагрузки/с задержкой | Приложение всё ещё запущено через Gunicorn WSGI | Перезапусти через `uv run manage.py runserver` (ASGI) |
| `runserver` пишет `WSGI server` вместо `ASGI` | В окружении не установлен `daphne` | Выполни `uv sync` (или `pip install daphne`) и перезапусти |
| `uv: command not found` | Не установлен `uv` | Поставь `uv` или активируй `.venv` и используй `python manage.py ...` |
| Старые стили/скрипты | Не выполнен `collectstatic` или кеш браузера | `uv run manage.py collectstatic --noinput`, `Ctrl+F5` |
| nginx отвечает 400/426 на `/ws/` | Нет заголовков `Upgrade`/`Connection` | Добавь `proxy_http_version 1.1`, `Upgrade`, `Connection` (раздел 7) |
| HTTPS-страница не подключается к WS | Прокси не передаёт WebSocket или смешанный контент | Проверь TLS/nginx, используй `wss://` (клиент делает это сам) |
| `Address already in use` | Порт занят старым процессом | Останови старый процесс `runserver`/Gunicorn/Daphne или смени порт |

---

## 10. Откат

Если что-то пошло не так:

1. Останови сервер (`Ctrl + C` в терминале с `uv run manage.py runserver`).
2. Верни старую версию кода/сервиса.
3. Запусти старый сервер, если он использовался.
4. Верни `.env` и статику из резервной копии при необходимости.

Схема БД не менялась, поэтому откат не должен затрагивать данные. Старый HTTP-polling продолжит работать.

---

## 11. Критерии готовности

Считай задачу выполненной, если:

- `uv run manage.py check` проходит без ошибок;
- сайт открывается по нужному домену/IP;
- в DevTools есть WebSocket-соединение со статусом 101;
- сообщения в личном чате, группе и канале приходят без перезагрузки;
- в личном чате и группе работает статус «печатает…» в шапке;
- в канале индикатора «печатает» нет;
- при отключённом WebSocket сообщения продолжают приходить через HTTP-polling.

---

## 12. Что именно изменено в проекте

Для ориентира агенту:

- `Constanta/asgi.py` — ASGI-приложение с `ProtocolTypeRouter`, `AllowedHostsOriginValidator`, `AuthMiddlewareStack`.
- `Constanta/settings.py` — `daphne`, `channels`, `ASGI_APPLICATION`, `CHANNEL_LAYERS`, `REDIS_URL`.
- `Constanta/middleware.py` — CSP `connect-src` с `ws://`/`wss://`.
- `chat/consumers.py` — WebSocket-consumer'ы и обработка `typing`.
- `chat/realtime.py` — группы, проверка доступа, персональный рендер HTML, broadcast.
- `chat/routing.py` — маршруты `/ws/chat/...`.
- `chat/utils/cursors.py` — общие cursor-хелперы polling.
- `chat/views/api.py` — broadcast новых/удалённых сообщений.
- `chat/tests/test_websockets.py` — интеграционные тесты WebSocket.
- `static/js/chat-socket.js` — клиент WebSocket с reconnect/ping/fallback.
- `static/js/chat-messages.js`, `chat-private.js`, `chat-group.js`, `channel.js` — подключение WS, дедупликация, статус «печатает…», polling-резерв.
- `templates/index.html`, `templates/group_chat.html` — статус в шапке и `data-current-user-id`.
- `templates/base.html` — подключение `chat-socket.js`, версии статики.
- `templates/parts/message_item.html` — рендер через `user` для персонального HTML.
- `README.md`, `tasks.md` — документация.
- `pyproject.toml`, `uv.lock` — зависимости `channels`, `daphne`, `channels-redis`.

---

## 13. Быстрый чек-лист

- [ ] Новый код на месте (раздел 1).
- [ ] Сделана резервная копия `.env`, БД, `media/`.
- [ ] Установлены `channels`, `daphne`, `channels-redis` (`uv sync`).
- [ ] В `.env` корректные `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`.
- [ ] При нескольких процессах задан `REDIS_URL`, Redis запущен.
- [ ] Выполнены `migrate` и `collectstatic`.
- [ ] `uv run manage.py check` проходит.
- [ ] Приложение запущено через `uv run manage.py runserver` (ASGI), а не через Gunicorn WSGI.
- [ ] nginx проверен (`sudo nginx -T`) и проксирует `/ws/` с `Upgrade`/`Connection` (раздел 7), `sudo nginx -t` успешен.
- [ ] В браузере WS-соединение 101.
- [ ] Сообщения и «печатает…» работают в личных чатах и группах.
- [ ] В каналах сообщения работают, индикатора «печатает» нет.
- [ ] При отключённом WS работает polling-резерв.
