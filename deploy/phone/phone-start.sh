#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail

die() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

if ! command -v proot-distro >/dev/null 2>&1 || [ -z "${PREFIX:-}" ]; then
  die "запусти этот скрипт в Termux"
fi

command -v tmux >/dev/null 2>&1 || die "нет tmux. Запусти phone-setup.sh или: pkg install -y tmux"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
[ -f "$REPO_DIR/manage.py" ] || die "не найден manage.py в $REPO_DIR"

TERMUX_HOME="${HOME%/}"
REPO_DIR="${REPO_DIR%/}"
case "$REPO_DIR" in
  "$TERMUX_HOME") CONTAINER_REPO="/root" ;;
  "$TERMUX_HOME"/*) CONTAINER_REPO="/root/${REPO_DIR#"$TERMUX_HOME"/}" ;;
  *) die "репозиторий должен находиться внутри $TERMUX_HOME" ;;
esac

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock || true
fi

quoted_repo="$(printf '%q' "$CONTAINER_REPO")"
WEB_SESSION="${CONSTANTA_WEB_SESSION:-constanta-web}"
TUNNEL_SESSION="${CONSTANTA_TUNNEL_SESSION:-constanta-tunnel}"

start_session() {
  local name="$1"
  local command="$2"

  if tmux has-session -t "$name" 2>/dev/null; then
    printf '==> Сессия %s уже запущена\n' "$name"
    return 0
  fi

  tmux new-session -d -s "$name" -c "$REPO_DIR" "$command"
  printf '==> Запущена сессия %s\n' "$name"
}

start_session "$WEB_SESSION" \
  "proot-distro login ubuntu --shared-home --work-dir $quoted_repo -- /bin/bash deploy/phone/phone-server-ubuntu.sh"

TOKEN_FILE="$HOME/.constanta-tunnel.env"
if [ ! -s "$TOKEN_FILE" ]; then
  if [ -r /dev/tty ]; then
    printf 'Cloudflare Tunnel token (Enter — не запускать туннель): ' > /dev/tty
    IFS= read -rs tunnel_token < /dev/tty || tunnel_token=""
    printf '\n' > /dev/tty
    if [ -n "$tunnel_token" ]; then
      umask 077
      printf 'TUNNEL_TOKEN=%s\n' "$tunnel_token" > "$TOKEN_FILE"
      chmod 600 "$TOKEN_FILE"
    fi
  fi
fi

if [ -s "$TOKEN_FILE" ]; then
  if ! tmux has-session -t "$TUNNEL_SESSION" 2>/dev/null && command -v pkill >/dev/null 2>&1; then
    pkill -f 'cloudflared tunnel' 2>/dev/null || true
    sleep 0.2
  fi
  start_session "$TUNNEL_SESSION" \
    "proot-distro login ubuntu --shared-home --work-dir $quoted_repo -- /bin/bash deploy/phone/phone-tunnel-ubuntu.sh"
else
  printf '==> Токен не сохранён, туннель не запущен\n'
fi

printf '\nПроверка:\n'
printf '  curl -I http://127.0.0.1:8000/auth/\n'
printf 'Консоль сессий:\n'
printf '  tmux attach -t %s\n' "$WEB_SESSION"
printf '  tmux attach -t %s\n' "$TUNNEL_SESSION"
printf 'Остановить всё:\n'
printf '  tmux kill-session -t %s\n' "$WEB_SESSION"
printf '  tmux kill-session -t %s\n' "$TUNNEL_SESSION"
