# Детекция животных YOLO (с 2026-12-14)

Код: `animal_detector.py` (onnxruntime + OpenCV, без PyTorch; понимает raw-выход YOLO (1,84,N) и end2end (1,K,6)),
`animal_alerts.py` (`AnimalFrameMonitor`: подтверждение 2 из 3 проверок, пауза по классу, `StaticObjectFilter`
гасит «вечные» детекции на одном месте, `MotionGate` не запускает сеть на статичной сцене). Тревоги идут в ту же
`RateLimitedTelegramQueue`, что и жёлтая рамка (`start_alerts()` в server.py). Переменные `ANIMAL_*`, выключено по умолчанию.
Модель — `models/animals.onnx` (в git не хранится, экспорт `experiments/export_animal_model.py`, вход фиксированный 384x640:
половина кадра 2304x1296 вписывается почти без полей). Кадр — две камеры друг над другом, детекция по половинам.

Замеры на Mac mini M4 (2026-12-14): onnxruntime CPU, 1 поток — nano 384x640 ~17 мс на половину (~3.5% ядра при проверке
раз в секунду); small ~42 мс; больше потоков почти не ускоряет. PyTorch MPS: nano 9 мс, x@1280 260 мс. Сверка
ONNX-детектора с ultralytics — совпадение 100%.

В том же коммите-серии: полноразмерный JPEG больше не кодируется на каждый RTSP-кадр (`state.set_frame(None, bgr)`),
его лениво кодирует `CameraState.get_frame()` для /snapshot и Telegram — до этого контейнер тратил ~59% ядра.

SD-карта камеры (X6E-WEQ, ~113 ГБ, ~8.5 суток): пишет непрерывно файлами по 5 мин, H.265 2304x2592 12.5 fps,
опорный кадр раз в ~3 с, ~13 ГБ/сутки. Список/скачивание по DVRIP: `experiments/dvrip_storage_probe.py`,
`experiments/dvrip_download_day.py` (OPFileQuery 1440, OPPlayBack Claim 1424 + DownloadStart 1420, куски до заголовка
с длиной 0; keep-alive таймер python-dvr надо отменять — он пишет в тот же сокет). Скорость: 1 сессия 0.54 МБ/с,
3 сессии ~1 МБ/с суммарно; параллельное скачивание провоцирует обрывы живого RTSP, сутки качаются 4–5 ч.
Файлы читаются `ffmpeg -f hevc` (свой заголовок Xiongmai ffmpeg пропускает).

Ночью ИК-подсветка: снежинки/насекомые у объектива дают яркие пятна, которые nano-модели называют bird/cat.

Связано: [[project_overview]], [[docker_deployment]].
