# Stream Viewer

Локальный веб-сервер для просмотра камеры Xiongmai (RTSP) в браузере.

## Быстрый старт (Windows)

1) Установи Python 3.10+

2) В папке `stream_viewer/`:

```bat
py -m pip install -r requirements.txt
```

3) Скопируй `.env.example` -> `.env` и заполни параметры.

4) Запуск:

```bat
start.bat
```

Открой:

- `http://localhost:5050`

## Запуск службой macOS (Mac mini как сервер, без Docker)

Сервер работает launchd-агентом `com.ipcammonitor.server`: стартует при входе в систему
и перезапускается при падении. Docker Desktop не нужен, это экономит около 4 ГБ памяти.

```bash
deploy/macos/install_server_service.sh
```

- Код, `.env` и модель копируются в `~/Library/Application Support/ip-cam-server`: службам macOS закрыт
  доступ к `~/Documents`. После правок кода или `.env` запусти скрипт снова.
- Порт 5050 должен быть свободен: контейнер сначала останови (`docker stop ip-cam-monitor`).
  Вместе они работать не должны, иначе тревоги в Telegram задвоятся.
- Адрес детектора (`ANIMAL_DETECTOR_URL`) служба задаёт сама, значение из `.env` для неё не действует.
- Лог: `~/Library/Logs/ip-cam-server.log`.
- Перезапуск: `launchctl kickstart -k gui/$(id -u)/com.ipcammonitor.server`.
- Остановка: `launchctl bootout gui/$(id -u)/com.ipcammonitor.server`.

## Запуск в Docker (Mac mini как сервер)

Вся тяжёлая работа (RTSP-декодирование, JPEG, детектор, Telegram) идёт в контейнере
на Mac mini, а остальные устройства в сети только открывают страницу в браузере.

1) Установи Docker Desktop и включи в настройках *Start Docker Desktop when you sign in*.
   В macOS отключи сон (Настройки → Аккумулятор/Энергия → не переходить в режим сна).

2) Заполни `.env` (как для локального запуска). Для Docker важно:
   - `CAMERA_SCAN_SUBNET` — подсеть домашней сети (по умолчанию в compose `192.168.100`),
     иначе поиск камеры при смене её IP пойдёт по внутренней сети Docker;
   - `TZ` — часовой пояс для логов (по умолчанию `Asia/Almaty`);
   - `INSTALL_FFMPEG=1` — только если нужен `REMOTE_PUSH_URL`.

3) Сборка и запуск:

```bash
docker compose up -d --build
```

4) Открыть с любого устройства в сети: `http://<IP Mac mini>:5050`
   (на Mac mini: `ipconfig getifaddr en0`). IP Mac mini лучше закрепить в роутере.

Полезное:

```bash
docker compose logs -f
docker compose ps
docker compose down
```

- Контейнер перезапускается сам (`restart: unless-stopped`), логи ротируются (3×10 МБ).
- В образ попадают только runtime-файлы; `.env` подключается через `env_file` и в образ не копируется.
- Используется `opencv-python-headless` (`requirements-docker.txt`). Аппаратного
  декодирования Apple в Docker нет, декодирование идёт на CPU, для одной камеры это немного.

### Ноутбук как экран (Windows)

Python на ноутбуке не нужен. Нужны `open_viewer.bat`, `open_browser.ps1` и (рекомендуется) [mpv](https://mpv.io/installation/)
— распакуй сборку в `C:\Users\Admin\tools\mpv` или задай путь в `MPV_EXE`.

```bat
open_viewer.bat
open_viewer.bat http://192.168.100.13:5050
```

Как работает:

- Адрес сервера: сначала `http://Mac-mini-Vladislav.local:5050` (mDNS, прямой путь по локальной сети,
  без настройки роутера), если не ответил — `http://mac-mini.tail8eadef.ts.net:5050` (Tailscale).
- Плеер: mpv на весь экран показывает `/stream?cam=full&size=1920x1080` (режим меняется через `VIEWER_CAM=top|bottom`).
  Сервер сам растягивает кадр ровно под экран (`VIEWER_SIZE`, по умолчанию `1920x1080`; `0` — сохранять пропорции).
  Это один процесс на ~100 МБ вместо ~700 МБ у Edge. При обрыве mpv закрывается, и скрипт переподключается.
- Если mpv нет — открывается Edge/Chrome в kiosk-режиме, как раньше.
- `VIEWER_DRY_RUN=1` — только показать выбранный адрес и плеер (удобно проверять по SSH).

Для автозапуска положи в автозагрузку Windows (`shell:startup`) батник
`start "" /min cmd /c ""C:\путь\к\open_viewer.bat""` вместо ярлыка на `start.bat`.

## Переменные окружения

Смотри `stream_viewer/.env.example`.

Минимум:

- `CAMERA_IP`
- `CAMERA_USER`
- `CAMERA_PASS`

Поиск камеры:

- `CAMERA_SCAN_SUBNET` (пусто по умолчанию: подсеть берётся из IP машины; в Docker задавай явно, например `192.168.100`)

MJPEG-поток для браузера:

- `STREAM_MAX_WIDTH` / `STREAM_MAX_HEIGHT` (`1920` / `1080` по умолчанию) — сервер обрезает и уменьшает кадр
  в эту рамку с сохранением пропорций, браузер получает готовую картинку под экран. `0` — без ограничения.
- `STREAM_JPEG_QUALITY` (`80` по умолчанию) — качество JPEG в `/stream`.
- Query-параметр `/stream?size=WxH` — растянуть кадр ровно до WxH без сохранения пропорций
  (для плеера на мониторе, чтобы клиент ничего не масштабировал). Пределы 16..4096 по стороне.
- `/snapshot` и фото в Telegram по-прежнему в полном разрешении камеры.

Стабильность RTSP:

- `RTSP_NO_FRAME_TIMEOUT_SEC` (`5` по умолчанию) — сколько секунд без кадров ждать до переподключения.
- `RTSP_DECODE_THREADS` (`1` по умолчанию) — потоков декодера видео. Каждый лишний держит свои кадры в памяти:
  без ограничения сервер занимал 580 МБ, с одним потоком 161 МБ при той же частоте кадров (замер на Mac mini M4).
- `RTSP_MAIN_RETRY_SEC` (`60` по умолчанию) — если main-поток разово не открылся и сервер ушёл на RTSP sub
  или DVRIP snapshot (оба 640x720), он раз в столько секунд пробует main в фоне и переключается
  на него без пропадания картинки. `0` — не пробовать.

Telegram (опционально):

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

Yellow-box Telegram alerts (опционально):

- `YELLOW_BOX_ALERT_ENABLED` (`0` по умолчанию, поставь `1` для включения)
- `YELLOW_BOX_CHECK_INTERVAL_SEC` (`1` по умолчанию, как часто проверять последний кадр)
- `YELLOW_BOX_ALERT_MIN_INTERVAL_SEC` (`3` по умолчанию, минимальная пауза между постановкой тревог в очередь)
- `YELLOW_BOX_MIN_CONFIDENCE` (`0.5` по умолчанию)
- `YELLOW_BOX_DETECTION_MAX_WIDTH` (`640` по умолчанию, уменьшение кадра перед детекцией для экономии CPU)
- `YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE` (`20` по умолчанию, лимит отправки Telegram; общий для жёлтой рамки и животных)
- `YELLOW_BOX_TELEGRAM_QUEUE_SIZE` (`20` по умолчанию, bounded-очередь без Redis)

Детекция животных YOLO (опционально, тревоги в ту же Telegram-очередь):

- `ANIMAL_ALERT_ENABLED` (`0` по умолчанию) — включить детекцию.
- `ANIMAL_MODEL_PATH` (`models/animals.onnx`) — ONNX-модель YOLO, экспорт см. `models/README.md`.
- `ANIMAL_DETECTOR_URL` (пусто) — адрес нативного сервиса детекции, например `http://host.docker.internal:5051/detect`;
  пусто — лёгкая ONNX-модель на CPU в контейнере (заметно хуже ночью, см. ниже).
- `ANIMAL_CLASSES` (пусто = `bird,cat,dog,horse,sheep,cow,bear`) — классы COCO через запятую; `person` тоже можно.
- `ANIMAL_MIN_CONFIDENCE` (`0.25`) — порог уверенности находки, запускающей тревогу (подобран по суточной записи)
- `ANIMAL_SUPPORT_CONFIDENCE` (`0.1`) — более слабые находки рядом только подтверждают тревогу (гистерезис); `ANIMAL_CLASS_MIN_CONFIDENCE` — свои пороги, например `bird:0.35`.
- `PERSON_ALERT_REGIONS` (пусто) — искать людей той же моделью в областях кадра через запятую: `top`, `bottom`.
  На нижней камере людей обводит жёлтой рамкой сама камера, поэтому обычно `top`. У людей своё подтверждение и
  своя пауза, тревога «🚶 Обнаружено: человек». Модель видит и прохожих за забором, если они попадают в кадр.
- `PERSON_MIN_CONFIDENCE` (`0.4`), `PERSON_CONFIRM_HITS` / `PERSON_CONFIRM_WINDOW` (`3` / `3`), `PERSON_MIN_HEIGHT` (`0.05` высоты
  кадра одной камеры) — люди подтверждаются строже животных: полосы метели и вороны похожи на человека.
- `ANIMAL_REGIONS` (`halves`) — детектировать верхнюю и нижнюю камеры отдельно (`full` — кадр целиком, дешевле, но мелкие объекты хуже).
- `ANIMAL_CHECK_INTERVAL_SEC` (`1`) — как часто проверять последний кадр.
- `ANIMAL_CONFIRM_HITS` / `ANIMAL_CONFIRM_WINDOW` (`2` / `3`) — животное должно найтись в 2 из 3 последних проверок в том же месте
  (снежинки в ИК-подсветке каждый раз в новом месте и не подтверждаются; кошку/собаку модель путает, подпись выбирается голосованием).
- `ANIMAL_ALERT_MIN_INTERVAL_SEC` (`120`) — общая пауза между тревогами о животных.
- `ANIMAL_STATIC_AFTER_SEC` (`300`) — «животное», не сдвинувшееся столько секунд, считается предметом сцены и тревог не даёт; `0` — выключить.
- `ANIMAL_STATIC_MEMORY_SEC` (`86400`) — сколько помнить предмет сцены (шина, дрова), который модель видела на одном месте в 10 и
  более разных минутах; короткие визиты животных место не выключают. Память живёт до перезапуска сервера.
- `ANIMAL_MOTION_GATE` (`1`), `ANIMAL_MOTION_MIN_CHANGED` (`0.001`), `ANIMAL_MAX_IDLE_SEC` (`15`) — без движения в кадре сеть
  не запускается (контрольная проверка раз в `ANIMAL_MAX_IDLE_SEC`).
- `ANIMAL_THREADS` (`1`) — потоков onnxruntime; один поток не отнимает ядра у захвата видео.

Как это работает: фоновый поток берёт последний кадр из памяти, делит его на две камеры и прогоняет каждую
половину через YOLO (onnxruntime на CPU, без PyTorch, ~15–20 мс на половину для nano-модели). Подтверждённая
находка уходит в Telegram фото с рамками и подписью вида «🐾 Обнаружено: кошка». Медведи, коровы, лошади и овцы подписываются
просто «животное» (так модель называет собак и людей), а находка, совпавшая с жёлтой рамкой камеры или с только что виденным человеком, считается человеком
и отдельной тревоги не даёт. Счётчики работы — в `/status`
(`animal_detection`). Подбор модели и порогов по суточной записи камеры — скрипты `experiments/yolo_day_*.py`,
сравнение логики тревог на скачанных записях — `experiments/replay_alerts.py`.

### Точная детекция на Neural Engine (рекомендуется на Mac mini)

Docker на macOS не видит GPU и Neural Engine, поэтому точная модель (yolo26x, вход 1280) работает в отдельном
нативном процессе `detector_service.py`, а контейнер отправляет ему уменьшенный до 1280 px кадр.
Цена: ~65 мс Neural Engine на половину кадра и ~7 мс CPU; с детектором движения сеть запускается примерно
в 20% проверок.

Почему не лёгкая модель: на суточной записи камеры (снег, ночь, ИК-подсветка) nano/small-модели не увидели
кошку ночью (~40x55 px) и путали снежинки с птицами. Точная модель с порогом 0.25 и подтверждением 2 из 3
нашла все 7 появлений животных за 14.6 часа (кошки днём и ночью, собака) без единой ложной тревоги.

Установка на Mac mini:

```bash
# нужен python3.12 (Homebrew) и модель models/animals_hq.mlpackage — см. models/README.md
deploy/macos/install_detector_service.sh
curl http://127.0.0.1:5051/health
```

Скрипт копирует код сервиса, модель и окружение (`requirements-detector.txt`) в
`~/Library/Application Support/ip-cam-detector` и ставит launchd-агент `com.ipcammonitor.detector`
(автозапуск, перезапуск при падении). Из `~/Documents` launchd-процесс без отдельного разрешения macOS
читать не может и зависает на старте, поэтому рабочая копия лежит вне репозитория: после правок
`detector_service.py`/`animal_detector.py` или модели запусти скрипт ещё раз.

Затем в `.env`: `ANIMAL_ALERT_ENABLED=1`, `ANIMAL_DETECTOR_URL=http://host.docker.internal:5051/detect`,
и `docker compose up -d --build`. Лог сервиса: `~/Library/Logs/ip-cam-detector.log`.

Remote push (опционально, для просмотра вне дома):

- `REMOTE_PUSH_URL` (пример: `rtmp://SERVER_IP/live/cam1`)
- `REMOTE_PUSH_TRANSPORT` (`tcp` по умолчанию)
- `FFMPEG_BIN` (`ffmpeg` по умолчанию)
- `REMOTE_PUSH_LOG_TO_CONSOLE` (`1` по умолчанию, лог ffmpeg в консоль сервера)
- `REMOTE_PUSH_CODEC` (`libx264` рекомендуется для стабильности)
- `REMOTE_PUSH_PRESET` (`veryfast` по умолчанию)
- `REMOTE_PUSH_TUNE` (`zerolatency` по умолчанию)
- `REMOTE_PUSH_FPS` (`12` по умолчанию)
- `REMOTE_PUSH_SCALE_HEIGHT` (`720` по умолчанию)
- `REMOTE_PUSH_STREAM_INDEX` (`1` по умолчанию, sub-stream)

Если `REMOTE_PUSH_URL` задан, сервер поднимает фоновый `ffmpeg` и пушит RTSP камеры на внешний сервер.
Логи ffmpeg будут видны прямо в окне, где запущен `start.bat` / `py server.py`.

Если `YELLOW_BOX_ALERT_ENABLED=1`, сервер раз в секунду проверяет последний кадр из памяти через `yellow_box_detector.py` и при найденной жёлтой рамке ставит JPEG в локальную Telegram-очередь. Очередь отправляет не чаще `YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE`, поэтому capture loop и Flask не ждут Telegram API.

Детектор ищет только оверлей камеры: прямоугольник без наклона из четырёх сплошных ровных тонких линий чистого насыщенного жёлтого цвета (HSV H≈30, S≥140) с пустой серединой. Блёклые зелёно-жёлтые объекты сцены (стёкла на солнце, сухая трава), сплошные жёлтые пятна, рамки ниже 35 px (на кадре 640 px; освещённые солнцем доски), толстые обводки, кривые и наклонные контуры отбрасываются. Кадры шире 640 px внутри детектора уменьшаются до 640 px, координаты рамок возвращаются в исходном масштабе.

## Приватность

- Файл `stream_viewer/.env` игнорируется git.

## Experiments / Research

Все ресерч/экспериментальные скрипты храним в `stream_viewer/experiments/`.

- Выходные файлы складываем в `stream_viewer/experiments/output/` (игнорируется git).
- Скрипты в `stream_viewer/experiments/` должны читать настройки из `stream_viewer/.env`.

## Настройка внешнего сервера (без авторизации)

Пример с MediaMTX на Ubuntu (VPS):

1) Установить Docker.

2) Запустить MediaMTX с RTMP ingest и HLS playback:

```bash
docker run -d --name mediamtx --restart unless-stopped -p 1935:1935 -p 8888:8888 -p 8889:8889 bluenviron/mediamtx:latest
```

3) На Windows-машине (в `stream_viewer/.env`) указать:

```env
REMOTE_PUSH_URL=rtmp://YOUR_SERVER_IP/live/cam1
REMOTE_PUSH_TRANSPORT=tcp
```

4) Запустить `start.bat`.

5) Смотреть поток извне через HLS:

- `http://YOUR_SERVER_IP:8888/live/cam1/index.m3u8`

Примечания:
- Порт `1935` нужен для входящего RTMP с твоей Windows-машины.
- Порт `8888` нужен клиентам для HLS-плеера.
- Для браузеров обычно лучше использовать `https` + reverse proxy (на следующем шаге).
