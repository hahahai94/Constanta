from django.conf import settings
from django.db import models


class DirectConversation(models.Model):
    """Последнее живое сообщение пары. Список чатов читает эти строки, не всю переписку."""

    user_low = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name='direct_conversations_low',
        on_delete=models.CASCADE,
    )
    user_high = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name='direct_conversations_high',
        on_delete=models.CASCADE,
    )
    last_message = models.ForeignKey(
        'chat.Message',
        related_name='direct_conversation_heads',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    last_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'direct_conversations'
        constraints = [
            models.UniqueConstraint(
                fields=['user_low', 'user_high'],
                name='uniq_direct_conversation_pair',
            ),
            models.CheckConstraint(
                condition=models.Q(user_low_id__lt=models.F('user_high_id')),
                name='direct_conversation_ordered_pair',
            ),
        ]
        indexes = [
            models.Index(fields=['user_low', '-last_at'], name='direct_low_last_at'),
            models.Index(fields=['user_high', '-last_at'], name='direct_high_last_at'),
        ]

    def __str__(self):
        return f'{self.user_low_id}:{self.user_high_id}'
