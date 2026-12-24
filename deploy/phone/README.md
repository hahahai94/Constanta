# Constanta на старом Android-телефоне

Скрипты для запуска Constanta на Android через Termux + `proot-distro` Ubuntu.
Рассчитаны на ARM64-устройства вроде Huawei nova 11i, но подойдут и другим.

## Что нужно один раз

1. Установить **Termux** из F-Droid или GitHub Releases, не из Play Market.
2. При желании автозапуска — установить **Termux:Boot** оттуда же.
3. На Huawei/EMUI:
   - `Батарея → Запуск приложений → Termux → Управлять вручную`;
   - включить автозапуск, вторичный запуск и работу в фоне;
   - поставить оптимизацию батареи «без ограничений»;
   - закрепить Termux в списке недавних приложений.
4. Освободить 3–4 ГБ на телефоне и держать его на зарядке.

## Первая установка

В Termux:

```bash
pkg install -y git
git clone https://github.com/hahahai94/Constanta.git
cd Constanta
bash deploy/phone/phone-setup.sh
```

Скрипт сам:

- поставит `proot-distro`, Ubuntu, `uv` и Python 3.14;
- установит зависимости проекта и `cloudflared`;
- создаст `.env` для `https://constanta.dpdns.org` со случайным `SECRET_KEY`;
- применит миграции и соберёт статику.

Если домен другой:

```bash
CONSTANTA_DOMAIN=example.org bash deploy/phone/phone-setup.sh
```

Повторный запуск безопасен: существующий `.env` не перезаписывается.

### Перенос текущих данных

Чтобы начать не с пустой базы, скопируй с ПК в корень репозитория на телефоне:

- `db.sqlite3`
- папку `media/`

После копирования ещё раз запусти `phone-setup.sh` — он применит миграции к перенесённой базе.

## Запуск

```bash
cd ~/Constanta
bash deploy/phone/phone-start.sh
```

При первом запуске скрипт спросит токен Cloudflare Tunnel и сохранит его в
`~/.constanta-tunnel.env` с правами `600`. Если токен уже есть в текущей
установке на ПК, используется он же.

Запускаются две tmux-сессии:

- `constanta-web` — Django/Daphne на `127.0.0.1:8000`;
- `constanta-tunnel` — `cloudflared` с тем же доменом.

Проверка:

```bash
curl -I http://127.0.0.1:8000/auth/
tmux attach -t constanta-web
tmux attach -t constanta-tunnel
```

Выйти из tmux без остановки: `Ctrl+B`, затем `D`.

Туннель запускается по HTTP/2 (`--protocol http2`): в мобильном proot QUIC-соединение
постоянно отваливалось с `timeout: no recent network activity`, из-за чего сайт отдавал 502/1033.
Перед запуском туннеля скрипт проверяет DNS для `*.argotunnel.com` и при необходимости
переписывает `/etc/resolv.conf` в Ubuntu на `1.1.1.1`/`1.0.0.1` и DNS роутера (в proot часто
прописан недоступный `8.8.8.8`).

Остановить:

```bash
tmux kill-session -t constanta-web
tmux kill-session -t constanta-tunnel
```

## Автозапуск после перезагрузки

После установки Termux:Boot создай файл:

```bash
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/constanta.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
bash "$HOME/Constanta/deploy/phone/phone-start.sh" >> "$HOME/constanta-start.log" 2>&1
EOF
chmod +x ~/.termux/boot/constanta.sh
```

Если репозиторий лежит не в `~/Constanta`, поправь путь. Termux и Termux:Boot
должны быть без ограничений батареи и с разрешённым автозапуском.

## Важно при переезде с ПК

Домен и туннель те же, поэтому на ПК нужно остановить `runserver`/`daphne` и
`cloudflared`: иначе запросы будут попадать то на ПК, то на телефон, а базы
разойдутся.

## Файлы

- `phone-setup.sh` — установка из Termux.
- `phone-setup-ubuntu.sh` — настройка внутри Ubuntu.
- `phone-start.sh` — запуск web-сервера и туннеля в tmux.
- `phone-server-ubuntu.sh` — запуск Daphne внутри Ubuntu.
- `phone-tunnel-ubuntu.sh` — запуск `cloudflared` внутри Ubuntu.

`.env` и `~/.constanta-tunnel.env` в git не попадают.
