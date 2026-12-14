# ip-cam-monitor — обзор

Python-сервер для 24/7 просмотра IP-камеры Xiongmai в браузере плюс Telegram-тревоги.

- `server.py` — Flask на 0.0.0.0:5050: поиск камеры (DVRIP 34567), RTSP через OpenCV
  (сначала main 2304x2592 ~6.6fps, затем sub 640x720), fallback на DVRIP snapshot (640x720). В деградированном режиме (sub/DVRIP) `MainStreamUpgrader`
  раз в `RTSP_MAIN_RETRY_SEC` (60) фоново пробует main и переключается на него — раньше сервер
  после разового сбоя main оставался в 640x720 сутками. Раздача MJPEG `/stream`
  (`?cam=full|top|bottom` — обрезка кадра), `/snapshot`, `/status`.
- `yellow_box_detector.py` / `yellow_box_alerts.py` — детектор жёлтой рамки на последнем кадре +
  очередь Telegram с rate limit (`YELLOW_BOX_*`). Рамка = оверлей камеры вокруг человека:
  осевой прямоугольник, 4 сплошные тонкие линии (покрытие стороны ≥0.9), цвет H≈30 S≥140
  (стекло двери на солнце H≈38 S≈105 давало ложняки), фон по обе стороны линии (допускается
  2 «грязные» стороны из-за жёлтых пакетов/курток). Всё считается на 640 px (`WORKING_WIDTH`),
  крупные кадры даунскейлятся внутри детектора. Проверено на 35 реальных кадрах с рамкой
  (main 2276x2560 и sub 640x720) — 35/35; на 80 реальных ложных алертах старого детектора
  (стекло двери тамбура, bbox ~[62,455,18,21] на 640) — 0/80 (старый давал 23/80); реальные кадры в git не кладём, тесты синтетические.
- `animal_detector.py` / `animal_alerts.py` — YOLO ONNX детекция животных с тревогами в ту же
  Telegram-очередь, см. [[animal_detection]].
- `telegram_sender.py` — общий отправщик Telegram (SSL-настройки).
- `stream_push.py` — опциональный ffmpeg relay на внешний RTMP (`REMOTE_PUSH_*`).
- `index.html` — UI, MJPEG в `<img>`, опрос `/status`.
- Тесты: `python -m unittest discover -p "test_*.py"` (часть тестов проверяет исходники как текст).

Деплой: см. [[docker_deployment]].
