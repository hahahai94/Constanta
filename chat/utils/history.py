from django.db.models import Q
from django.utils.dateparse import parse_datetime

# Короткое окно: страница не должна рисовать сотни пузырей разом.
# Остальное подгружается кнопкой «Загрузить ещё».
MESSAGES_PER_PAGE = 30
MESSAGE_RELATED_FIELDS = ('sender', 'receiver', 'reply_to', 'reply_to__sender')


def parse_before(value):
    """Курсор «старше этого»: ``(created_at, id)``.

    Старая ссылка только со временем по-прежнему работает: id тогда ``None``,
    и граница остаётся строгим ``created_at < время``.
    """
    if not value:
        return None
    from chat.utils.cursors import parse_poll_cursor
    try:
        return parse_poll_cursor(value)
    except ValueError:
        try:
            parsed = parse_datetime(value)
        except ValueError:
            return None
        return (parsed, None) if parsed is not None else None


def _before_bounds(before):
    if before is None:
        return None, None
    if isinstance(before, tuple):
        return before[0], before[1] if len(before) > 1 else None
    return before, None


def _apply_before(queryset, before):
    before_dt, before_id = _before_bounds(before)
    if before_dt is None:
        return queryset
    if before_id is None:
        return queryset.filter(created_at__lt=before_dt)
    return queryset.filter(
        Q(created_at__lt=before_dt) |
        Q(created_at=before_dt, id__lt=before_id)
    )


def _message_rank(message):
    return (message.created_at, message.id)


def load_direct_page(user, peer, before=None, limit=MESSAGES_PER_PAGE):
    """Короткое окно личного диалога двумя чтениями по индексу.

    Запрос с OR в обе стороны на сотнях тысяч строк уже не берёт
    (отправитель, получатель, дата) и начинает перебирать диалог.
    """
    from chat.models import Message

    def side(sender, receiver):
        queryset = Message.objects.filter(
            sender=sender, receiver=receiver, is_deleted=False,
        )
        queryset = _apply_before(queryset, before)
        return list(
            queryset.select_related(*MESSAGE_RELATED_FIELDS)
            .order_by('-created_at', '-id')[:limit + 1]
        )

    pool = side(user, peer) + side(peer, user)
    pool.sort(key=_message_rank)
    has_earlier = len(pool) > limit
    return pool[-limit:], has_earlier


def load_direct_after(user, peer, after_dt=None, after_id=None, limit=30):
    """Новые личные сообщения после курсора, не больше ``limit`` штук."""
    from chat.models import Message

    def side(sender, receiver):
        queryset = Message.objects.filter(
            sender=sender, receiver=receiver, is_deleted=False,
        )
        if after_dt is not None and after_id is not None:
            queryset = queryset.filter(
                Q(created_at__gt=after_dt) |
                Q(created_at=after_dt, id__gt=after_id)
            )
        elif after_dt is not None:
            queryset = queryset.filter(created_at__gt=after_dt)
        else:
            newest = list(
                queryset.select_related(*MESSAGE_RELATED_FIELDS)
                .order_by('-created_at', '-id')[:limit]
            )
            newest.reverse()
            return newest
        return list(
            queryset.select_related(*MESSAGE_RELATED_FIELDS)
            .order_by('created_at', 'id')[:limit]
        )

    pool = side(user, peer) + side(peer, user)
    pool.sort(key=_message_rank)
    if after_dt is None:
        return pool[-limit:]
    return pool[:limit]


def load_message_page(queryset, before=None, limit=MESSAGES_PER_PAGE, newest_first=False):
    queryset = queryset.select_related(*MESSAGE_RELATED_FIELDS)
    queryset = _apply_before(queryset, before)
    rows = list(queryset.order_by('-created_at', '-id')[:limit + 1])
    has_earlier = len(rows) > limit
    rows = rows[:limit]
    if not newest_first:
        rows.reverse()
    return rows, has_earlier


def build_earlier_url(request, messages, has_earlier):
    if not has_earlier or not messages:
        return ''
    from chat.utils.cursors import format_poll_cursor
    params = request.GET.copy()
    params['before'] = format_poll_cursor(messages[0])
    return f"{request.path}?{params.urlencode()}"
