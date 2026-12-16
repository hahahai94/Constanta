from django.utils.dateparse import parse_datetime

# Короткое окно: страница не должна рисовать сотни пузырей разом.
# Остальное подгружается кнопкой «Загрузить ещё».
MESSAGES_PER_PAGE = 30
MESSAGE_RELATED_FIELDS = ('sender', 'receiver', 'reply_to', 'reply_to__sender')


def parse_before(value):
    if not value:
        return None
    try:
        return parse_datetime(value)
    except ValueError:
        return None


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
        if before is not None:
            queryset = queryset.filter(created_at__lt=before)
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
    from django.db.models import Q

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
        return list(queryset.order_by('created_at', 'id')[:limit])

    pool = side(user, peer) + side(peer, user)
    pool.sort(key=_message_rank)
    return pool[:limit]


def load_message_page(queryset, before=None, limit=MESSAGES_PER_PAGE):
    queryset = queryset.select_related(*MESSAGE_RELATED_FIELDS)
    if before is not None:
        queryset = queryset.filter(created_at__lt=before)
    rows = list(queryset.order_by('-created_at')[:limit + 1])
    has_earlier = len(rows) > limit
    rows = rows[:limit]
    rows.reverse()
    return rows, has_earlier


def build_earlier_url(request, messages, has_earlier):
    if not has_earlier or not messages:
        return ''
    params = request.GET.copy()
    params['before'] = messages[0].created_at.isoformat()
    return f"{request.path}?{params.urlencode()}"
