# Constanta Messenger

Репозиторий проекта Constanta — веб-мессенджера на Django. Проект ориентирован на высокую скорость работы, безопасность данных и масштабируемость: личные чаты, группы и каналы, вложения, упоминания и уведомления.

## Технологический стек

- **Python** 3.14+
- **Django** — основной бэкенд-фреймворк
- **Django Channels** + **Daphne** — ASGI и WebSocket-обновления в реальном времени
- **Gunicorn** — WSGI-сервер для HTTP-развёртывания (WebSocket требует ASGI)
- **Whitenoise** — раздача статики из приложения
- **Pillow** — обработка изображений и аватаров
- **environs** + **dj-database-url** — конфигурация через переменные окружения
- **django-cors-headers** — CORS
- **psycopg2-binary** — драйвер PostgreSQL
- **channels-redis** — общий channel layer для нескольких процессов (опционально)

## Инструкция по локальному развёртыванию

### 1. Виртуальное окружение

```bash
python -m venv venv

# Windows (Command Prompt)
venv\Scripts\activate

# Windows (PowerShell)
.\venv\Scripts\Activate.ps1

# Mac/Linux
source venv/bin/activate
```

### 2. Установка зависимостей

Через [uv](https://docs.astral.sh/uv/) (рекомендуется, используется `uv.lock`):

```bash
uv sync
```

Или через pip:

```bash
pip install django environs dj-database-url django-cors-headers pillow whitenoise psycopg2-binary channels daphne channels-redis
```

### 3. Переменные окружения

Скопируйте пример конфигурации и заполните значения:

```bash
cp .env.example .env
```

Обязательные переменные:

- `SECRET_KEY` — секретный ключ Django (обязателен, приложение не запустится без него)
- `DEBUG` — `True` для локальной разработки
- `ALLOWED_HOSTS` — список хостов через запятую
- `DATABASE_URL` — строка подключения к БД (по умолчанию `sqlite:///db.sqlite3`)

Дополнительные (см. `.env.example` и `Constanta/settings.py`): `CSRF_TRUSTED_ORIGINS`, `CORS_ALLOWED_ORIGINS`, `CACHE_BACKEND`, `CACHE_LOCATION`, `REDIS_URL`, `USE_X_FORWARDED_FOR`, `USE_X_FORWARDED_PROTO`, `TRUSTED_PROXIES`, `TIME_ZONE`, `LANGUAGE_CODE`.

`REDIS_URL` нужен для WebSocket при запуске нескольких процессов/воркеров (например `REDIS_URL=redis://127.0.0.1:6379/0`). Если переменная пуста, используется in-memory channel layer — этого достаточно для одного процесса (`runserver`/`daphne`) и тестов.

### 4. Инициализация БД и запуск

```bash
python manage.py migrate
python manage.py runserver
```

Приложение будет доступно по адресу http://127.0.0.1:8000/

`runserver` с установленным Daphne обслуживает ASGI, поэтому WebSocket-обновления (`/ws/chat/direct/<user_id>/`, `/ws/chat/group/<group_id>/`, `/ws/chat/channel/<channel_id>/`) работают сразу. Если WebSocket недоступен или соединение оборвалось, клиент автоматически переключается на HTTP-polling (`/api/poll/`).

### 5. Тесты

```bash
python manage.py test
```

## Развёртывание (production)

- Перед сборкой статики задайте `DEBUG=False`; статика собирается командой `python manage.py collectstatic` (каталог `staticfiles/` генерируется, в git не хранится).
- **Запуск с WebSocket**: обычный WSGI (`gunicorn Constanta.wsgi`) обслуживает только HTTP — чаты при этом работают через резервный polling. Для WebSocket запускайте ASGI-сервер, например `daphne -b 0.0.0.0 -p 8000 Constanta.asgi:application` (Daphne входит в зависимости). Если процессов/воркеров несколько, обязательно задайте `REDIS_URL`, иначе рассылка не выйдет за пределы одного процесса.
- **Прокси для WebSocket**: если перед приложением стоит nginx, проксируйте `/ws/` с заголовками `Upgrade: websocket`, `Connection: upgrade` и увеличенным `proxy_read_timeout`; Origin-проверка Channels использует `ALLOWED_HOSTS`.
- Перед выкладкой полезно прогнать `python manage.py check --deploy` — он проверяет боевые настройки безопасности.
- **Безопасность cookie и HSTS**: настройки (`SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT`, `SECURE_HSTS_SECONDS`) включаются по умолчанию при `DEBUG=False`, но теперь управляются переменными окружения. Задайте их явно, если прод-окружение может унаследовать dev-`.env`.
- **За прокси**: включите `USE_X_FORWARDED_FOR=True` **и обязательно** перечислите адреса прокси в `TRUSTED_PROXIES` (например `TRUSTED_PROXIES=127.0.0.1,10.0.0.5`). По умолчанию заголовок игнорируется, а от недоверенного источника игнорируется всегда: nginx дописывает `X-Forwarded-For`, поэтому его левое значение подделывается клиентом, и доверять можно только адресу, который действительно видел прокси.
- **MEDIA**: приложение отдаёт только аватары через `/media/...`, а вложения — исключительно через `/download/<id>/` с проверкой доступа. Если nginx раздаёт `/media/` напрямую, запретите вложения и добавьте `nosniff`:
  ```nginx
  location /media/attachments/ { return 404; }
  location /media/ {
      add_header X-Content-Type-Options nosniff always;
      add_header Content-Disposition inline;
  }
  ```
- **Осторожно с HTTPS-редиректом**: если после включения `SECURE_SSL_REDIRECT` браузер зацикливается, значит прокси не проставляет `X-Forwarded-Proto`. В этом случае либо настройте прокси (`proxy_set_header X-Forwarded-Proto $scheme;`) и включите `USE_X_FORWARDED_PROTO=True` (заголовок принимается только от адресов из `TRUSTED_PROXIES`), либо выставьте `SECURE_SSL_REDIRECT=False` для локального запуска.
- **Rate-limit / кеш**: по умолчанию используется файловый кэш (`CACHE_LOCATION`, по умолчанию `.cache/` в корне проекта) — общий для воркеров на одном хосте. Для нескольких хостов задайте `CACHE_BACKEND` (например, `django_redis.cache.RedisCache`) и `CACHE_LOCATION`.
- **Индекс пакетов**: используется официальный PyPI (`uv sync` / `uv lock`).
- Секретный путь админки можно изменить через переменную `ADMIN_URL`.
- Пошаговая инструкция по переносу WebSocket-версии на другой ПК/сервер: [WEBSOCKET_DEPLOY.md](WEBSOCKET_DEPLOY.md).

## Функциональность

- Личные чаты, группы и каналы с доставкой новых сообщений в реальном времени через WebSocket (и HTTP-polling как резерв)
- Индикатор «печатает…» в шапке личного чата и группы (заменяет «онлайн»/число участников; в каналах не показывается)
- Группы: роли (владелец/админ/участник), управление составом
- Каналы: публичные и приватные (подписка по ссылке-приглашению), публикации
- Упоминания пользователей и `@all`, уведомления
- Бан по IP, rate-limit API, CSP, кастомная аутентификация

## Дорожная карта

- Сквозное шифрование (E2EE)
- Голосовые и видеозвонки
- Кастомные темы оформления (светлая и тёмная темы уже реализованы)
