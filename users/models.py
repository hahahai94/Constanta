import re
import uuid
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import post_delete, post_save
from django.contrib.auth.models import AbstractUser
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.validators import MinLengthValidator
from django.dispatch import receiver
from django.utils.translation import gettext_lazy as _

from chat.utils.uploads import user_avatar_upload_to
from users.presence import is_user_online

NICK_PATTERN = re.compile(r'^[A-Za-z0-9_]+$')
USERNAME_MIN_LENGTH = 5
USERNAME_MAX_LENGTH = 25
NICK_MAX_LENGTH = 35


def validate_nick(value):
    """Ник — только ASCII-буквы, цифры и подчёркивание.

    Ограничение не даёт подделывать участников через Unicode-ники, похожие
    на другие имена. Пробелы по краям допускаются: их срезает форма/`save()`.
    """
    if not value:
        return
    if not NICK_PATTERN.match(str(value).strip()):
        raise ValidationError(
            'Ник может содержать только латинские буквы, цифры и знак подчёркивания.'
        )


class User(AbstractUser):
    username = models.CharField(
        _('username'),
        max_length=USERNAME_MAX_LENGTH,
        unique=True,
        help_text=(
            f'От {USERNAME_MIN_LENGTH} до {USERNAME_MAX_LENGTH} символов. '
            'Только буквы, цифры и @/./+/-/_.'
        ),
        validators=[
            UnicodeUsernameValidator(),
            MinLengthValidator(USERNAME_MIN_LENGTH),
        ],
        error_messages={
            'unique': 'Пользователь с таким логином уже существует.',
        },
    )
    nick = models.CharField(
        max_length=NICK_MAX_LENGTH, unique=True, null=True, blank=True,
        validators=[validate_nick],
    )
    avatar = models.ImageField(upload_to=user_avatar_upload_to, null=True, blank=True)
    bio = models.TextField(max_length=500, blank=True, default='')
    last_seen = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Последний вход")
    # Секрет ключа не хранится: только хеш. Префикс нужен, чтобы узнать свой ключ,
    # не показывая его целиком.
    api_key_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    api_key_prefix = models.CharField(max_length=16, blank=True, default='')
    # Бот — отдельный аккаунт, которым управляет обычный пользователь. Пароль
    # боту не задаётся, входить в веб-интерфейс он не может (см. backends.py).
    is_bot = models.BooleanField(default=False)
    bot_owner = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='bots',
    )

    @property
    def is_online(self):
        return is_user_online(self.last_seen)

    ban_reason = models.TextField(blank=True, default='Нарушение правил')
    banned_at = models.DateTimeField(null=True, blank=True)
    banned_by = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='banned_users'
    )

    class Meta:
        db_table = 'users'
        verbose_name = 'Пользователь'
        verbose_name_plural = 'Пользователи'

    def save(self, *args, **kwargs):
        if self.nick is not None:
            normalized = self.nick.strip() or None
            if normalized != self.nick:
                self.nick = normalized
                update_fields = kwargs.get('update_fields')
                if update_fields is not None:
                    kwargs['update_fields'] = set(update_fields) | {'nick'}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nick if self.nick else self.username

    def get_display_name(self):
        return self.nick if self.nick else self.username

    def get_avatar_url(self):
        if self.avatar:
            return self.avatar.url
        return settings.STATIC_URL + 'default_avatar.png'


class AdminLog(models.Model):
    ACTION_CHOICES = [
        ('delete_user', 'Удаление пользователя'),
        ('impersonate', 'Вход под пользователем'),
        ('edit_message', 'Редактирование сообщения'),
        ('edit_profile', 'Изменение профиля'),
        ('ban_user', 'Бан пользователя'),
        ('unban_user', 'Разбан пользователя'),
        ('delete_message', 'Удаление сообщения'),
        ('delete_group', 'Удаление группы'),
        ('change_role', 'Изменение роли'),
        ('kick_member', 'Исключение из группы'),
        ('ban_ip', 'Блокировка IP'),
        ('unban_ip', 'Разблокировка IP'),
    ]

    admin = models.ForeignKey(
        User, related_name='admin_actions', on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    admin_username = models.CharField(max_length=150, blank=True, default='')
    action = models.CharField(max_length=50, choices=ACTION_CHOICES)
    target_user = models.ForeignKey(User, related_name='admin_logs', on_delete=models.SET_NULL, null=True, blank=True)
    description = models.TextField()
    timestamp = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        db_table = 'admin_logs'
        ordering = ['-timestamp']
        verbose_name = 'Лог админа'
        verbose_name_plural = 'Логи админа'

    def save(self, *args, **kwargs):
        if self.admin_id:
            self.admin_username = self.admin.username
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'admin_username'}
        super().save(*args, **kwargs)

    def __str__(self):
        admin_name = self.admin_username
        if not admin_name and self.admin_id:
            admin_name = self.admin.username
        return f"{admin_name or '—'} -> {self.action} -> {self.target_user}"


class Notification(models.Model):
    TYPE_CHOICES = [
        ('message', 'Новое сообщение'),
        ('mention', 'Упоминание'),
        ('group_add', 'Добавлен в группу'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, related_name='notifications', on_delete=models.CASCADE)
    notification_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    title = models.CharField(max_length=200)
    message = models.TextField()
    url = models.CharField(max_length=500, blank=True, default='')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Одна запись на непрочитанный чат: direct:<id>, group:<uuid>, channel:<uuid>.
    conversation_key = models.CharField(
        max_length=80, blank=True, default='', db_index=True)
    unread_count = models.PositiveIntegerField(default=1)
    # 'open' только у непрочитанного сообщения с ключом чата. NULL в UNIQUE
    # на SQLite и MySQL не сталкивается, поэтому ограничение живёт без
    # частичного индекса, которого MySQL не создаёт.
    unread_slot = models.CharField(max_length=8, null=True, blank=True, default=None)

    related_message = models.ForeignKey('chat.Message', related_name='notifications', on_delete=models.CASCADE, null=True,
                                        blank=True)

    class Meta:
        db_table = 'notifications'
        ordering = ['-updated_at', '-created_at']
        indexes = [
            models.Index(fields=['user', '-updated_at']),
            models.Index(fields=['user', 'is_read', '-updated_at']),
            models.Index(fields=['user', 'conversation_key', 'is_read']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'conversation_key', 'unread_slot'],
                name='uniq_unread_slot_notification',
            ),
        ]

    def sync_unread_slot(self):
        if (
            self.notification_type == 'message'
            and not self.is_read
            and self.conversation_key
        ):
            self.unread_slot = 'open'
        else:
            self.unread_slot = None

    def save(self, *args, **kwargs):
        self.sync_unread_slot()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            kwargs['update_fields'] = set(update_fields) | {'unread_slot'}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} - {self.notification_type}"

    def get_icon(self):
        """CSS-класс Font Awesome для типа уведомления."""
        icons = {
            'message': 'fa-comment',
            'mention': 'fa-bullhorn',
            'group_add': 'fa-folder-plus',
        }
        return icons.get(self.notification_type, 'fa-bell')


class DeviceToken(models.Model):
    """Долгоживущий Bearer-токен одного устройства.

    Секрет показывается один раз при выдаче; в базе хранится только SHA-256
    хеш и короткий префикс для списка устройств. Отзыв мягкий
    (``revoked_at``), чтобы можно было показать историю и не терять аудит.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User, related_name='device_tokens', on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=100, blank=True, default='')
    platform = models.CharField(max_length=32, blank=True, default='')
    token_hash = models.CharField(max_length=64, unique=True)
    token_prefix = models.CharField(max_length=20, blank=True, default='')
    scopes = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'device_tokens'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'revoked_at']),
        ]

    def __str__(self):
        return f'{self.user.username}: {self.name or self.token_prefix}'


class BannedIP(models.Model):
    ip_address = models.GenericIPAddressField(unique=True, verbose_name="IP-Адрес")
    reason = models.TextField(blank=True, verbose_name="Причина бана")
    banned_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата бана")
    banned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='banned_ips',
        verbose_name="Забанил админ"
    )

    class Meta:
        verbose_name = "Заблокированный IP"
        verbose_name_plural = "Заблокированные IP"
        ordering = ['-banned_at']

    def __str__(self):
        return f"IP: {self.ip_address}"


@receiver([post_save, post_delete], sender=BannedIP)
def _invalidate_banned_ip_cache(sender, **kwargs):
    """Сбрасывает кеш списка банов, чтобы бан действовал сразу (П-32)."""
    from users.middleware import IPBanMiddleware
    IPBanMiddleware.bump_generation()


@receiver(post_delete, sender=User)
def _delete_user_avatar(sender, instance, **kwargs):
    """Удаляет файл аватара вместе с пользователем (П-48)."""
    avatar = instance.avatar
    name = getattr(avatar, 'name', '')
    if name and avatar.storage.exists(name):
        avatar.storage.delete(name)
