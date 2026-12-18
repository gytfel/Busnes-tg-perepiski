#!/usr/bin/env bash
#
# Установка бота Busnes-tg-perepiski на VPS (Debian/Ubuntu) как systemd-сервис.
# Запуск:  sudo bash install.sh
#
set -euo pipefail

SERVICE_NAME="busnes-tg-perepiski"
# Каталог проекта = каталог, где лежит этот скрипт.
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$PROJECT_DIR/.venv"
ENV_FILE="$PROJECT_DIR/.env"
PY="$VENV_DIR/bin/python"

# Пользователь, от имени которого будет работать сервис (не root).
if [ -n "${BOT_USER:-}" ]; then
    RUN_USER="$BOT_USER"
elif [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
    RUN_USER="$SUDO_USER"
else
    RUN_USER="archiver"
fi
id -u "$RUN_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$RUN_USER"

say() { printf '\n\033[1;32m==>\033[0m %s\n' "$1"; }
err() { printf '\n\033[1;31mОшибка:\033[0m %s\n' "$1" >&2; exit 1; }

# --- 0. Проверки ------------------------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    err "Запустите через sudo:  sudo bash install.sh"
fi
command -v apt-get >/dev/null 2>&1 || err "Скрипт рассчитан на Debian/Ubuntu (apt)."

# --- 1. Системные пакеты ----------------------------------------------------
say "Устанавливаю системные пакеты (python3, venv, pip, git)…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git >/dev/null

# --- 2. Виртуальное окружение и зависимости --------------------------------
say "Создаю виртуальное окружение и ставлю зависимости…"
if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
fi
"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet -r "$PROJECT_DIR/requirements.txt"

# --- 3. Файл .env -----------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
    say "Настройка .env"
    read -r -p "Введите BOT_TOKEN (от @BotFather): " BOT_TOKEN
    [[ "$BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{20,}$ ]] || err "Неверный формат BOT_TOKEN (ожидается ЧИСЛО:КЛЮЧ от @BotFather)."
    read -r -p "ARCHIVE_CHAT_ID (ID архив-канала, Enter чтобы пропустить): " ARCHIVE_CHAT_ID
    if [ -n "$ARCHIVE_CHAT_ID" ] && ! [[ "$ARCHIVE_CHAT_ID" =~ ^-?[0-9]+$ ]]; then
        err "ARCHIVE_CHAT_ID должен быть числом (например -1001234567890)."
    fi

    (
        umask 077
        {
            echo "BOT_TOKEN=$BOT_TOKEN"
            echo "DB_PATH=$PROJECT_DIR/messages.db"
            echo "NOTIFY_OWN_DELETIONS=true"
            [ -n "$ARCHIVE_CHAT_ID" ] && echo "ARCHIVE_CHAT_ID=$ARCHIVE_CHAT_ID"
        } > "$ENV_FILE"
    )
else
    say ".env уже существует — оставляю без изменений."
fi

chmod 600 "$ENV_FILE"
chown "$RUN_USER:$RUN_USER" "$ENV_FILE"

# Код и .venv доступны сервису только для чтения (владелец root, чтобы git pull под root работал без ошибок).
# Сам каталог проекта имеет групповую запись для временных файлов SQLite (-journal / VACUUM).
chown root:"$RUN_USER" "$PROJECT_DIR"
chmod 775 "$PROJECT_DIR"
chmod -R go-w "$PROJECT_DIR/app" "$VENV_DIR" 2>/dev/null || true
chgrp -R "$RUN_USER" "$PROJECT_DIR/app" "$VENV_DIR"
mkdir -p "$PROJECT_DIR/media"
chmod 700 "$PROJECT_DIR/media"
chown -R "$RUN_USER:$RUN_USER" "$PROJECT_DIR/media"
for db_file in "$PROJECT_DIR"/messages.db*; do
    [ -e "$db_file" ] || continue
    chmod 600 "$db_file"
    chown "$RUN_USER:$RUN_USER" "$db_file"
done

# --- 4. systemd-сервис ------------------------------------------------------
say "Создаю systemd-сервис /etc/systemd/system/$SERVICE_NAME.service"
cat > "/etc/systemd/system/$SERVICE_NAME.service" <<UNIT
[Unit]
Description=Busnes-tg-perepiski Telegram Business bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$PY -m app.bot
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
UNIT

# --- 5. Запуск --------------------------------------------------------------
say "Запускаю сервис…"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
systemctl restart "$SERVICE_NAME"

sleep 2
systemctl --no-pager --lines=10 status "$SERVICE_NAME" || true

cat <<DONE

✅ Установлено. Полезные команды:
   Логи:         journalctl -u $SERVICE_NAME -f
   Статус:       systemctl status $SERVICE_NAME
   Перезапуск:   systemctl restart $SERVICE_NAME
   Остановить:   systemctl stop $SERVICE_NAME

Дальше: в Telegram подключите бота в
Settings → Telegram Business → Chatbots → выберите «Все чаты».
DONE
