from django.conf import settings
from django.core.exceptions import ValidationError

NAME_MAX_LENGTH = 100
DEFAULT_DESCRIPTION_MAX_LENGTH = 1000


def normalize_conversation_name(value):
    name = (value or '').strip()
    if not name:
        raise ValidationError('Название не может быть пустым')
    if len(name) > NAME_MAX_LENGTH:
        raise ValidationError(
            f'Название не может быть длиннее {NAME_MAX_LENGTH} символов')
    return name


def normalize_description(value):
    """Срезает пробелы и проверяет длину описания группы/канала (П-69)."""
    description = (value or '').strip()
    max_length = getattr(
        settings, 'MAX_DESCRIPTION_LENGTH', DEFAULT_DESCRIPTION_MAX_LENGTH)
    if len(description) > max_length:
        raise ValidationError(
            f'Описание не может превышать {max_length} символов')
    return description
