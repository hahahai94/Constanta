#!/bin/bash
set -Eeuo pipefail

die() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

[ "$(id -u)" -eq 0 ] || die "запусти deploy/phone/phone-setup.sh из Termux"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_DIR"

# proot rootfs может иметь 8.8.8.8, недоступный на мобильных сетях.
rm -f /etc/resolv.conf
{
  printf 'nameserver 1.1.1.1\n'
  printf 'nameserver 1.0.0.1\n'
  gw_hex="$(awk '$2 == "00000000" { print $3; exit }' /proc/net/route 2>/dev/null || true)"
  if [ "${#gw_hex}" -eq 8 ]; then
    printf 'nameserver %d.%d.%d.%d\n' "0x${gw_hex:6:2}" "0x${gw_hex:4:2}" "0x${gw_hex:2:2}" "0x${gw_hex:0:2}"
  fi
} > /etc/resolv.conf

DOMAIN="${1:-${CONSTANTA_DOMAIN:-constanta.dpdns.org}}"
export PATH="$HOME/.local/bin:$PATH"
# proot/Android не всегда разрешает hardlink между cache и .venv.
export UV_LINK_MODE=copy

printf '==> Ставлю системные зависимости Ubuntu\n'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates curl git build-essential pkg-config openssl \
  libpq-dev libjpeg-dev zlib1g-dev libffi-dev libssl-dev

if ! command -v uv >/dev/null 2>&1; then
  printf '==> Ставлю uv\n'
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

printf '==> Ставлю Python 3.14 и зависимости проекта\n'
uv python install 3.14
uv sync --locked --no-dev

if [ ! -f .env ]; then
  secret="$(openssl rand -hex 32)"
  cat > .env <<EOF
SECRET_KEY=$secret
DEBUG=False
ALLOWED_HOSTS=$DOMAIN,127.0.0.1,localhost
CSRF_TRUSTED_ORIGINS=https://$DOMAIN
DATABASE_URL=sqlite:///db.sqlite3
USE_X_FORWARDED_FOR=False
USE_X_FORWARDED_HOST=False
TRUSTED_PROXIES=127.0.0.1
USE_X_FORWARDED_PROTO=True
SESSION_COOKIE_SECURE=True
CSRF_COOKIE_SECURE=True
SECURE_SSL_REDIRECT=True
SECURE_HSTS_SECONDS=31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS=True
SECURE_HSTS_PRELOAD=False
REDIS_URL=
WS_EVENTS_ENABLED=False
TIME_ZONE=Asia/Vladivostok
LANGUAGE_CODE=ru
EOF
  chmod 600 .env
  printf '==> Создан .env для https://%s\n' "$DOMAIN"
else
  printf '==> .env уже существует — оставляю как есть\n'
fi

printf '==> Применяю миграции и собираю статику\n'
uv run --no-sync python manage.py migrate --noinput
uv run --no-sync python manage.py collectstatic --noinput
uv run --no-sync python manage.py check

case "$(uname -m)" in
  aarch64|arm64) CF_ARCH=arm64 ;;
  armv7l|armv8l) CF_ARCH=arm ;;
  x86_64|amd64) CF_ARCH=amd64 ;;
  *) die "неизвестная архитектура $(uname -m)" ;;
esac

if ! command -v cloudflared >/dev/null 2>&1; then
  printf '==> Устанавливаю cloudflared (%s)\n' "$CF_ARCH"
  tmp="$(mktemp)"
  curl -fL --retry 3 -o "$tmp" \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${CF_ARCH}"
  install -m 0755 "$tmp" /usr/local/bin/cloudflared
  rm -f "$tmp"
fi

cloudflared --version
printf '==> Настройка Ubuntu завершена\n'
