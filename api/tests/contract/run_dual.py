"""Прогон одного REST-контракта против Django и Go на общей БД.

Запуск из корня репозитория:

    uv run python api/tests/contract/run_dual.py

Скрипт создаёт чистую SQLite-БД в ``.contract-cache/dual/``, применяет
миграции Django, поднимает Django и Go на одной БД, гоняет
``api.tests.contract.test_contract`` против обоих серверов и пишет общий
лог в ``api/tests/contract/artifacts/``. Код возврата ненулевой, если
упал хотя бы один прогон или сервер не поднялся.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORK = ROOT / '.contract-cache' / 'dual'
ARTIFACTS = ROOT / 'api' / 'tests' / 'contract' / 'artifacts'
DB_REL = Path('.contract-cache') / 'dual' / 'contract-dual.sqlite3'
MEDIA = WORK / 'media'
GO_BIN = WORK / 'constanta-ws.exe'

DJANGO_PORT = int(os.environ.get('CONTRACT_DJANGO_PORT', '18000'))
GO_PORT = int(os.environ.get('CONTRACT_GO_PORT', '18081'))
REDIS_URL = os.environ.get('WS_REDIS_URL', 'redis://127.0.0.1:6379/0')


def wait_port(host: str, port: int, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.25)
    raise RuntimeError(f'порт {host}:{port} не открылся: {last_error}')


def wait_http(url: str, timeout: float = 40.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                resp.read(128)
                return
        except urllib.error.HTTPError:
            return
        except Exception as exc:  # noqa: BLE001 - ждём готовности
            last_error = exc
            time.sleep(0.25)
    raise RuntimeError(f'HTTP {url} не ответил: {last_error}')


def stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001 - добиваем ниже
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass


def spawn(cmd: list[str], *, cwd: Path, env: dict[str, str],
          log, name: str) -> subprocess.Popen:
    log.write(f'[{name}] spawn: {" ".join(cmd)}\n')
    log.flush()
    kwargs: dict = {
        'cwd': str(cwd),
        'env': env,
        'stdout': log,
        'stderr': subprocess.STDOUT,
        'stdin': subprocess.DEVNULL,
    }
    if os.name == 'nt':
        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs['start_new_session'] = True
    return subprocess.Popen(cmd, **kwargs)


def run() -> int:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    MEDIA.mkdir(parents=True)
    GOTMP = WORK / 'gotmp'
    GOTMP.mkdir(parents=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    log_path = ARTIFACTS / f'contract-dual-{stamp}.log'
    latest = ARTIFACTS / 'contract-dual-latest.log'
    log = log_path.open('w', encoding='utf-8')
    log.write(f'contract dual run {stamp}\nroot={ROOT}\n')
    log.write(f'db={DB_REL.as_posix()}\n')
    log.write(f'django=127.0.0.1:{DJANGO_PORT} go=127.0.0.1:{GO_PORT}\n')
    cache_location = os.environ.get('CONTRACT_CACHE_LOCATION', '')
    log.write(
        f'cache={cache_location or "locmem"} ws_redis={REDIS_URL}\n\n'
    )
    log.flush()

    base_env = os.environ.copy()
    base_env.update({
        'DATABASE_URL': f'sqlite:///{DB_REL.as_posix()}',
        'MEDIA_ROOT': str(MEDIA),
        'WS_REDIS_URL': REDIS_URL,
        'REDIS_URL': REDIS_URL,
        'WS_EVENTS_ENABLED': '0',
        'USE_X_FORWARDED_FOR': '0',
        'TRUSTED_PROXIES': '',
        'GOTMPDIR': str(GOTMP),
    })
    # Чистый кэш лимитов в Redis для Django/Go, если он доступен.
    cache_location = os.environ.get('CONTRACT_CACHE_LOCATION', '')
    if cache_location:
        base_env['CACHE_BACKEND'] = 'django_redis.cache.RedisCache'
        base_env['CACHE_LOCATION'] = cache_location
        base_env['RATE_LIMIT_REDIS_URL'] = cache_location
        base_env['RATE_LIMIT_KEY_PREFIX'] = ':1:ratelimit:'
    else:
        base_env['CACHE_BACKEND'] = (
            'django.core.cache.backends.locmem.LocMemCache'
        )
        base_env['CACHE_LOCATION'] = 'contract-dual'

    log.write('--- migrate ---\n')
    log.flush()
    migrate = subprocess.run(
        [sys.executable, 'manage.py', 'migrate', '--noinput'],
        cwd=str(ROOT), env=base_env, stdout=log, stderr=subprocess.STDOUT,
        timeout=300,
    )
    if migrate.returncode != 0:
        log.write(f'migrate failed: {migrate.returncode}\n')
        log.close()
        print(log_path)
        print('FAILED: migrate')
        return 1

    log.write('\n--- build Go ---\n')
    log.flush()
    build = subprocess.run(
        ['go', 'build', '-o', str(GO_BIN), './cmd/ws'],
        cwd=str(ROOT / 'realtime'), env=base_env, stdout=log,
        stderr=subprocess.STDOUT, timeout=300,
    )
    if build.returncode != 0:
        log.write(f'go build failed: {build.returncode}\n')
        log.close()
        print(log_path)
        print('FAILED: build')
        return 1

    django_env = base_env.copy()
    django_env['BASE_URL'] = f'http://127.0.0.1:{DJANGO_PORT}'
    django_env['DJANGO_SETTINGS_MODULE'] = 'Constanta.settings'
    go_env = base_env.copy()
    go_env.update({
        'WS_ADDR': f'127.0.0.1:{GO_PORT}',
        'DJANGO_INTERNAL_URL': f'http://127.0.0.1:{DJANGO_PORT}',
        'WS_INTERNAL_SECRET': os.environ.get('WS_INTERNAL_SECRET', 'dual'),
    })

    django_proc = go_proc = None
    failures: list[str] = []
    try:
        django_proc = spawn(
            [sys.executable, 'manage.py', 'runserver',
             f'127.0.0.1:{DJANGO_PORT}', '--noreload'],
            cwd=ROOT, env=django_env, log=log, name='django',
        )
        wait_port('127.0.0.1', DJANGO_PORT)
        wait_http(f'http://127.0.0.1:{DJANGO_PORT}/api/v1/me/')

        go_proc = spawn(
            [str(GO_BIN)], cwd=ROOT, env=go_env, log=log, name='go',
        )
        wait_port('127.0.0.1', GO_PORT)
        wait_http(f'http://127.0.0.1:{GO_PORT}/healthz')

        for label, port in (('django', DJANGO_PORT), ('go', GO_PORT)):
            log.write(f'\n===== contract vs {label} =====\n')
            log.flush()
            run_env = os.environ.copy()
            run_env.pop('CONTRACT_USER_A', None)
            run_env.pop('CONTRACT_USER_B', None)
            run_env.pop('CONTRACT_USER_C', None)
            run_env.pop('CONTRACT_TOKEN_A', None)
            run_env.pop('CONTRACT_TOKEN_B', None)
            run_env.update(base_env)
            run_env['BASE_URL'] = f'http://127.0.0.1:{port}'
            run_env['DJANGO_SETTINGS_MODULE'] = 'Constanta.settings'
            result = subprocess.run(
                [sys.executable, '-m', 'unittest',
                 'api.tests.contract.test_contract', '-v'],
                cwd=str(ROOT), env=run_env, stdout=log,
                stderr=subprocess.STDOUT, timeout=600,
            )
            log.write(f'[{label}] exit={result.returncode}\n')
            log.flush()
            if result.returncode != 0:
                failures.append(label)
    except Exception as exc:  # noqa: BLE001
        log.write(f'\nrunner error: {exc}\n')
        failures.append('runner')
    finally:
        stop_process(go_proc)
        stop_process(django_proc)
        log.flush()
        log.close()
        shutil.copyfile(log_path, latest)

    print(log_path)
    print(latest)
    if failures:
        print('FAILED: ' + ', '.join(failures))
        return 1
    print('OK: contract passed against Django and Go on shared DB')
    return 0


if __name__ == '__main__':
    raise SystemExit(run())
