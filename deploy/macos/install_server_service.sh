#!/bin/bash
# Устанавливает (или обновляет) сервер камеры как launchd-агент, без Docker.
#
# Код, модель, .env и окружение копируются в ~/Library/Application Support/ip-cam-server:
# процессы launchd без отдельного разрешения macOS не могут читать ~/Documents (там
# лежит репозиторий). После правок кода или .env скрипт нужно запустить снова.
#
# Использование:
#   install_server_service.sh             установить и запустить
#   install_server_service.sh --no-start  только подготовить файлы, службу не запускать
#
# Порт 5050 должен быть свободен: контейнер остановить заранее (docker stop ip-cam-monitor).
# Требования: python3.12 (Homebrew), .env и модель models/animals.onnx (см. models/README.md).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
APP_DIR="$HOME/Library/Application Support/ip-cam-server"
LABEL="com.ipcammonitor.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PYTHON="${PYTHON:-$(command -v python3.12 || true)}"

[ -n "$PYTHON" ] || { echo "Нужен python3.12 (brew install python@3.12)"; exit 1; }
[ -f "$REPO/.env" ] || { echo "Нет $REPO/.env (см. .env.example)"; exit 1; }
[ -f "$REPO/models/animals.onnx" ] || { echo "Нет модели models/animals.onnx (см. models/README.md)"; exit 1; }

mkdir -p "$APP_DIR/models" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
chmod 700 "$APP_DIR"

# Окружение создаётся один раз; зависимости те же, что в Docker-образе (OpenCV без GUI)
[ -x "$APP_DIR/venv/bin/python" ] || "$PYTHON" -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q -r "$REPO/requirements-docker.txt"

# Код сервера и запасная модель
for file in server.py stream_push.py telegram_sender.py yellow_box_alerts.py \
            yellow_box_detector.py animal_detector.py animal_alerts.py index.html; do
  cp "$REPO/$file" "$APP_DIR/"
done
cp "$REPO/models/animals.onnx" "$APP_DIR/models/"

# В .env пароль камеры и токен бота: копия доступна только владельцу
install -m 600 "$REPO/.env" "$APP_DIR/.env"

if [ "${1:-}" = "--no-start" ]; then
  echo "Файлы подготовлены в $APP_DIR, служба не запущена"
  exit 0
fi

# Снимаем прежнюю версию службы до проверки порта, иначе он занят ей самой
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for _ in $(seq 1 20); do
  lsof -nP -iTCP:5050 -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 0.5
done
if lsof -nP -iTCP:5050 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Порт 5050 занят. Если работает контейнер: docker stop ip-cam-monitor"
  exit 1
fi

sed -e "s#__APP__#$APP_DIR#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/macos/$LABEL.plist" > "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Установлено: $PLIST → $APP_DIR"
echo "Лог: $HOME/Library/Logs/ip-cam-server.log; проверка: curl http://127.0.0.1:5050/status"
