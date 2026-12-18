"""Ключ, которым программа входит как обычный пользователь.

Секрет показывается один раз при создании. В базе остаётся только хеш,
поэтому утечка базы не отдаёт готовый ключ.
"""

import hashlib
import secrets

from django.contrib.auth import get_user_model

PREFIX = 'ct_'
MAX_TOKEN_LENGTH = 200


def hash_api_key(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def generate_api_key():
    """Возвращает (секрет, хеш, видимый префикс)."""
    token = PREFIX + secrets.token_urlsafe(32)
    return token, hash_api_key(token), token[:11]


def presented_api_key(request):
    """Секрет из заголовка.

    Пустая строка — ключ не передавали. ``None`` — передали, но он
    заведомо не годится (слишком длинный).
    """
    auth = request.META.get('HTTP_AUTHORIZATION', '')
    if auth[:7].lower() == 'bearer ':
        token = auth[7:].strip()
    else:
        token = (request.META.get('HTTP_X_API_KEY') or '').strip()
    if not token:
        return ''
    if len(token) > MAX_TOKEN_LENGTH or '\x00' in token:
        return None
    return token


def user_for_api_key(token):
    if not token:
        return None
    User = get_user_model()
    return User.objects.filter(api_key_hash=hash_api_key(token)).first()
