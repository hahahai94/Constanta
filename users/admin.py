from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.html import format_html
from Constanta.csv_export import export_to_csv
from users.audit import log_admin_action
from users.models import BannedIP, AdminLog, DeviceToken, Notification

User = get_user_model()


@admin.register(User)
class UltimateUserAdmin(BaseUserAdmin):
    # Поля, менять которые разрешено только суперпользователю. В Django 6
    # штатный UserAdmin больше не отключает их для обычного персонала,
    # поэтому без явной защиты сотрудник с правом change_user мог бы одним
    # POST выдать себе суперпользователя.
    PRIVILEGED_FIELDS = ('is_superuser', 'groups', 'user_permissions')

    list_display = ('username', 'nick', 'email', 'is_active', 'is_bot', 'is_banned', 'is_staff', 'is_superuser', 'last_seen', 'avatar_preview')
    list_filter = ('is_active', 'is_bot', 'is_staff', 'is_superuser', 'groups', 'last_login')
    search_fields = ('username', 'nick', 'email', 'first_name', 'last_name')
    ordering = ('-last_login',)
    # `banned_at` больше не readonly: иначе бан нельзя было выставить даже из
    # админки, и подсистема бана оставалась нерабочей.
    readonly_fields = ('date_joined', 'last_login', 'last_seen', 'password', 'api_key_prefix')

    # Поля, которых нет у сотрудника: хеш пароля и выдача персонала.
    STAFF_HIDDEN_FIELDS = frozenset({'is_staff', 'password'})

    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        ('Профиль', {'fields': ('nick', 'avatar', 'bio', 'api_key_prefix')}),
        ('Личные данные', {'fields': ('first_name', 'last_name', 'email')}),
        ('Статус', {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')}),
        ('Бот', {'fields': ('is_bot', 'bot_owner')}),
        ('Бан', {'fields': ('ban_reason', 'banned_at', 'banned_by')}),
        ('Активность', {'fields': ('last_login', 'last_seen', 'date_joined')}),
    )

    @admin.display(description='Пароль')
    def password_status(self, obj):
        """Короткая пометка вместо алгоритма, соли и хеша."""
        if obj is not None and obj.password:
            return 'Пароль задан'
        return 'Пароль не задан'

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser and 'password_status' not in fields:
            fields.append('password_status')
        return fields

    def get_form(self, request, obj=None, **kwargs):
        """Отключает привилегированные поля для не-суперпользователей.

        Без этого любой сотрудник с правом change_user мог бы выставить себе
        is_superuser через POST. Отключённые поля игнорируются при сохранении.
        ``is_staff`` и хеш пароля убираются с формы целиком, на любой записи.
        """
        form = super().get_form(request, obj, **kwargs)
        if request.user.is_superuser:
            return form

        for name in self.STAFF_HIDDEN_FIELDS:
            form.base_fields.pop(name, None)

        disabled = set(self.PRIVILEGED_FIELDS)
        if obj is not None and obj == request.user:
            # себе нельзя менять и собственный статус
            disabled |= {'is_active', 'username'}

        for name in disabled:
            if name in form.base_fields:
                form.base_fields[name].disabled = True
        return form

    def get_fieldsets(self, request, obj=None):
        """Скрывает привилегированные поля от не-суперпользователей."""
        fieldsets = super().get_fieldsets(request, obj)
        if request.user.is_superuser:
            return fieldsets

        hidden = set(self.PRIVILEGED_FIELDS) | set(self.STAFF_HIDDEN_FIELDS)
        cleaned = []
        for name, options in fieldsets:
            options = dict(options)
            fields = []
            for field in options.get('fields', ()):
                if field == 'password':
                    fields.append('password_status')
                    continue
                if field in hidden:
                    continue
                fields.append(field)
            if fields:
                options['fields'] = tuple(fields)
                cleaned.append((name, options))
        return cleaned

    def _target_is_protected(self, request, obj):
        return (
            obj is not None
            and obj.is_superuser
            and not request.user.is_superuser
        )

    def has_change_permission(self, request, obj=None):
        if self._target_is_protected(request, obj):
            return False
        # П-66: сотрудник не может менять пароль других пользователей
        if not request.user.is_superuser and obj is not None and obj != request.user:
            from django.contrib.auth import get_permission_codename
            from django.contrib.auth.models import Permission
            # Проверяем, есть ли у сотрудника право users.change_user
            # и не пытается ли он сменить пароль
            opts = self.opts
            codename = get_permission_codename("change", opts)
            if request.user.has_perm("%s.%s" % (opts.app_label, codename)):
                # Если пытается сменить пароль, отклоняем доступ
                if request.method == 'POST' and 'password1' in request.POST:
                    return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if self._target_is_protected(request, obj):
            return False
        return super().has_delete_permission(request, obj)

    def avatar_preview(self, obj):
        if obj.avatar:
            return format_html(
                '<img src="{}" style="width: 35px; height: 35px; border-radius: 50%; object-fit: cover;"/>',
                obj.avatar.url)
        return "-"

    avatar_preview.short_description = "Фото"

    def is_banned(self, obj):
        return obj.banned_at is not None

    is_banned.boolean = True
    is_banned.short_description = "Забанен"

    @admin.action(description="Забанить выбранных пользователей")
    def ban_users(self, request, queryset):
        banned = 0
        skipped_self = False
        skipped_superuser = False
        for user in queryset:
            if user.pk == request.user.pk:
                # иначе администратор заблокировал бы себе доступ
                skipped_self = True
                continue
            if user.is_superuser and not request.user.is_superuser:
                skipped_superuser = True
                continue
            if user.banned_at is not None:
                continue
            user.banned_at = timezone.now()
            user.banned_by = request.user
            user.save(update_fields=['banned_at', 'banned_by'])
            log_admin_action(
                request.user, 'ban_user', f'Забанен пользователь {user.username}',
                target_user=user, request=request,
            )
            banned += 1
        message = f'Забанено пользователей: {banned}'
        if skipped_self:
            message += ' (собственный аккаунт пропущен)'
        if skipped_superuser:
            message += ' (суперпользователи пропущены)'
        self.message_user(request, message, messages.SUCCESS)

    @admin.action(description="Разбанить выбранных пользователей")
    def unban_users(self, request, queryset):
        queryset = queryset.filter(banned_at__isnull=False)
        if not request.user.is_superuser:
            queryset = queryset.exclude(is_superuser=True)
        unbanned = 0
        for user in queryset:
            user.banned_at = None
            user.banned_by = None
            user.save(update_fields=['banned_at', 'banned_by'])
            log_admin_action(
                request.user, 'unban_user', f'Разбанен пользователь {user.username}',
                target_user=user, request=request,
            )
            unbanned += 1
        self.message_user(request, f'Разбанено пользователей: {unbanned}', messages.SUCCESS)

    @admin.action(description="Экспорт пользователей в CSV")
    def export_users_csv(self, request, queryset):
        return export_to_csv(
            self, request, queryset, 'users',
            ['username', 'nick', 'email', 'is_active', 'last_seen'],
            ['Логин', 'Никнейм', 'Email', 'Активен', 'Последний вход'],
        )

    actions = ['ban_users', 'unban_users', 'export_users_csv']

    def save_model(self, request, obj, form, change):
        """Проставляет автора бана и пишет действие в аудит."""
        previous_banned_at = None
        if change and obj.pk:
            previous_banned_at = User.objects.filter(
                pk=obj.pk).values_list('banned_at', flat=True).first()

        if obj.banned_at and not obj.banned_by:
            obj.banned_by = request.user

        super().save_model(request, obj, form, change)

        if previous_banned_at is None and obj.banned_at is not None:
            action = 'ban_user'
        elif previous_banned_at is not None and obj.banned_at is None:
            action = 'unban_user'
        else:
            action = 'edit_profile'
        log_admin_action(
            request.user, action,
            f'{obj.username}: {", ".join(form.changed_data) or "создан"}',
            target_user=obj, request=request,
        )

    def delete_model(self, request, obj):
        if self._target_is_protected(request, obj):
            raise PermissionDenied
        log_admin_action(
            request.user, 'delete_user', f'Удалён пользователь {obj.username}',
            target_user=None, request=request,
        )
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        if not request.user.is_superuser:
            queryset = queryset.exclude(is_superuser=True)
        for username in list(queryset.values_list('username', flat=True)):
            log_admin_action(
                request.user, 'delete_user', f'Удалён пользователь {username}',
                request=request,
            )
        super().delete_queryset(request, queryset)


@admin.register(BannedIP)
class BannedIPAdmin(admin.ModelAdmin):
    list_display = ('ip_address', 'reason', 'banned_at', 'banned_by')
    search_fields = ('ip_address', 'reason')
    list_filter = ('banned_at', 'banned_by')
    readonly_fields = ('banned_at', 'banned_by')

    def save_model(self, request, obj, form, change):
        if not obj.pk:
            obj.banned_by = request.user
        super().save_model(request, obj, form, change)
        if not change:
            log_admin_action(
                request.user, 'ban_ip', f'Забанен IP {obj.ip_address}',
                request=request,
            )

    def delete_model(self, request, obj):
        log_admin_action(
            request.user, 'unban_ip', f'Разбанен IP {obj.ip_address}',
            request=request,
        )
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        for ip in list(queryset.values_list('ip_address', flat=True)):
            log_admin_action(
                request.user, 'unban_ip', f'Разбанен IP {ip}', request=request,
            )
        super().delete_queryset(request, queryset)


@admin.register(AdminLog)
class AdminLogAdmin(admin.ModelAdmin):
    list_display = ('admin_label', 'action', 'target_user', 'timestamp', 'ip_address')
    list_filter = ('action', 'timestamp', 'admin')
    search_fields = ('admin_username', 'admin__username', 'target_user__username', 'description')
    readonly_fields = (
        'admin', 'admin_username', 'action', 'target_user', 'description',
        'timestamp', 'ip_address',
    )
    ordering = ('-timestamp',)

    @admin.display(description='Админ')
    def admin_label(self, obj):
        if obj.admin_username:
            return obj.admin_username
        return obj.admin.username if obj.admin_id else '—'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeviceToken)
class DeviceTokenAdmin(admin.ModelAdmin):
    list_display = (
        'id', 'user', 'name', 'platform', 'token_prefix',
        'created_at', 'last_used_at', 'expires_at', 'revoked_at',
    )
    list_filter = ('platform', 'revoked_at', 'created_at')
    search_fields = ('user__username', 'name', 'token_prefix')
    readonly_fields = (
        'id', 'user', 'name', 'platform', 'token_hash', 'token_prefix',
        'scopes', 'created_at', 'last_used_at', 'expires_at', 'revoked_at',
    )
    ordering = ('-created_at',)

    def has_add_permission(self, request):
        return False

    @admin.action(description='Отозвать выбранные устройства')
    def revoke_tokens(self, request, queryset):
        updated = queryset.filter(revoked_at__isnull=True).update(
            revoked_at=timezone.now())
        self.message_user(
            request, f'Отозвано устройств: {updated}', messages.SUCCESS)

    actions = ['revoke_tokens']


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ('user', 'notification_type', 'title', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read', 'created_at')
    search_fields = ('user__username', 'title', 'message')
    ordering = ('-created_at',)
