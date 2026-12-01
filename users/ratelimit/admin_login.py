def admin_login_rate_limit(f):
    """Лимит попыток входа в админку через IP и логин."""
    def wrapper(request, *args, **kwargs):
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        from django.core.cache.backends.base import InvalidCacheBackendError

        User = get_user_model()
        ip = request.META.get('REMOTE_ADDR', 'unknown')
        username = request.POST.get('username', 'anonymous')

        try:
            key = f'admin_login_ip:{ip}'
            ip_attempts = cache.get(key, 0)
            if ip_attempts >= 20:
                return f'{{"detail": "Too many login attempts from this IP. Please try again later."}}', 429

            login_key = f'admin_login_user:{username}'
            user_attempts = cache.get(login_key, 0)
            if user_attempts >= 5:
                return f'{{"detail": "Too many login attempts for this user. Please try again later."}}', 429

            response = f(request, *args, **kwargs)

            if hasattr(response, 'status_code'):
                # Если вход успешен, сбрасываем счётчики
                if response.status_code == 302:
                    cache.delete(key)
                    cache.delete(login_key)
                else:
                    # Увеличиваем счётчики для неудачных попыток
                    cache.incr(key)
                    cache.incr(login_key)
                    # Устанавливаем TTL 5 минут
                    cache.expire(key, 300)
                    cache.expire(login_key, 300)

            return response
        except InvalidCacheBackendError:
            # Fallback: без кэша пропускаем лимитирование
            return f(request, *args, **kwargs)
    return wrapper
