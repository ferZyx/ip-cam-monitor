#!/bin/bash
# Устанавливает (или переустанавливает) launchd-агент нативного сервиса детекции.
# Требования: .venv с зависимостями (pip install -r requirements.txt) и модель
# models/animals_hq.mlpackage (см. models/README.md).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.ipcammonitor.detector.plist"

# Проверки до установки: без модели или окружения агент будет бесконечно перезапускаться
[ -x "$REPO/.venv/bin/python" ] || { echo "Нет $REPO/.venv — создайте окружение"; exit 1; }
"$REPO/.venv/bin/python" -c "import coremltools, PIL, cv2, flask" || { echo "В .venv нет coremltools/Pillow/opencv/flask"; exit 1; }
[ -e "$REPO/${DETECTOR_MODEL_PATH:-models/animals_hq.mlpackage}" ] || { echo "Нет модели models/animals_hq.mlpackage"; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s#__REPO__#$REPO#g" -e "s#__HOME__#$HOME#g" "$REPO/deploy/macos/com.ipcammonitor.detector.plist" > "$PLIST"

# Перезагрузка агента, если он уже был установлен
launchctl bootout "gui/$(id -u)/com.ipcammonitor.detector" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Установлено: $PLIST"
echo "Лог: $HOME/Library/Logs/ip-cam-detector.log; проверка: curl http://127.0.0.1:5051/health"
