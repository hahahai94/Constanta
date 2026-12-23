"""Live nginx proxy, rollback, shared-cache and shared-preview checks.

Starts Django, the Go API and the real deploy/nginx/constanta.conf behind a
portable nginx, then exercises the contract and switchover scenarios:

* REST contract through nginx against Go, then after rollback against Django;
* nginx client_max_body_size 413 above 25 MiB and a small upload accepted;
* a ~1 MiB attachment round trip (large response body);
* shared Redis rate limiter: 20 failed logins -> 429, still 429 after
  rollback, spoofed X-Forwarded-For overwritten by nginx;
* shared previews: Go-generated preview served by Django and vice versa;
* message written through Go is readable through Django after rollback.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
from pathlib import Path

import redis

ROOT = Path(__file__).resolve().parents[3]
WORK = ROOT / '.contract-cache' / 'nginx-live'
DB_REL = Path('.contract-cache') / 'nginx-live' / 'contract-nginx.sqlite3'
MEDIA = WORK / 'media'
GO_BIN = WORK / 'constanta-ws.exe'
GOTMP = WORK / 'gotmp'
ARTIFACTS = ROOT / 'api' / 'tests' / 'contract' / 'artifacts'

DJANGO_PORT = int(os.environ.get('CONTRACT_DJANGO_PORT', '18010'))
GO_PORT = int(os.environ.get('CONTRACT_GO_PORT', '18091'))
NGINX_PORT = int(os.environ.get('CONTRACT_NGINX_PORT', '18090'))

REDIS_CACHE_URL = os.environ.get(
    'CONTRACT_CACHE_LOCATION', 'redis://127.0.0.1:6379/4')
WS_REDIS_URL = os.environ.get('WS_REDIS_URL', 'redis://127.0.0.1:6379/5')
NGINX_BIN = Path(os.environ.get(
    'NGINX_BIN',
    ROOT / '.contract-cache' / 'tools' / 'nginx-1.28.0' / 'nginx.exe',
))
RUNTIME = Path(os.environ.get(
    'CONTRACT_NGINX_RUNTIME', str(WORK / 'nginx-runtime')))

USER_A = 'contract_alice'
USER_B = 'contract_bob'
PASSWORD = 'contract-pass-123'
LOGIN_LIMIT_IP = '127.0.0.1'
BASE = f'http://127.0.0.1:{NGINX_PORT}'


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body

    def json(self):
        return json.loads(self.body.decode('utf-8'))

    def text(self):
        return self.body.decode('utf-8', 'replace')


def wait_port(host, port, timeout=40.0):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f'port {host}:{port} is not open: {last_error}')


def wait_http(url, timeout=40.0):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                resp.read(128)
                return
        except urllib.error.HTTPError:
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f'HTTP {url} did not respond: {last_error}')


def stop_process(proc):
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
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass


def spawn(cmd, *, cwd, env, log, name):
    log.write(f'[{name}] spawn: {" ".join(cmd)}\n')
    log.flush()
    kwargs = {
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


def http_request(method, path, *, token=None, headers=None, body=None,
                 json_body=None, timeout=60):
    url = path if path.startswith('http') else BASE + path
    req_headers = {}
    data = body
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
        req_headers['Content-Type'] = 'application/json'
    if token:
        req_headers['Authorization'] = f'Bearer {token}'
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return Response(resp.status, dict(resp.headers), resp.read())
    except urllib.error.HTTPError as exc:
        return Response(exc.code, dict(exc.headers), exc.read())


def make_png(width, height, offset=0):
    def chunk(tag, data):
        return (
            struct.pack('>I', len(data)) + tag + data
            + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
        )

    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row.extend((
                (x * 4 + offset) % 256,
                (y * 5 + offset * 2) % 256,
                (x + y + offset * 3) % 256,
            ))
        rows.append(bytes(row))
    raw = b''.join(rows)
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
        + chunk(b'IDAT', zlib.compress(raw))
        + chunk(b'IEND', b'')
    )


def multipart_body(fields, file_field, filename, content, content_type):
    boundary = '----constanta' + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f'{value}\r\n'.encode('utf-8')
        )
    parts.append(
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{filename}"\r\n'
        f'Content-Type: {content_type}\r\n\r\n'.encode('utf-8')
    )
    parts.append(content)
    parts.append(b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode('utf-8'))
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def upload_attachment(token, peer_id, filename, content, content_type,
                      *, label):
    body, ctype = multipart_body({
        'conversation_key': f'direct:{peer_id}',
        'content': label,
        'client_key': 'nginx-' + uuid.uuid4().hex,
    }, 'attachment', filename, content, content_type)
    resp = http_request(
        'POST', '/api/v1/messages/', token=token, body=body,
        headers={'Content-Type': ctype}, timeout=120,
    )
    return resp


def login(username, password=PASSWORD, *, extra_headers=None):
    resp = http_request(
        'POST', '/api/v1/auth/login/',
        json_body={'username': username, 'password': password},
        headers=extra_headers,
    )
    if resp.status != 200:
        raise AssertionError(
            f'login {username!r}: {resp.status} {resp.text()}')
    data = resp.json()
    return data['token'], data['user']['id'], data


def clear_rate_limits(rdb, log):
    keys = list(rdb.scan_iter(match=':1:ratelimit:*'))
    if keys:
        rdb.delete(*keys)
    log.write(f'[rate-limit] cleared {len(keys)} redis keys\n')
    log.flush()


def probe_oversized(content_length=25 * 1024 * 1024 + 1):
    sock = socket.create_connection(('127.0.0.1', NGINX_PORT), timeout=10)
    sock.settimeout(10)
    request = (
        'POST /api/v1/messages/ HTTP/1.1\r\n'
        f'Host: 127.0.0.1:{NGINX_PORT}\r\n'
        'Connection: close\r\n'
        'Content-Type: multipart/form-data; boundary=oversized\r\n'
        f'Content-Length: {content_length}\r\n'
        '\r\n'
    ).encode('ascii')
    sock.sendall(request)
    chunks = []
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            if len(b''.join(chunks)) > 1024:
                break
    except socket.timeout:
        pass
    finally:
        sock.close()
    raw = b''.join(chunks)
    first_line = raw.split(b'\r\n', 1)[0].decode('latin1', 'replace')
    parts = first_line.split()
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    return status, first_line, raw[:300]


def write_nginx_runtime(active):
    if RUNTIME.exists():
        shutil.rmtree(RUNTIME)
    for name in ('logs', 'client_body', 'proxy', 'fastcgi', 'uwsgi', 'scgi'):
        (RUNTIME / name).mkdir(parents=True, exist_ok=True)
    conf = (ROOT / 'deploy' / 'nginx' / 'constanta.conf').read_text(
        encoding='utf-8')
    conf = conf.replace(
        'include /etc/nginx/constanta/api-upstream.conf;',
        'include ./api-upstream.conf;',
    )
    conf = conf.replace(
        'listen 127.0.0.1:8080;',
        f'listen 127.0.0.1:{NGINX_PORT};',
    )
    conf = conf.replace(
        'server 127.0.0.1:8000;',
        f'server 127.0.0.1:{DJANGO_PORT};',
    )
    conf = conf.replace(
        'server 127.0.0.1:8081;',
        f'server 127.0.0.1:{GO_PORT};',
    )
    (RUNTIME / 'constanta.conf').write_text(conf, encoding='utf-8')
    # Relative paths keep nginx working from a Unicode workspace on Windows.
    main_conf = """
worker_processes 1;
daemon off;
pid ./nginx.pid;
error_log ./error.log info;

events {
    worker_connections 256;
}

http {
    access_log ./access.log;
    client_body_temp_path ./client_body;
    proxy_temp_path ./proxy;
    fastcgi_temp_path ./fastcgi;
    uwsgi_temp_path ./uwsgi;
    scgi_temp_path ./scgi;
    include ./constanta.conf;
}
"""
    (RUNTIME / 'nginx.conf').write_text(main_conf, encoding='utf-8')
    set_upstream(active)


def set_upstream(target):
    src = ROOT / 'deploy' / 'nginx' / f'api-upstream-{target}.conf'
    text = src.read_text(encoding='utf-8')
    text = text.replace('127.0.0.1:8000', f'127.0.0.1:{DJANGO_PORT}')
    text = text.replace('127.0.0.1:8081', f'127.0.0.1:{GO_PORT}')
    (RUNTIME / 'api-upstream.conf').write_text(text, encoding='utf-8')


def nginx_cmd(*args):
    return [str(NGINX_BIN), '-p', './', '-c', 'nginx.conf', *args]


def nginx_check(env, log):
    result = subprocess.run(
        nginx_cmd('-t'), cwd=str(RUNTIME), env=env, stdout=log,
        stderr=subprocess.STDOUT, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f'nginx -t failed: {result.returncode}')


def nginx_reload(env, log):
    result = subprocess.run(
        nginx_cmd('-s', 'reload'), cwd=str(RUNTIME), env=env, stdout=log,
        stderr=subprocess.STDOUT, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f'nginx reload failed: {result.returncode}')
    time.sleep(0.5)


def current_backend():
    resp = http_request('GET', '/api/v1/me/')
    if 'x-frame-options' in resp.headers:
        return 'django'
    return 'go'


def wait_backend(expected, log, timeout=15.0):
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        try:
            backend = current_backend()
            seen.append(backend)
            if backend == expected:
                log.write(
                    f'[nginx] active backend switched to {expected}\n')
                log.flush()
                return
        except Exception as exc:  # noqa: BLE001
            seen.append(f'error:{exc}')
        time.sleep(0.2)
    raise AssertionError(
        f'nginx backend did not switch to {expected}; seen={seen[-8:]}')


def run_contract(label, base_env, log):
    log.write(f'\n===== contract vs {label} through nginx =====\n')
    log.flush()
    run_env = os.environ.copy()
    for key in (
        'CONTRACT_USER_A', 'CONTRACT_USER_B', 'CONTRACT_USER_C',
        'CONTRACT_TOKEN_A', 'CONTRACT_TOKEN_B', 'CONTRACT_SESSION_COOKIE',
    ):
        run_env.pop(key, None)
    run_env.update(base_env)
    run_env['BASE_URL'] = BASE
    run_env['DJANGO_SETTINGS_MODULE'] = 'Constanta.settings'
    result = subprocess.run(
        [sys.executable, '-m', 'unittest',
         'api.tests.contract.test_contract', '-v'],
        cwd=str(ROOT), env=run_env, stdout=log,
        stderr=subprocess.STDOUT, timeout=600,
    )
    log.write(f'[nginx-{label}] contract exit={result.returncode}\n')
    log.flush()
    return result.returncode


def run():
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    MEDIA.mkdir(parents=True)
    GOTMP.mkdir(parents=True)

    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    log_path = ARTIFACTS / f'nginx-live-{stamp}.log'
    latest = ARTIFACTS / 'nginx-live-latest.log'
    log = log_path.open('w', encoding='utf-8')
    log.write(f'nginx live run {stamp}\nroot={ROOT}\n')
    log.write(
        f'django=127.0.0.1:{DJANGO_PORT} go=127.0.0.1:{GO_PORT} '
        f'nginx=127.0.0.1:{NGINX_PORT}\n'
    )
    log.write(
        f'cache={REDIS_CACHE_URL} ws={WS_REDIS_URL} '
        f'runtime={RUNTIME}\n\n'
    )
    log.flush()

    cache = redis.Redis.from_url(REDIS_CACHE_URL)
    ws_cache = redis.Redis.from_url(WS_REDIS_URL)
    cache.flushdb()
    ws_cache.flushdb()

    base_env = os.environ.copy()
    base_env.update({
        'DATABASE_URL': f'sqlite:///{DB_REL.as_posix()}',
        'MEDIA_ROOT': str(MEDIA),
        'CACHE_BACKEND': 'django_redis.cache.RedisCache',
        'CACHE_LOCATION': REDIS_CACHE_URL,
        'RATE_LIMIT_REDIS_URL': REDIS_CACHE_URL,
        'RATE_LIMIT_KEY_PREFIX': ':1:ratelimit:',
        'WS_REDIS_URL': WS_REDIS_URL,
        'REDIS_URL': WS_REDIS_URL,
        'WS_EVENTS_ENABLED': '0',
        'USE_X_FORWARDED_FOR': '1',
        'TRUSTED_PROXIES': '127.0.0.1',
        'GOTMPDIR': str(GOTMP),
        'PYTHONIOENCODING': 'utf-8',
    })

    failures = []
    django_proc = go_proc = nginx_proc = None
    try:
        log.write('--- migrate ---\n')
        log.flush()
        migrate = subprocess.run(
            [sys.executable, 'manage.py', 'migrate', '--noinput'],
            cwd=str(ROOT), env=base_env, stdout=log,
            stderr=subprocess.STDOUT, timeout=300,
        )
        if migrate.returncode != 0:
            raise RuntimeError(f'migrate failed: {migrate.returncode}')

        log.write('\n--- build Go ---\n')
        log.flush()
        build = subprocess.run(
            ['go', 'build', '-o', str(GO_BIN), './cmd/ws'],
            cwd=str(ROOT / 'realtime'), env=base_env, stdout=log,
            stderr=subprocess.STDOUT, timeout=300,
        )
        if build.returncode != 0:
            raise RuntimeError(f'go build failed: {build.returncode}')

        django_env = base_env.copy()
        django_env['DJANGO_SETTINGS_MODULE'] = 'Constanta.settings'
        go_env = base_env.copy()
        go_env.update({
            'WS_ADDR': f'127.0.0.1:{GO_PORT}',
            'DJANGO_INTERNAL_URL': f'http://127.0.0.1:{DJANGO_PORT}',
            'WS_INTERNAL_SECRET': os.environ.get('WS_INTERNAL_SECRET', 'nginx'),
        })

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

        if not NGINX_BIN.is_file():
            raise RuntimeError(f'nginx binary missing: {NGINX_BIN}')
        write_nginx_runtime('go')
        nginx_check(base_env, log)
        nginx_proc = spawn(
            nginx_cmd(), cwd=RUNTIME, env=base_env, log=log, name='nginx',
        )
        wait_port('127.0.0.1', NGINX_PORT)
        wait_http(f'{BASE}/healthz')
        wait_backend('go', log)

        if run_contract('go', base_env, log) != 0:
            failures.append('contract-go')

        # --- Go-specific checks (through nginx, Go active) ---
        clear_rate_limits(cache, log)
        token_a, alice_id, _ = login(USER_A)
        token_b, bob_id, _ = login(USER_B)
        log.write(
            f'[setup] logged in alice={alice_id} bob={bob_id} via Go\n')

        status, line, preview = probe_oversized()
        log.write(
            f'[upload-limit] >25MiB: status={status} line={line!r} '
            f'body={preview!r}\n')
        if status != 413:
            failures.append('upload-413')

        go_png = make_png(64, 48, offset=17)
        small_resp = upload_attachment(
            token_a, bob_id, 'go-preview.png', go_png, 'image/png',
            label='go preview source',
        )
        log.write(
            f'[small-upload] status={small_resp.status} '
            f'len(file)={len(go_png)}\n')
        if small_resp.status != 201:
            failures.append('small-upload')
            raise AssertionError(
                f'small upload failed: {small_resp.status} '
                f'{small_resp.text()[:300]}')
        go_msg = small_resp.json()
        go_attachment_id = go_msg['message_id']
        go_thumb_url = f'/api/v1/attachments/{go_attachment_id}/?inline=1&thumb=1'
        go_thumb = http_request('GET', go_thumb_url, token=token_a)
        log.write(
            f'[go-preview] status={go_thumb.status} '
            f'ctype={go_thumb.headers.get("content-type")} '
            f'bytes={len(go_thumb.body)}\n')
        if (
            go_thumb.status != 200
            or not go_thumb.headers.get('content-type', '').startswith(
                'image/jpeg')
            or not go_thumb.body.startswith(b'\xff\xd8\xff')
        ):
            failures.append('go-preview')
            raise AssertionError(
                f'Go preview failed: {go_thumb.status} '
                f'{go_thumb.headers} {go_thumb.body[:80]!r}')

        large_content = (
            b'Constanta nginx large response check 0123456789\n' * 30000
        )[:1024 * 1024]
        large_hash = hashlib.sha256(large_content).hexdigest()
        large_resp = upload_attachment(
            token_a, bob_id, 'large.txt', large_content, 'text/plain',
            label='large response source',
        )
        log.write(
            f'[large-upload] status={large_resp.status} '
            f'len(file)={len(large_content)}\n')
        if large_resp.status != 201:
            failures.append('large-upload')
            raise AssertionError(
                f'large upload failed: {large_resp.status} '
                f'{large_resp.text()[:300]}')
        large_id = large_resp.json()['message_id']
        large_dl_url = f'/api/v1/attachments/{large_id}/'
        large_dl = http_request('GET', large_dl_url, token=token_a)
        dl_hash = hashlib.sha256(large_dl.body).hexdigest()
        log.write(
            f'[large-response] status={large_dl.status} '
            f'bytes={len(large_dl.body)} sha256_match='
            f'{dl_hash == large_hash}\n')
        if (
            large_dl.status != 200
            or len(large_dl.body) != len(large_content)
            or dl_hash != large_hash
        ):
            failures.append('large-response')

        marker_content = 'nginx marker ' + uuid.uuid4().hex
        marker_resp = http_request(
            'POST', '/api/v1/messages/', token=token_a,
            json_body={
                'conversation_key': f'direct:{bob_id}',
                'content': marker_content,
                'client_key': 'nginx-marker-' + uuid.uuid4().hex[:12],
            },
        )
        log.write(
            f'[marker-create] status={marker_resp.status} '
            f'body={marker_resp.text()[:200]}\n')
        if marker_resp.status != 201:
            failures.append('marker-create')
            raise AssertionError('marker create failed')
        marker_id = marker_resp.json()['message_id']

        clear_rate_limits(cache, log)
        bad_statuses = []
        for index in range(20):
            resp = http_request(
                'POST', '/api/v1/auth/login/',
                json_body={
                    'username': f'nginx_probe_{index}',
                    'password': 'wrong-password',
                },
                headers={
                    'X-Forwarded-For': f'198.51.100.{index + 1}',
                },
            )
            bad_statuses.append(resp.status)
        limited = http_request(
            'POST', '/api/v1/auth/login/',
            json_body={
                'username': 'nginx_probe_21',
                'password': 'wrong-password',
            },
            headers={'X-Forwarded-For': '203.0.113.21'},
        )
        log.write(
            f'[rate-limit] go failed-statuses={bad_statuses} '
            f'21st={limited.status} retry-after={limited.headers.get("retry-after")} '
            f'body={limited.text()[:200]}\n')
        if any(status != 401 for status in bad_statuses) or limited.status != 429:
            failures.append('rate-limit-go')

        # --- rollback to Django ---
        log.write('\n--- rollback: api-upstream-django.conf ---\n')
        log.flush()
        set_upstream('django')
        nginx_reload(base_env, log)
        wait_backend('django', log)

        rollback_limited = http_request(
            'POST', '/api/v1/auth/login/',
            json_body={
                'username': 'nginx_probe_rollback',
                'password': 'wrong-password',
            },
            headers={'X-Forwarded-For': '203.0.113.99'},
        )
        log.write(
            f'[rate-limit-rollback] status={rollback_limited.status} '
            f'body={rollback_limited.text()[:200]}\n')
        if rollback_limited.status != 429:
            failures.append('rate-limit-rollback')

        go_preview_on_django = http_request(
            'GET', go_thumb_url, token=token_a)
        same_go_preview = (
            go_preview_on_django.status == 200
            and go_preview_on_django.body == go_thumb.body
        )
        log.write(
            f'[preview-go-on-django] status={go_preview_on_django.status} '
            f'bytes={len(go_preview_on_django.body)} '
            f'bytes_match={go_preview_on_django.body == go_thumb.body}\n')
        if not same_go_preview:
            failures.append('preview-go-on-django')

        history = http_request(
            'GET',
            f'/api/v1/messages/history/?conversation_key=direct:{bob_id}&limit=50',
            token=token_a,
        )
        marker_found = False
        if history.status == 200:
            try:
                messages = history.json().get('messages', [])
                marker_found = any(
                    (m.get('id') == marker_id or m.get('content') == marker_content)
                    for m in messages
                )
            except Exception:  # noqa: BLE001
                marker_found = False
        log.write(
            f'[marker-read-via-django] status={history.status} '
            f'marker_id={marker_id} found={marker_found}\n')
        if not marker_found:
            failures.append('marker-read-django')

        django_png = make_png(48, 32, offset=91)
        django_upload = upload_attachment(
            token_a, bob_id, 'django-preview.png', django_png, 'image/png',
            label='django preview source',
        )
        log.write(
            f'[django-upload] status={django_upload.status} '
            f'len(file)={len(django_png)}\n')
        if django_upload.status != 201:
            failures.append('django-upload')
            raise AssertionError(
                f'Django upload failed: {django_upload.status} '
                f'{django_upload.text()[:300]}')
        django_attachment_id = django_upload.json()['message_id']
        django_thumb_url = (
            f'/api/v1/attachments/{django_attachment_id}/?inline=1&thumb=1')
        django_thumb = http_request(
            'GET', django_thumb_url, token=token_a)
        log.write(
            f'[django-preview] status={django_thumb.status} '
            f'ctype={django_thumb.headers.get("content-type")} '
            f'bytes={len(django_thumb.body)}\n')
        if (
            django_thumb.status != 200
            or not django_thumb.body.startswith(b'\xff\xd8\xff')
        ):
            failures.append('django-preview')
            raise AssertionError('Django preview failed')

        clear_rate_limits(cache, log)
        if run_contract('django', base_env, log) != 0:
            failures.append('contract-django')

        # --- switch back to Go and cross-serve Django preview ---
        log.write('\n--- switch back: api-upstream-go.conf ---\n')
        log.flush()
        set_upstream('go')
        nginx_reload(base_env, log)
        wait_backend('go', log)

        django_preview_on_go = http_request(
            'GET', django_thumb_url, token=token_a)
        same_django_preview = (
            django_preview_on_go.status == 200
            and django_preview_on_go.body == django_thumb.body
        )
        log.write(
            f'[preview-django-on-go] status={django_preview_on_go.status} '
            f'bytes={len(django_preview_on_go.body)} '
            f'bytes_match={django_preview_on_go.body == django_thumb.body}\n')
        if not same_django_preview:
            failures.append('preview-django-on-go')

    except Exception as exc:  # noqa: BLE001
        log.write(f'\nrunner error: {exc}\n')
        failures.append('runner')
    finally:
        stop_process(nginx_proc)
        stop_process(go_proc)
        stop_process(django_proc)
        for name in ('error.log', 'access.log'):
            extra = RUNTIME / name
            if extra.is_file():
                try:
                    log.write(f'\n--- nginx {name} (tail) ---\n')
                    lines = extra.read_text(
                        encoding='utf-8', errors='replace').splitlines()
                    log.write('\n'.join(lines[-80:]) + '\n')
                except Exception:  # noqa: BLE001
                    pass
        log.flush()
        log.close()
        shutil.copyfile(log_path, latest)
        cache.close()
        ws_cache.close()

    print(log_path)
    print(latest)
    if failures:
        print('FAILED: ' + ', '.join(failures))
        return 1
    print('OK: nginx live proxy, rollback, previews and shared limiter passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(run())
