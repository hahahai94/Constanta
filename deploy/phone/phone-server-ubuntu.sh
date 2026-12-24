#!/bin/bash
set -Eeuo pipefail

export PATH="$HOME/.local/bin:$PATH"

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_DIR"

if [ ! -x .venv/bin/python ]; then
  echo "Ошибка: окружение не готово. Запусти deploy/phone/phone-setup.sh из Termux." >&2
  exit 1
fi

exec uv run --no-sync daphne -b 127.0.0.1 -p 8000 Constanta.asgi:application
