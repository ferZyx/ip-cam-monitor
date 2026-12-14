# Детекция животных YOLO (с 2026-12-15 в проде на Mac mini)

Схема: контейнер (server.py → `AnimalFrameMonitor`) раз в секунду берёт последний кадр; `MotionGate` (порог 0.001,
контрольная проверка раз в 15 с) пропускает ~80–90% проверок; кадр уменьшается до 1280 px и JPEG-ом уходит в нативный
`detector_service.py` (`ANIMAL_DETECTOR_URL=http://host.docker.internal:5051/detect`, `RemoteDetector`).
Сервис держит yolo26x 736x1280 fp16 в CoreML на Neural Engine: ~65 мс на половину кадра, ~7 мс CPU.
Подтверждение: животное в 2 из 3 проверок рядом с тем же местом (`boxes_near`), класс не важен (модель путает
кошку/собаку, подпись — голосование по уверенности), общая пауза 120 с, `StaticObjectFilter` гасит неподвижное >300 с.
Тревога — фото с рамками в ту же `RateLimitedTelegramQueue`, что у жёлтой рамки. Порог уверенности 0.25.

Развёртывание: `deploy/macos/install_detector_service.sh` копирует код, модель и venv в
`~/Library/Application Support/ip-cam-detector` и ставит launchd-агент `com.ipcammonitor.detector`
(лог `~/Library/Logs/ip-cam-detector.log`). Из ~/Documents launchd-процесс без разрешения macOS читать не может —
молча висит на старте (0% CPU, порт не открыт), поэтому рабочая копия вне репо; после правок сервиса/модели — перезапуск
скрипта. Контейнер достаёт до сервиса, слушающего 127.0.0.1 хоста, через host.docker.internal (проверено).
Модели в git не хранятся: `models/animals_hq.mlpackage` (CoreML, экспорт только в venv с torch 2.5 — новее coremltools
падает на `int` op), `models/animals.onnx` (yolo26n 384x640, запасной CPU-путь без ANIMAL_DETECTOR_URL).
Бэкап .env до включения: `experiments/output/.env.backup-before-animals`.

Почему не лёгкая модель (суточная запись 13–14.12, снег, ИК ночью): nano/small 640 не видят ночную кошку ~40x55 px
и называют снежинки в ИК-подсветке птицами, камни дорожки/шину — bird/bear. Ни средние (m/l) модели, ни вырезки вокруг
кошки не помогли — видит только yolo26x на 1280. Прод-модель на 14.6 ч (1 кадр/с): все 7 появлений (кошки днём/ночью,
собака) пойманы, 0 ложных; все ложняки (снег, шина, люди как bear/dog) — одиночные кадры, их режет подтверждение по месту.
ONNX Runtime CoreML EP с MLComputeUnits=CPUAndNeuralEngine для yolo26x медленный (фолбэк на CPU), нужен нативный .mlpackage.

Замеры: полноразмерный JPEG q92 на каждый RTSP-кадр стоил 21 мс/кадр (~15% ядра) — теперь кодируется лениво
(`CameraState.get_frame()`). onnxruntime CPU 1 поток: nano 384x640 ~17 мс на половину.

SD-карта камеры (X6E-WEQ, ~113 ГБ, ~8.5 суток): непрерывная запись файлами по 5 мин, H.265 2304x2592 12.5 fps,
опорный кадр раз в ~3 с, ~13 ГБ/сутки (днём файлы ~70–90 МБ, ночью ~30–40). Скачивание по DVRIP:
`experiments/dvrip_download_day.py` (OPFileQuery 1440, OPPlayBack Claim 1424 + DownloadStart 1420, куски до заголовка
с длиной 0; keep-alive таймер python-dvr отменять). 1 сессия 0.54 МБ/с, 2–3 сессии ~1 МБ/с; скачивание провоцирует
обрывы живого RTSP и само рвётся при сбоях Wi-Fi камеры (есть переподключение). Читать: `ffmpeg -f hevc`.
Анализ: `experiments/hq_dense_scan.py` (прод-модель 1 кадр/с), `experiments/yolo_day_analyze.py events|eval`.

Связано: [[project_overview]], [[docker_deployment]].
