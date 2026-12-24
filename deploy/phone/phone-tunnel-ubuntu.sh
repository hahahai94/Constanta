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

# После kill-session proot может оставить старый cloudflared живым.
if command -v pkill >/dev/null 2>&1; then
  pkill -f 'cloudflared tunnel' 2>/dev/null || true
fi

# В Ubuntu/proot resolv.conf может указывать на недоступный 8.8.8.8.
if ! getent hosts cfd-features.argotunnel.com >/dev/null 2>&1; then
  rm -f /etc/resolv.conf
  {
    printf 'nameserver 1.1.1.1\n'
    printf 'nameserver 1.0.0.1\n'
    gw_hex="$(awk '$2 == "00000000" { print $3; exit }' /proc/net/route 2>/dev/null || true)"
    if [ "${#gw_hex}" -eq 8 ]; then
      printf 'nameserver %d.%d.%d.%d\n' "0x${gw_hex:6:2}" "0x${gw_hex:4:2}" "0x${gw_hex:2:2}" "0x${gw_hex:0:2}"
    fi
  } > /etc/resolv.conf
fi

# Мобильный proot часто теряет QUIC-сессии, поэтому туннель идёт по HTTP/2.
export TUNNEL_TRANSPORT_PROTOCOL=http2
exec cloudflared tunnel --no-autoupdate --protocol http2 run
