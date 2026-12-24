#!/bin/bash
set -Eeuo pipefail

TOKEN_FILE="${CONSTANTA_TUNNEL_ENV:-$HOME/.constanta-tunnel.env}"
if [ ! -f "$TOKEN_FILE" ]; then
  echo "Ошибка: не найден $TOKEN_FILE. Запусти deploy/phone/phone-start.sh." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
. "$TOKEN_FILE"
set +a

if [ -z "${TUNNEL_TOKEN:-}" ]; then
  echo "Ошибка: TUNNEL_TOKEN пуст в $TOKEN_FILE" >&2
  exit 1
fi

# Мобильный proot часто теряет QUIC-сессии, поэтому туннель идёт по HTTP/2.
export TUNNEL_TRANSPORT_PROTOCOL=http2
exec cloudflared tunnel --no-autoupdate --protocol http2 run
