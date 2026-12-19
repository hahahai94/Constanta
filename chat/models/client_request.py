from django.conf import settings
from django.db import models


class MessageClientRequest(models.Model):
    """Ключ повторной отправки: один пользователь + ключ = одно сообщение.

    Хранится ограниченно: старые ключи снимаются при следующих отправках,
    чтобы таблица не росла вместе с перепиской.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name='message_client_requests',
        on_delete=models.CASCADE,
    )
    client_key = models.CharField(max_length=64)
    message = models.ForeignKey(
        'chat.Message',
        related_name='client_requests',
        on_delete=models.CASCADE,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'message_client_requests'
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'client_key'],
                name='uniq_message_client_request',
            ),
        ]

    def __str__(self):
        return f'{self.user_id}:{self.client_key}'
