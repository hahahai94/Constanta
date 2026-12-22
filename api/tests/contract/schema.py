"""Валидация JSON-ответов по OpenAPI 3.1 без сетевых зависимостей."""

import copy
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

OPENAPI_PATH = Path(__file__).resolve().parents[2] / 'contracts' / 'openapi.yaml'


def load_openapi():
    with OPENAPI_PATH.open(encoding='utf-8') as fh:
        return yaml.safe_load(fh)


def _resolve_pointer(document, ref):
    if not ref.startswith('#/'):
        raise ValueError(f'Внешние $ref не поддерживаются: {ref}')
    node = document
    for part in ref[2:].split('/'):
        part = part.replace('~1', '/').replace('~0', '~')
        node = node[part]
    return node


def dereference(document, node, _stack=None):
    """Разворачивает локальные $ref в копию узла (OpenAPI 3.1)."""
    stack = _stack or ()
    if isinstance(node, dict):
        if '$ref' in node:
            ref = node['$ref']
            if ref in stack:
                # Рекурсивных схем в контракте нет; защищаемся от циклов.
                return {}
            target = _resolve_pointer(document, ref)
            return dereference(document, target, stack + (ref,))
        return {key: dereference(document, value, stack)
                for key, value in node.items()}
    if isinstance(node, list):
        return [dereference(document, item, stack) for item in node]
    return node


class Contract:
    def __init__(self, document=None):
        self.document = document or load_openapi()
        self._cache = {}

    def response_schema(self, method, path_template, status):
        key = (method.lower(), path_template, int(status))
        if key in self._cache:
            return self._cache[key]
        operation = self.document['paths'][path_template][method.lower()]
        responses = operation.get('responses') or {}
        node = responses.get(str(status)) or responses.get('default')
        if node is None:
            raise AssertionError(
                f'В OpenAPI нет ответа {status} для {method} {path_template}')
        node = dereference(self.document, node)
        content = node.get('content') or {}
        if 'application/json' in content:
            schema = content['application/json'].get('schema')
            if schema is None:
                raise AssertionError('Нет схемы application/json')
            self._cache[key] = schema
            return schema
        # Единственный не-JSON ответ — скачивание файла.
        self._cache[key] = None
        return None

    def validate(self, method, path_template, status, payload):
        schema = self.response_schema(method, path_template, status)
        if schema is None:
            raise AssertionError(
                f'{method} {path_template} {status}: ожидался не-JSON ответ')
        validator = Draft202012Validator(schema)
        errors = sorted(
            validator.iter_errors(payload), key=lambda e: list(e.path),
        )
        if errors:
            first = errors[0]
            path = '/'.join(str(p) for p in first.absolute_path) or '<root>'
            raise AssertionError(
                f'{method} {path_template} {status}: ответ не соответствует '
                f'схеме в {path}: {first.message}\nОтвет: {payload!r}'
            )

    def validate_named(self, name, payload):
        schema = dereference(self.document, self.schema(name))
        validator = Draft202012Validator(schema)
        errors = sorted(
            validator.iter_errors(payload), key=lambda e: list(e.path),
        )
        if errors:
            first = errors[0]
            path = '/'.join(str(p) for p in first.absolute_path) or '<root>'
            raise AssertionError(
                f'Схема {name}: ошибка в {path}: {first.message}\n'
                f'Ответ: {payload!r}'
            )

    def schema(self, name):
        return copy.deepcopy(self.document['components']['schemas'][name])
