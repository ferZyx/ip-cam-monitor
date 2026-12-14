#!/bin/bash
# Устанавливает (или обновляет) нативный сервис детекции животных как launchd-агент.
#
# Код, модель и окружение копируются в ~/Library/Application Support/ip-cam-detector:
# процессы launchd без отдельного разрешения macOS не могут читать ~/Documents (там
# лежит репозиторий) и молча зависают на старте.
#
# Требования: python3.12 (Homebrew) и модель models/animals_hq.mlpackage (см. models/README.md).
# Повторный запуск обновляет код и модель и перезапускает агент.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
APP_DIR="$HOME/Library/Application Support/ip-cam-detector"
PLIST="$HOME/Library/LaunchAgents/com.ipcammonitor.detector.plist"
PYTHON="${PYTHON:-$(command -v python3.12 || true)}"
MODEL_SRC="$REPO/models/animals_hq.mlpackage"

[ -n "$PYTHON" ] || { echo "Нужен python3.12 (brew install python@3.12)"; exit 1; }
[ -e "$MODEL_SRC" ] || { echo "Нет модели $MODEL_SRC (см. models/README.md)"; exit 1; }

mkdir -p "$APP_DIR/models" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

# Окружение создаётся один раз; зависимости доустанавливаются при каждом обновлении
[ -x "$APP_DIR/venv/bin/python" ] || "$PYTHON" -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q -r "$REPO/requirements-detector.txt"

# Код сервиса и модель
cp "$REPO/detector_service.py" "$REPO/animal_detector.py" "$APP_DIR/"
rm -rf "$APP_DIR/models/animals_hq.mlpackage"
cp -R "$MODEL_SRC" "$APP_DIR/models/animals_hq.mlpackage"

sed -e "s#__APP__#$APP_DIR#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/macos/com.ipcammonitor.detector.plist" > "$PLIST"

# Перезагрузка агента, если он уже был установлен
launchctl bootout "gui/$(id -u)/com.ipcammonitor.detector" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Установлено: $PLIST → $APP_DIR"
echo "Лог: $HOME/Library/Logs/ip-cam-detector.log; проверка: curl http://127.0.0.1:5051/health"
