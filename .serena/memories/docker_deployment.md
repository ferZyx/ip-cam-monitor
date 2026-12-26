# Деплой на Mac mini

## Сейчас: служба macOS, без Docker (с 2026-12-26)

- Сервер — launchd-агент `com.ipcammonitor.server`, порт 5050. Установка и обновление:
  `deploy/macos/install_server_service.sh` (`--no-start` — только подготовить файлы).
- Копия кода, `.env` и модели — `~/Library/Application Support/ip-cam-server`; после правок скрипт запускать снова.
- `ANIMAL_DETECTOR_URL=http://127.0.0.1:5051/detect` задаёт plist, он важнее `.env` (там адрес для контейнера).
- Причина: виртуалка Docker Desktop держала ~4 ГБ ради одного контейнера; сервер занимал ~0,65 ГБ.
- Память: декодер ограничен одним потоком (`RTSP_DECODE_THREADS`, `build_capture_params` в `server.py`). Через
  `OPENCV_FFMPEG_CAPTURE_OPTIONS` (`threads;1`) ограничение не действует, нужен именно `CAP_PROP_N_THREADS`.
- Лог: `~/Library/Logs/ip-cam-server.log`.
- Откат: `launchctl bootout gui/$(id -u)/com.ipcammonitor.server`, открыть Docker Desktop, `docker start ip-cam-monitor`.
  Одновременно не запускать: порт один, тревоги задвоятся.

Ниже — описание Docker-варианта, он остался запасным.

# Docker-деплой (с 2026-11-21)

Схема: сервер работает в Docker на Mac mini (M4, Docker Desktop, linux/arm64),
ноутбук Lenovo с Windows (SSH-профиль lenovo-laptop, репо в `C:/Users/Admin/Desktop/ip-cam-monitor`;
2026-11-21 его `.env` совпадал с `.env` на Mac mini) — только экран: `open_viewer.bat` показывает поток в mpv (подробности ниже).
Раньше всё шло на ноутбуке через `start.bat`, и он грелся.

Автозапуск на Lenovo (с 2026-11-21): `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\camera_viewer.bat`
→ свёрнутый `cmd` с `...\Desktop\ip-cam-monitor\open_viewer.bat`. Старый ярлык на `start.bat` (локальный сервер + браузер)
лежит в `C:\Users\Admin\startup_backup\` (`start - Ярлык.lnk`); вернуть его обратно — значит вернуть локальный режим.
Через SSH кириллица в именах файлов не читается, используй короткие имена (`dir /x`).

`open_viewer.bat`: адрес — сначала mDNS `http://Mac-mini-Vladislav.local:5050` (LAN напрямую, роутер не настраиваем;
Tailscale на Windows тратил ~16% ядра на шифрование потока), запасной — `http://mac-mini.tail8eadef.ts.net:5050`.
Плеер — mpv (`C:\Users\Admin\tools\mpv\mpv.exe`, сборка shinchiro 20261111, v0.42.0) fullscreen, `--demuxer-lavf-format=mpjpeg --untimed`,
`/stream?size=1920x1080` (VIEWER_SIZE) — сервер растягивает кадр ровно под экран Lenovo (раньше Edge делал `object-fit: fill`), `--keepaspect=no`;
перезапуск в цикле; без mpv открывается Edge kiosk через `open_browser.ps1`. `VIEWER_DRY_RUN=1` — проверка без запуска.
На Lenovo нет winget, а Windows `tar` не распаковывает 7z (нет LZMA): архив распаковывался на Mac, переупаковывался в zip и
копировался `scp lenovo:` (на Mac есть `Host lenovo` в ~/.ssh/config).

Облегчение Windows на Lenovo (2026-11-21): отключены WSearch, SysMain, DiagTrack, Spooler, CDPSvc, OneSyncSvc;
убран автозапуск OneDrive; политики Edge StartupBoost/BackgroundMode=0, DeliveryOptimization без P2P, Cortana/Bing off,
активные часы Windows Update 06–23, VisualFX «быстродействие». Откат: `C:\Users\Admin\startup_backup\restore_tweaks.bat`
(+ `hkcu_run_backup.reg`). Предел заряда батареи не выставлен: нет Lenovo Vantage/драйвера питания. AutoAdminLogon=0.
Chrome Remote Desktop (`remoting_network`) при активной сессии ест ~половину ядра.

Файлы:
- `Dockerfile` — python:3.12-slim, `requirements-docker.txt` (opencv-python-headless), non-root user,
  HEALTHCHECK по `/status`; build-arg `INSTALL_FFMPEG=1` нужен только для REMOTE_PUSH.
- `docker-compose.yml` — `env_file: .env`, порт 5050:5050, `restart: unless-stopped`, ротация логов 3×10m,
  `CAMERA_SCAN_SUBNET` (по умолчанию 192.168.100) и `TZ` (по умолчанию Asia/Almaty).
- `.dockerignore` — исключает .env, .venv, медиа, experiments, .bat/.ps1.

Нюансы:
- Внутри контейнера `get_local_ip()` возвращает IP сети Docker, поэтому подсеть для поиска камеры
  задаётся через `CAMERA_SCAN_SUBNET` (`resolve_scan_subnet()` в server.py, тест `test_camera_scan_subnet.py`).
- Аппаратного декодирования Apple (VideoToolbox) в Docker нет, всё идёт на CPU.
- `TZ` в `.env.example` закомментирован: на Windows значение `Asia/Almaty` сбивает локальное время.
- Камера отдаёт оба RTSP-потока в HEVC (H.265), 25 fps заявлено: main 2304x2592, sub 640x720.
  Реально (замер 2026-11-28 прямым чтением из контейнера): main ~7 fps, sub ~9.6 fps — потолок задаёт камера.
  `MAX_FPS` в server.py поднят с 7 до 15: при 7 неравномерные кадры отбрасывались и в браузер шло ~5 fps,
  теперь ~6–7. Больше FPS — только через настройки самой камеры (веб-интерфейс / CMS).
- Замер 2026-11-28 (2 мин): узкое место — камера/сеть, не софт. CPU контейнера ~85% из 400%,
  обработка кадра ~10 мс на каждый выход (полный JPEG, браузер, Lenovo). Паузы в потоке совпадают со
  всплесками ping до камеры (до 660 мс); прямое чтение RTSP даёт кадры пачками с паузами до 2.4 с.
  Бывают полные обрывы (камера молчит 15+ с) → переподключение. `RTSP_NO_FRAME_TIMEOUT_SEC`
  по умолчанию снижен с 15 до 5 (на Mac mini значение задаётся в `.env`).
- Таймауты OpenCV FFmpeg (`CAP_PROP_OPEN/READ_TIMEOUT_MSEC`) действуют только если переданы в конструктор
  `cv2.VideoCapture(url, CAP_FFMPEG, params)` — `cap.set()` после открытия игнорируется, а `stimeout` в
  `OPENCV_FFMPEG_CAPTURE_OPTIONS` новые FFmpeg не знают. Из-за этого при обрыве камеры `read()` висел 30 с
  (лог `Stream timeout triggered after 30000 ms`) и картинки не было больше минуты. Теперь
  `build_capture_params()` в server.py: таймаут чтения = `RTSP_NO_FRAME_TIMEOUT_SEC` (проверено на
  фейковом зависшем потоке — 5.0 с). `cap.get()` для этих свойств возвращает -1, проверять только поведением.
  WebRTC/HLS H.265 в браузерах поддерживается ненадёжно, для видео в браузер нужен транскод в H.264.
- До 2026-11-21 MJPEG `/stream` шёл в полном разрешении main с JPEG q92: ~2.1 МБ на кадр, ~70–100 Мбит/с,
  из-за этого грелся ноутбук. Теперь сервер сам обрезает и уменьшает кадр для `/stream`
  (`build_stream_jpeg()`, кэш по кадру `CameraState.get_stream_jpeg()`, переменные
  `STREAM_MAX_WIDTH`/`STREAM_MAX_HEIGHT`/`STREAM_JPEG_QUALITY`, по умолчанию 1920x1080 q80).
  `/snapshot` и Telegram берут полноразмерный кадр. Если этого не хватит, следующий шаг —
  H.264 через MediaMTX/WebRTC с транскодом HEVC→H.264.
- Замер CPU 2026-12-15 (по потокам процесса, контейнер ~60–65% из 400%, Docker VM ~90%): ~30% — отдача
  `/stream` (resize кадра 2304x2592 через INTER_AREA занимал пул потоков OpenCV), ~22% — программное
  декодирование HEVC main (потоки `av:hevc:*`), детекторы ~3–4%. Остальное у VM — накладные расходы
  виртуалки и её сети. Теперь `build_stream_jpeg()` уменьшает через `STREAM_RESIZE_INTERPOLATION =
  INTER_LINEAR`: 0.8 мс против 7.7 мс на кадр, PSNR к INTER_AREA ~47 дБ (на глаз не отличить). После пересборки CPU контейнера 65.6% → ~42%
  (1 клиент, ~7 fps): пул потоков OpenCV под resize больше не нагружен.
  Следующий шаг при необходимости — нативный запуск сервера (launchd) с аппаратным декодом VideoToolbox.
  Нагрев Mac 2026-12-15 до 80–90 °C был в основном не из-за проекта: зависший `StorageManagementService`
  (раздел «Хранилище» в настройках) и сборки/тесты параллельных агентов.
- Сеть на 2026-11-21: Mac mini 192.168.100.13, камера 192.168.100.9.

Нативный сервис детекции животных на Neural Engine (launchd-агент рядом с контейнером): [[animal_detection]].

Обзор проекта: [[project_overview]].
