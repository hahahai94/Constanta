import uuid
import os
from django.conf import settings
from django.db import models
from django.db.models import Q
from chat.utils import generate_file_hash
from chat.utils.storage import attachment_storage


def _attachment_upload_to(instance, filename):
    if instance.attachment_hash:
        h = instance.attachment_hash
    else:
        h = generate_file_hash(instance.attachment, instance.sender.id)
    ext = os.path.splitext(filename)[1].lower()
    return f"attachments/{h[:2]}/{h}{ext}"


class Message(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='sent_messages', on_delete=models.CASCADE)
    mentions = models.TextField(blank=True, default='')
    receiver = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='received_messages', on_delete=models.CASCADE, null=True,
                                 blank=True)
    group = models.ForeignKey('Group', related_name='messages', on_delete=models.CASCADE, null=True, blank=True)
    channel = models.ForeignKey('Channel', related_name='messages', on_delete=models.CASCADE, null=True, blank=True)
    content = models.TextField()

    reply_to = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='replies',
        verbose_name="Ответ на"
    )

    attachment_type = models.CharField(max_length=20, choices=[
        ('none', 'Нет'),
        ('image', 'Изображение'),
        ('file', 'Файл'),
        ('voice', 'Голосовое'),
    ], default='none')
    attachment = models.FileField(
        upload_to=_attachment_upload_to, storage=attachment_storage,
        null=True, blank=True,
    )
    attachment_hash = models.CharField(max_length=64, blank=True, default='')
    attachment_original_name = models.CharField(max_length=255, blank=True, default='')
    attachment_size = models.BigIntegerField(default=0)

    is_read = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'messages'
        ordering = ['created_at']
        verbose_name = 'Сообщение'
        verbose_name_plural = 'Сообщения'
        indexes = [
            models.Index(fields=['sender', 'receiver', 'created_at', 'id'], name='msg_direct_created_id'),
            models.Index(fields=['receiver', 'sender', 'created_at'], name='msg_received_created'),
            models.Index(fields=['group', 'created_at', 'id'], name='msg_group_created_id'),
            models.Index(fields=['channel', 'created_at', 'id'], name='msg_channel_created_id'),
            models.Index(fields=['attachment_hash']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(receiver__isnull=False, group__isnull=True, channel__isnull=True)
                    | Q(receiver__isnull=True, group__isnull=False, channel__isnull=True)
                    | Q(receiver__isnull=True, group__isnull=True, channel__isnull=False)
                ),
                name='message_single_recipient_check',
            ),
        ]

    def __str__(self):
        return f"{self.sender.username} -> {self.content[:20]}"

    def get_attachment_url(self):
        if self.attachment:
            from django.urls import reverse
            return reverse('download_attachment', args=[self.pk])
        return None

    def get_attachment_name(self):
        if self.attachment_original_name:
            return self.attachment_original_name
        if self.attachment:
            return self.attachment.name.split('/')[-1]
        return None

    @property
    def preview_text(self):
        """Короткое описание сообщения для списка чатов и цитат.

        Без этого у сообщения с одним вложением (фото, файл, голосовое) в
        списке чатов под ником было пусто: шаблон печатал только `content`,
        а он у таких сообщений пустой.
        """
        if self.content:
            return self.content
        if self.attachment_type == 'image':
            return 'Фото'
        if self.attachment_type == 'voice':
            return 'Голосовое сообщение'
        if self.attachment_type == 'file':
            name = self.get_attachment_name()
            return name or 'Файл'
        return 'Вложение' if self.attachment else ''

    def save(self, *args, **kwargs):
        if self.attachment:
            if not self.attachment_hash:
                self.attachment_hash = generate_file_hash(self.attachment, self.sender.id)
            if not self.attachment_original_name:
                self.attachment_original_name = self.attachment.name
            if not self.attachment_size:
                try:
                    self.attachment_size = self.attachment.size
                except Exception:
                    pass
        super().save(*args, **kwargs)
