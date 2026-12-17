import uuid

from django.utils import timezone
from django.utils.dateparse import parse_datetime


def format_poll_cursor(message):
    """Курсор polling: время создания сообщения и UUID как tie-breaker.

    Время отдаётся в ISO-формате с часовым поясом, чтобы клиент сравнивал
    сообщения без потери точности; UUID используется только при одинаковом
    времени создания.
    """
    return f'{message.created_at.isoformat()}|{message.id}'


def parse_poll_cursor(raw):
    """Разбирает курсор в ``(created_at, message_id)``.

    Если формат только ``|id`` повреждён — поднимаем ``ValueError``;
    старое значение без UUID допускается и даёт ``None`` в качестве id.
    """
    timestamp_part, separator, id_part = raw.partition('|')
    after_dt = parse_datetime(timestamp_part)
    if after_dt is None:
        raise ValueError('invalid cursor timestamp')
    if timezone.is_naive(after_dt):
        after_dt = timezone.make_aware(after_dt)

    after_id = None
    if separator:
        try:
            after_id = uuid.UUID(id_part)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError('invalid cursor id') from exc
    return after_dt, after_id
