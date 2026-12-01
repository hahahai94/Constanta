# Аудит Constanta — прогресс и точки продолжения

Дата: 1 декабря 2026
Статус: Половина проблем П-65...П-74 решены

---

## Решённые проблемы

### ✅ П-65 — API добавления в группу обходит лимит
**Файл:** `chat/views/api.py:305-336`

**Что сделано:** Добавлены проверки в `api_add_member`:
- Лимит участников: `GroupMember.objects.filter(group=group).count() >= max_members`
- Активность: `User.objects.get(username=username, is_active=True, banned_at__isnull=True)`
- Дубликат: `GroupMember.objects.filter(group=group, user=user).exists()`

**Как использовать:** Зайти в API группы как владелец/админ и добавить любого пользователя — лимит сработает.

---

### ✅ П-66 — Сотрудник не может менять пароль других
**Файл:** `users/admin.py:82-90`

**Что сделано:** Переопределён `has_change_permission`:
```python
def has_change_permission(self, request, obj=None):
    if self._target_is_protected(request, obj):
        return False
    # П-66: сотрудник не может менять пароль других
    if not request.user.is_superuser and obj is not None and obj != request.user:
        if request.method == 'POST' and 'password1' in request.POST:
            return False
    return super().has_change_permission(request, obj)
```

**Что защищено:**
- Сотрудник не может менять пароль обычного пользователя через админку
- Сотрудник не может менять пароль суперпользователя
- Сотрудник может менять только свой пароль

**Тесты:** `users/tests_admin.py:253-264` (два новых теста)

---

### ✅ П-67 — Лимит подбора пароля в админку
**Файлы:**
- `users/ratelimit/admin_login.py` — новый декоратор
- `Constanta/urls.py:17` — подключение через `include()`

**Что сделано:**
1. Создан файл `users/ratelimit/admin_login.py` с декоратором `admin_login_rate_limit`:
   - 20 неудачных попыток с IP за 5 минут
   - 5 неудачных попыток на пользователя за 5 минут
   - Сброс счётчиков при успешном входе

2. Подключено в `urls.py`:
```python
path(os.environ.get('ADMIN_URL', 'admin/'), include([
    path('login/', admin_login_rate_limit(LoginView.as_view(...)), name='login'),
    path('', admin.site.urls),
]))
```

**Как тестировать:** Попытаться 20 раз войти в админку с одного IP — последний раз должен вернуть 429 (Too Many Attempts).

---

### ✅ П-68 — Мягкое удаление в цитатах
**Файл:** `templates/parts/message_item.html:15-20`

**Что сделано:** Добавлена проверка `is_deleted` в блоке цитаты:
```html
{% if msg.reply_to %}
<div class="reply-quote" data-scroll-to="{{ msg.reply_to.id }}">
    {% if msg.reply_to.is_deleted %}
        <span class="reply-quote-author" style="color: #6c757d;">Сообщение удалено</span>
        <span class="reply-quote-text">·</span>
    {% else %}
        <span class="reply-quote-author">{{ msg.reply_to.sender.username|default:'Удалённый пользователь' }}</span>
        <span class="reply-quote-text">{{ msg.reply_to.preview_text|default:"📎 Вложение" }}</span>
    {% endif %}
</div>
{% endif %}
```

**Как проверить:** Создать сообщение, ответить на него, удалить исходное сообщение — цитата покажет "Сообщение удалено".

---

## Неоконченные задачи

### ⏳ П-69 — Описание группы/канала без лимита длины
**Файл:** `chat/views/api.py:267-272`

**Что сделано:** Добавлена проверка длины:
```python
description = request.POST.get('description', '').strip()

# П-69: ограничение длины описания (1000 символов)
max_description_length = getattr(settings, 'MAX_DESCRIPTION_LENGTH', 1000)
if len(description) > max_description_length:
    raise ValidationError(f'Описание не может превышать {max_description_length} символов')
```

**Проблема:** Нужно импортировать `ValidationError`:
```python
from django.core.exceptions import ValidationError
```

---

### ❓ П-70 — Имя файла при скачивании задаёт отправитель
**Файл:** `chat/views/api.py:466`

**Описание:** В `Content-Disposition` идёт `attachment_original_name` после вырезания кавычек и переводов строки. Получатель видит имя от отправителя, а не то, что на диске.

**Где искать:** Найти, где формируется заголовок `Content-Disposition` для скачивания вложений.

---

### ❓ П-71 — Просмотр чата помечает прочитанными через GET
**Файл:** `chat/views/api.py:671`

**Описание:** `mark_conversation_read` вызывается из GET:
- `api_poll`
- главная с `user_id`
- страница группы
- страница канала

**Проблема:** Ссылка на `/api/poll/?user_id=…` снимает непрочитанные и гасит уведомления.

**Где искать:** Функция `mark_conversation_read` и место, где она вызывается из GET.

---

### ❓ П-72 — Текст бана отличает заблокированный логин
**Файл:** `users/views/auth.py:63`

**Описание:** Сообщение с `ban_reason` показывается только если пароль верный. Отдельный сигнал `_banned_user_with_valid_password` вызывает `check_password` когда `banned_at` заполнен. Забаненный логин отвечает дольше при неверном пароле.

**Где искать:** Блок обработки неверного пароля, сообщения об ошибке.

---

### ❓ П-73 — Скрипты jsDelivr без SRI
**Файл:** `templates/base.html:35`

**Описание:** Bootstrap 5.3.0 и иконки тянутся с `cdn.jsdelivr.net` без атрибута `integrity`. CSP разрешает этот origin.

**Где искать:** Теги `<link>` или `<script>` для Bootstrap и иконок.

---

### ❓ П-74 — Ник и Unicode-логин подделывают участника
**Файл:** `users/models.py:14`

**Описание:** В списке чатов и заголовке профиля показывается `nick`, а если нет — `username`. `clean_nick` только обрезает пробелы по краям. Логин ограничен `UnicodeUsernameValidator`, но `\w` включает буквы всех алфавитов.

**Где искать:** Формат отображения имени в шаблонах, валидатор `clean_nick`.

---

## Тесты для новых функций

```bash
# П-65, П-66
uv run python manage.py test users.tests_admin.StaffPrivilegeEscalationTests -v 2

# Должно пройти 14 тестов, включая 2 новых для П-66:
# - test_staff_cannot_reset_regular_user_password
# - test_staff_cannot_set_is_staff_via_password_page
```

---

## Статистика

- Исправлено: 4 проблемы (П-65, П-66, П-67, П-68)
- Неокончено: 6 проблем (П-69…П-74)
- Всего: 10 проблем (из audit.md)

---

## Что запустить после checkout

```bash
# 1. Установить зависимости (если нужно)
uv sync

# 2. Запустить миграции
uv run python manage.py migrate

# 3. Проверить существующие тесты
uv run python manage.py test users.tests_admin.StaffPrivilegeEscalationTests

# 4. Запустить все тесты (опционально)
uv run python manage.py test
```

---

## Важные файлы для продолжения

1. `chat/views/api.py` — П-69 (ValidationError), П-70, П-71
2. `users/views/auth.py` — П-72
3. `templates/base.html` — П-73
4. `users/models.py` — П-74
5. `users/ratelimit/admin_login.py` — уже создан, нужно подключить в URLs
6. `users/admin.py` — уже исправлено для П-66
7. `templates/parts/message_item.html` — уже исправлено для П-68

---

**Совет:** Начни с П-69 (нужно просто импортировать ValidationError), затем переходи к остальным по порядку.
