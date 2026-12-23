"""Ошибки клиента API Constanta."""


class ConstantaError(Exception):
    """Базовая ошибка клиента."""


class ConstantaTransportError(ConstantaError):
    """Сетевая ошибка или некорректный ответ транспорта."""


class ConstantaAPIError(ConstantaError):
    """Ошибка контракта: ``{error: {code, message, details}}``."""

    def __init__(self, status, code, message, details=None, retry_after=None):
        super().__init__(f'{status} {code}: {message}')
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.retry_after = retry_after

    @property
    def is_rate_limited(self):
        return self.status == 429
