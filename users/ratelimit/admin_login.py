from functools import wraps


def admin_login_rate_limit(view_func):
    """Тот же предел, что у входа на сайт.

    Считаются только неудачные POST. Успешный пароль снимает счётчик
    логина и не трогает счётчик адреса, иначе один верный вход снова
    открывает подбор.
    """

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        from users.ratelimit import clear, html_429
        from users.views.auth import (
            _login_limited,
            _normalized_login_username,
            _record_login_failure,
        )

        if request.method != 'POST':
            return view_func(request, *args, **kwargs)

        username = request.POST.get('username', '')
        if _login_limited(request, username):
            return html_429(request)

        response = view_func(request, *args, **kwargs)
        if getattr(response, 'status_code', None) == 302:
            clear(f'login_user:{_normalized_login_username(username)}')
            return response

        _record_login_failure(request, username)
        return response

    return wrapper
