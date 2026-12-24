#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail

die() {
  printf 'Ошибка: %s\n' "$*" >&2
  exit 1
}

if ! command -v pkg >/dev/null 2>&1 || [ -z "${PREFIX:-}" ]; then
  die "запусти этот скрипт в Termux, а не внутри Ubuntu/proot"
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
[ -f "$REPO_DIR/manage.py" ] || die "не найден manage.py в $REPO_DIR"

TERMUX_HOME="${HOME%/}"
REPO_DIR="${REPO_DIR%/}"
case "$REPO_DIR" in
  "$TERMUX_HOME") CONTAINER_REPO="/root" ;;
  "$TERMUX_HOME"/*) CONTAINER_REPO="/root/${REPO_DIR#"$TERMUX_HOME"/}" ;;
  *) die "репозиторий должен находиться внутри $TERMUX_HOME" ;;
esac

printf '==> Архитектура: %s\n' "$(uname -m)"
printf '==> Termux-пакеты\n'
pkg update -y
pkg install -y proot-distro git curl tmux

container_installed() {
  if command -v proot-distro >/dev/null 2>&1; then
    proot-distro list -q 2>/dev/null | grep -qx 'ubuntu' && return 0
  fi
  [ -d "${PREFIX}/var/lib/proot-distro/containers/ubuntu/rootfs" ] && return 0
  [ -d "${PREFIX}/var/lib/proot-distro/installed-rootfs/ubuntu" ] && return 0
  return 1
}

if container_installed; then
  printf '==> Ubuntu уже установлен\n'
else
  printf '==> Устанавливаю Ubuntu (скачивание может занять время)\n'
  proot-distro install ubuntu
fi

printf '==> Настраиваю окружение внутри Ubuntu\n'
proot-distro login ubuntu \
  --shared-home \
  --work-dir "$CONTAINER_REPO" \
  -- /bin/bash deploy/phone/phone-setup-ubuntu.sh "${CONSTANTA_DOMAIN:-constanta.dpdns.org}"

printf '\nГотово. Запуск:\n'
printf '  termux-wake-lock\n'
printf '  bash %q\n' "$REPO_DIR/deploy/phone/phone-start.sh"
