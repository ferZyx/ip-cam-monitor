"""
Stream Viewer — Python-бэкенд для 24/7 просмотра IP-камеры Xiongmai в браузере.

Архитектура:
  1. Автоматически находит камеру в локальной сети (сканирует порт 34567 DVRIP)
  2. Подключается к RTSP-потоку через OpenCV (пароль DVRIP!)
  3. Раздаёт MJPEG-поток по HTTP (Flask)
  4. Самовосстановление: при потере соединения автоматически переподключается
  5. Fallback на DVRIP snapshot если RTSP недоступен

Тесты (14.02.2026):
  RTSP main:     2304x2592, ~6.6 fps  ← основной метод
  RTSP sub:      640x720              ← экономный метод
  DVRIP snapshot: ~4.1 snap/s, 33KB   ← fallback

Запуск:
  py server.py
  Открыть http://localhost:5050
"""

import json
import logging
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    # .env опционален: сервер должен работать и с системными переменными окружения.
    pass

try:
    # When running as `py server.py` inside `stream_viewer/`
    from telegram_sender import send_telegram_payload
except ModuleNotFoundError:
    from stream_viewer.telegram_sender import send_telegram_payload  # type: ignore

try:
    # When running as `py server.py` inside `stream_viewer/`
    from stream_push import RemotePushRelay, should_enable_push
except ModuleNotFoundError:
    from stream_viewer.stream_push import (  # type: ignore
        RemotePushRelay,
        should_enable_push,
    )

try:
    # When running as `py server.py` inside `stream_viewer/`
    from yellow_box_alerts import (
        FrameSnapshot,
        RateLimitedTelegramQueue,
        YellowBoxFrameMonitor,
    )
except ModuleNotFoundError:
    from stream_viewer.yellow_box_alerts import (  # type: ignore
        FrameSnapshot,
        RateLimitedTelegramQueue,
        YellowBoxFrameMonitor,
    )

try:
    # When running as `py server.py` inside `stream_viewer/`
    from animal_alerts import AnimalFrameMonitor, GroupRules, MotionGate, StaticObjectFilter
    from animal_detector import RemoteDetector, load_detector_safely, parse_classes
except ModuleNotFoundError:
    from stream_viewer.animal_alerts import (  # type: ignore
        AnimalFrameMonitor,
        GroupRules,
        MotionGate,
        StaticObjectFilter,
    )
    from stream_viewer.animal_detector import (  # type: ignore
        RemoteDetector,
        load_detector_safely,
        parse_classes,
    )

try:
    import cv2
except ImportError:
    print("opencv-python не установлен. Выполните: pip install opencv-python")
    sys.exit(1)

try:
    from flask import Flask, Response, jsonify, send_from_directory, request
except ImportError:
    print("flask не установлен. Выполните: pip install flask")
    sys.exit(1)

try:
    from dvrip import DVRIPCam

    HAS_DVRIP = True
except ImportError:
    DVRIPCam = None  # type: ignore
    HAS_DVRIP = False


# ─── Конфигурация ─────────────────────────────────────────────────────────────


def _env_int(name: str, default: int) -> int:
    """Читает целочисленную переменную окружения с безопасным значением по умолчанию."""
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_float(name: str, default: float) -> float:
    """Читает дробную переменную окружения с безопасным значением по умолчанию."""
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    """Читает булеву переменную окружения в человекочитаемых форматах."""
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


# ВАЖНО: Камера Xiongmai использует DVRIP-пароль для RTSP (не RTSP-специфичный)
KNOWN_IP = os.getenv("CAMERA_IP", "192.168.100.9")
CAMERA_USER = os.getenv("CAMERA_USER", "admin")
CAMERA_PASS = os.getenv("CAMERA_PASS", "")
DVRIP_PORT = _env_int("DVRIP_PORT", 34567)
# Подсеть для поиска камеры (например, 192.168.100). Нужна в Docker:
# внутри контейнера собственный IP не совпадает с подсетью домашней сети.
CAMERA_SCAN_SUBNET = os.getenv("CAMERA_SCAN_SUBNET", "").strip()
RTSP_PORT = _env_int("RTSP_PORT", 554)

WEB_HOST = "0.0.0.0"
WEB_PORT = 5050

JPEG_QUALITY = 92  # Качество MJPEG (1-100), 92 = почти без потерь
RECONNECT_DELAY = 3  # Секунд между переподключениями
SCAN_TIMEOUT = 0.3  # Таймаут порт-сканирования
# Верхний предел FPS захвата. Камера реально отдаёт ~7 fps (main), но кадры
# приходят неравномерно: при лимите 7 часть из них отбрасывалась и до браузера
# доходило ~5 fps. Лимит 15 с запасом выше реального потока камеры.
MAX_FPS = 15

# MJPEG для браузера: кадр уменьшается на сервере, чтобы браузер не декодировал
# 6-мегапиксельные JPEG. 0 — без ограничения по стороне. /snapshot и Telegram
# по-прежнему получают полноразмерный кадр.
STREAM_MAX_WIDTH = _env_int("STREAM_MAX_WIDTH", 1920)
STREAM_MAX_HEIGHT = _env_int("STREAM_MAX_HEIGHT", 1080)
STREAM_JPEG_QUALITY = max(1, min(100, _env_int("STREAM_JPEG_QUALITY", 80)))

# Telegram (оставить пустым чтобы отключить)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_SSL_VERIFY = _env_bool("TELEGRAM_SSL_VERIFY", default=True)
TELEGRAM_CA_BUNDLE = os.getenv("TELEGRAM_CA_BUNDLE", "").strip()

# Yellow-box Telegram alerts (optional)
YELLOW_BOX_ALERT_ENABLED = _env_bool("YELLOW_BOX_ALERT_ENABLED", default=False)
YELLOW_BOX_CHECK_INTERVAL_SEC = _env_float("YELLOW_BOX_CHECK_INTERVAL_SEC", 1.0)
YELLOW_BOX_ALERT_MIN_INTERVAL_SEC = _env_float(
    "YELLOW_BOX_ALERT_MIN_INTERVAL_SEC",
    3.0,
)
YELLOW_BOX_MIN_CONFIDENCE = _env_float("YELLOW_BOX_MIN_CONFIDENCE", 0.5)
YELLOW_BOX_DETECTION_MAX_WIDTH = _env_int("YELLOW_BOX_DETECTION_MAX_WIDTH", 640)
YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE = _env_int(
    "YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE",
    20,
)
YELLOW_BOX_TELEGRAM_QUEUE_SIZE = _env_int("YELLOW_BOX_TELEGRAM_QUEUE_SIZE", 20)

# Детекция животных YOLO (ONNX) с тревогами в ту же Telegram-очередь (optional)
ANIMAL_ALERT_ENABLED = _env_bool("ANIMAL_ALERT_ENABLED", default=False)
ANIMAL_MODEL_PATH = os.getenv("ANIMAL_MODEL_PATH", "models/animals.onnx").strip()
# Адрес нативного сервиса детекции (detector_service.py на GPU Mac), например
# http://host.docker.internal:5051/detect. Пусто — локальная ONNX-модель на CPU.
ANIMAL_DETECTOR_URL = os.getenv("ANIMAL_DETECTOR_URL", "").strip()
ANIMAL_CLASSES = os.getenv("ANIMAL_CLASSES", "").strip() or None
ANIMAL_MIN_CONFIDENCE = _env_float("ANIMAL_MIN_CONFIDENCE", 0.25)
# Порог слабых детекций, которые только подтверждают тревогу рядом (гистерезис)
ANIMAL_SUPPORT_CONFIDENCE = _env_float("ANIMAL_SUPPORT_CONFIDENCE", 0.1)
# Распознавание людей той же моделью: области кадра через запятую (top, bottom).
# Пусто — людей не искать. На нижней камере людей обводит жёлтой рамкой сама камера.
PERSON_ALERT_REGIONS = [
    r.strip().lower() for r in os.getenv("PERSON_ALERT_REGIONS", "").split(",") if r.strip()
]
# Люди подтверждаются строже животных: полосы метели и вороны похожи на человека
PERSON_MIN_CONFIDENCE = _env_float("PERSON_MIN_CONFIDENCE", 0.4)
PERSON_CONFIRM_HITS = _env_int("PERSON_CONFIRM_HITS", 3)
PERSON_CONFIRM_WINDOW = _env_int("PERSON_CONFIRM_WINDOW", 3)
# Минимальная высота человека в долях высоты кадра одной камеры
PERSON_MIN_HEIGHT = _env_float("PERSON_MIN_HEIGHT", 0.05)
# Свои пороги для классов: "bird:0.35,dog:0.6"
ANIMAL_CLASS_MIN_CONFIDENCE = os.getenv("ANIMAL_CLASS_MIN_CONFIDENCE", "").strip()
# halves — детектировать верхнюю и нижнюю камеры отдельно (точнее), full — кадр целиком
ANIMAL_REGIONS = os.getenv("ANIMAL_REGIONS", "halves").strip().lower() or "halves"
ANIMAL_CHECK_INTERVAL_SEC = _env_float("ANIMAL_CHECK_INTERVAL_SEC", 1.0)
ANIMAL_CONFIRM_HITS = _env_int("ANIMAL_CONFIRM_HITS", 2)
ANIMAL_CONFIRM_WINDOW = _env_int("ANIMAL_CONFIRM_WINDOW", 3)
ANIMAL_ALERT_MIN_INTERVAL_SEC = _env_float("ANIMAL_ALERT_MIN_INTERVAL_SEC", 120.0)
ANIMAL_THREADS = _env_int("ANIMAL_THREADS", 1)
# Детектор движения: без движения сеть не запускается (экономия CPU)
ANIMAL_MOTION_GATE = _env_bool("ANIMAL_MOTION_GATE", default=True)
ANIMAL_MOTION_MIN_CHANGED = _env_float("ANIMAL_MOTION_MIN_CHANGED", 0.001)
ANIMAL_MAX_IDLE_SEC = _env_float("ANIMAL_MAX_IDLE_SEC", 15.0)
# Детекция, не сдвигавшаяся дольше стольких секунд, — предмет сцены; 0 — фильтр выключен
ANIMAL_STATIC_AFTER_SEC = _env_float("ANIMAL_STATIC_AFTER_SEC", 300.0)
# Сколько помнить предмет сцены (шина, дрова) после последней находки на его месте
ANIMAL_STATIC_MEMORY_SEC = _env_float("ANIMAL_STATIC_MEMORY_SEC", 86400.0)

# RTSP stability
# Сколько секунд без кадров ждать до переподключения. Камера по Wi-Fi иногда
# полностью замолкает; при 15 с картинка пропадала ~20 с, при 5 с — ~10 с.
# Обычные паузы камеры — до ~2.5 с, поэтому 5 с не даёт ложных переподключений.
RTSP_NO_FRAME_TIMEOUT_SEC = _env_int("RTSP_NO_FRAME_TIMEOUT_SEC", 5)
# Потоков декодера видео: 1 хватает для одной камеры, больше — заметный расход памяти.
RTSP_DECODE_THREADS = max(1, _env_int("RTSP_DECODE_THREADS", 1))
# Как часто (сек) в деградированном режиме (RTSP sub / DVRIP snapshot, 640x720)
# пробовать вернуться на RTSP main. 0 — не пробовать.
RTSP_MAIN_RETRY_SEC = _env_int("RTSP_MAIN_RETRY_SEC", 60)

# Remote upstream push (optional)
REMOTE_PUSH_URL = os.getenv("REMOTE_PUSH_URL", "").strip()
REMOTE_PUSH_TRANSPORT = (
    os.getenv("REMOTE_PUSH_TRANSPORT", "tcp").strip() or "tcp"
).lower()
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg"
REMOTE_PUSH_LOG_TO_CONSOLE = _env_bool("REMOTE_PUSH_LOG_TO_CONSOLE", default=True)
REMOTE_PUSH_CODEC = os.getenv("REMOTE_PUSH_CODEC", "libx264").strip() or "libx264"
REMOTE_PUSH_PRESET = os.getenv("REMOTE_PUSH_PRESET", "veryfast").strip() or "veryfast"
REMOTE_PUSH_TUNE = os.getenv("REMOTE_PUSH_TUNE", "zerolatency").strip() or "zerolatency"
REMOTE_PUSH_FPS = _env_int("REMOTE_PUSH_FPS", 12)
REMOTE_PUSH_SCALE_HEIGHT = _env_int("REMOTE_PUSH_SCALE_HEIGHT", 720)
REMOTE_PUSH_STREAM_INDEX = _env_int("REMOTE_PUSH_STREAM_INDEX", 1)

QUIET_HTTP_ACCESS_LOGS = _env_bool("QUIET_HTTP_ACCESS_LOGS", default=True)


# ─── Логгирование ─────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("stream_viewer")
if QUIET_HTTP_ACCESS_LOGS:
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

# Принудительный TCP для RTSP (стабильнее UDP)
# + таймауты на уровне ffmpeg (уменьшает зависания при потере пакетов).
# stimeout новые FFmpeg (OpenCV 5.x) молча игнорируют — рабочие таймауты
# открытия/чтения задаются в build_capture_params().
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
    "rtsp_transport;tcp|stimeout;5000000|max_delay;500000"
)
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

# ─── Flask ─────────────────────────────────────────────────────────────────────

app = Flask(__name__, static_folder=".", static_url_path="/static")


# ─── Глобальное состояние ──────────────────────────────────────────────────────


class CameraState:
    """Потокобезопасное состояние камеры."""

    def __init__(self):
        """Создаёт пустое состояние камеры и счётчики потока."""
        self.lock = threading.Lock()
        # JPEG последнего кадра. В RTSP-режиме None: кадр хранится только как BGR,
        # а JPEG кодируется лениво в get_frame() (snapshot, Telegram).
        self.frame: bytes | None = None
        self.frame_bgr = None  # last BGR frame (optional)
        self.frame_event = threading.Event()
        self.camera_ip: str | None = None
        self.status: str = "init"  # init | scanning | connecting | streaming | error
        self.error: str = ""
        self.mode: str = ""  # rtsp_main | rtsp_sub | dvrip_snap
        self.fps: float = 0.0
        self.resolution: str = ""
        self.uptime_start: float | None = None
        self.frame_count: int = 0
        self.clients: int = 0
        # Кэш уменьшенных JPEG для /stream: {cam_mode: (frame_count, jpeg)}.
        # Каждый кадр кодируется один раз на режим, сколько бы клиентов ни смотрело.
        self.stream_cache: dict[str, tuple[int, bytes]] = {}
        self.stream_cache_lock = threading.Lock()
        # Кэш лениво закодированного полноразмерного JPEG: (frame_count, jpeg)
        self.full_jpeg_cache: tuple[int, bytes] | None = None
        self.full_jpeg_lock = threading.Lock()

    def set_frame(self, jpeg_bytes: bytes | None, bgr_frame=None):
        """
        Сохраняет последний кадр и будит клиентов MJPEG-потока.

        jpeg_bytes=None — кадр есть только в BGR (RTSP): JPEG будет закодирован
        по запросу, а не на каждый кадр камеры.
        """
        with self.lock:
            self.frame = jpeg_bytes
            self.frame_bgr = bgr_frame
            self.frame_count += 1
        self.frame_event.set()
        self.frame_event.clear()

    def has_frame(self) -> bool:
        """Проверяет, получен ли от камеры хотя бы один кадр."""
        with self.lock:
            return self.frame is not None or self.frame_bgr is not None

    def get_frame(self) -> bytes | None:
        """
        Возвращает полноразмерный JPEG последнего кадра.

        Для RTSP-кадров JPEG кодируется лениво и кэшируется по номеру кадра:
        пока никто не просит snapshot или фото тревоги, CPU на это не тратится.
        """
        with self.lock:
            count, jpeg, bgr = self.frame_count, self.frame, self.frame_bgr
        if jpeg is not None:
            return jpeg
        if bgr is None:
            return None

        # Кодирование вне основного lock: захват кадров не ждёт JPEG
        with self.full_jpeg_lock:
            cached = self.full_jpeg_cache
            if cached is not None and cached[0] == count:
                return cached[1]
            encoded = encode_jpeg(bgr, JPEG_QUALITY)
            if encoded is not None:
                self.full_jpeg_cache = (count, encoded)
            return encoded

    def get_frame_bgr(self):
        """Возвращает последний BGR-кадр, если он доступен."""
        with self.lock:
            return self.frame_bgr

    def get_stream_jpeg(
        self,
        cam_mode: str,
        exact_size: tuple[int, int] | None = None,
    ) -> bytes | None:
        """
        Возвращает JPEG последнего кадра для MJPEG-потока (с кэшем по кадру).

        exact_size=(w, h) — растянуть кадр ровно под экран клиента (без сохранения
        пропорций); иначе — уменьшить в рамку STREAM_MAX_WIDTH x STREAM_MAX_HEIGHT.
        """
        with self.lock:
            count, jpeg, bgr = self.frame_count, self.frame, self.frame_bgr
        if jpeg is None and bgr is None:
            return None

        # Кодирование под отдельным lock: захват кадров не ждёт, а параллельные
        # клиенты одного режима и размера получают уже готовый результат из кэша
        cache_key = f"{cam_mode}:{exact_size[0]}x{exact_size[1]}" if exact_size else cam_mode
        with self.stream_cache_lock:
            cached = self.stream_cache.get(cache_key)
            if cached is not None and cached[0] == count:
                return cached[1]
            out = build_stream_jpeg(
                jpeg,
                bgr,
                cam_mode,
                max_width=STREAM_MAX_WIDTH,
                max_height=STREAM_MAX_HEIGHT,
                quality=STREAM_JPEG_QUALITY,
                exact_size=exact_size,
            )
            self.stream_cache[cache_key] = (count, out)
            return out

    def set_status(self, status: str, error: str = ""):
        """Обновляет статус камеры и время аптайма трансляции."""
        self.status = status
        self.error = error
        if status == "streaming" and self.uptime_start is None:
            self.uptime_start = time.time()
        elif status != "streaming":
            self.uptime_start = None

    def to_dict(self) -> dict:
        """Возвращает публичный JSON-словарь состояния камеры."""
        uptime = 0
        if self.uptime_start:
            uptime = int(time.time() - self.uptime_start)
        relay_status = remote_relay.status()
        return {
            "status": self.status,
            "error": self.error,
            "camera_ip": self.camera_ip,
            "mode": self.mode,
            "fps": round(self.fps, 1),
            "resolution": self.resolution,
            "uptime_seconds": uptime,
            "frame_count": self.frame_count,
            "clients": self.clients,
            "remote_push_enabled": relay_status["enabled"],
            "remote_push_running": relay_status["running"],
            "remote_push_target": relay_status["target"],
            "animal_detection": dict(_animal_monitor.stats) if _animal_monitor else None,
        }


def encode_jpeg(bgr, quality: int) -> bytes | None:
    """Кодирует BGR-кадр в JPEG; возвращает None при ошибке кодирования."""
    if bgr is None:
        return None
    ok, encoded = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return encoded.tobytes() if ok else None


def crop_frame(bgr, cam_mode: str):
    """Обрезает BGR-кадр под режим просмотра: full — целиком, top/bottom — половина."""
    if cam_mode == "full" or bgr is None:
        return bgr
    h = int(bgr.shape[0])
    if h < 2:
        return bgr
    mid = h // 2
    if cam_mode == "top":
        return bgr[:mid, :, :]
    if cam_mode == "bottom":
        return bgr[mid:, :, :]
    return bgr


def parse_stream_size(value: str | None) -> tuple[int, int] | None:
    """
    Разбирает размер кадра из query-параметра `size` вида `1920x1080`.

    Возвращает (ширина, высота) или None, если значение пустое/некорректное
    либо выходит за разумные пределы (16..4096 по каждой стороне).
    """
    if not value:
        return None
    parts = value.lower().strip().split("x")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    width, height = int(parts[0]), int(parts[1])
    if not (16 <= width <= 4096 and 16 <= height <= 4096):
        return None
    return width, height


# Интерполяция для кадров /stream. INTER_LINEAR вместо INTER_AREA: на кадре
# 2304x2592 -> 1920x1080 он в ~10 раз быстрее (0.8 мс против 7.7 мс, причём
# INTER_AREA ещё и занимает пул потоков OpenCV), а отличие картинки на глаз
# не видно (PSNR ~47 дБ). Это ~20% ядра CPU, пока открыт хотя бы один клиент.
STREAM_RESIZE_INTERPOLATION = cv2.INTER_LINEAR


def build_stream_jpeg(
    jpeg_bytes: bytes | None,
    bgr,
    cam_mode: str,
    max_width: int,
    max_height: int,
    quality: int,
    exact_size: tuple[int, int] | None = None,
) -> bytes:
    """
    Готовит JPEG для браузера: обрезка по режиму, уменьшение в рамку
    max_width x max_height (без увеличения, с сохранением пропорций) и
    перекодирование с quality. Если задан exact_size=(w, h), кадр растягивается
    ровно до этого размера без сохранения пропорций — клиенту не нужно ничего
    масштабировать. При любой ошибке возвращает исходный JPEG (или None, если
    кадр пришёл только в BGR).
    """
    # Полный кадр без ограничений по размеру — отдаём исходник без перекодирования.
    # RTSP-кадр хранится только в BGR: тогда ниже он просто кодируется как есть.
    if (
        jpeg_bytes is not None
        and cam_mode == "full"
        and max_width <= 0
        and max_height <= 0
        and not exact_size
    ):
        return jpeg_bytes

    if bgr is None and jpeg_bytes is not None:
        try:
            import numpy as np

            bgr = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        except Exception:
            bgr = None
    if bgr is None:
        return jpeg_bytes

    out = crop_frame(bgr, cam_mode)
    h, w = out.shape[:2]

    if exact_size:
        # Растяжение под экран клиента (аналог object-fit: fill в браузере).
        target_w, target_h = exact_size
        out = cv2.resize(out, (target_w, target_h), interpolation=STREAM_RESIZE_INTERPOLATION)
        ok, encoded = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, quality])
        return encoded.tobytes() if ok else jpeg_bytes

    # Масштаб = самое жёсткое из ограничений; больше 1 не бывает (не увеличиваем)
    scale = 1.0
    if max_width > 0:
        scale = min(scale, max_width / w)
    if max_height > 0:
        scale = min(scale, max_height / h)
    if scale < 1.0:
        new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
        out = cv2.resize(out, new_size, interpolation=STREAM_RESIZE_INTERPOLATION)

    ok, encoded = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        return jpeg_bytes
    return encoded.tobytes()


state = CameraState()
remote_relay = RemotePushRelay(
    ffmpeg_bin=FFMPEG_BIN,
    transport=REMOTE_PUSH_TRANSPORT,
    log_to_console=REMOTE_PUSH_LOG_TO_CONSOLE,
    logger=log,
    video_codec=REMOTE_PUSH_CODEC,
    preset=REMOTE_PUSH_PRESET,
    tune=REMOTE_PUSH_TUNE,
    fps=REMOTE_PUSH_FPS,
    scale_height=REMOTE_PUSH_SCALE_HEIGHT,
)


# ─── Обнаружение камеры ───────────────────────────────────────────────────────


def get_local_ip() -> str:
    """Определяет IP текущей машины в локальной сети."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "192.168.100.1"


def resolve_scan_subnet(override: str, local_ip: str) -> str:
    """
    Возвращает первые три октета подсети /24 для поиска камеры.

    Если override задан корректно (`192.168.100`, `192.168.100.` или
    `192.168.100.0/24`), используется он. Иначе подсеть берётся из local_ip.
    """
    candidate = (override or "").strip()
    if candidate:
        # Отбрасываем маску и хвостовую точку, оставляем первые три октета
        candidate = candidate.split("/", 1)[0].rstrip(".")
        parts = candidate.split(".")
        if len(parts) == 4 and parts[3] == "0":
            parts = parts[:3]
        if len(parts) == 3 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
            return ".".join(str(int(p)) for p in parts)
        log.warning(
            f"CAMERA_SCAN_SUBNET='{override}' некорректна — использую подсеть {local_ip}"
        )

    return ".".join(local_ip.split(".")[:3])


def check_port(ip: str, port: int, timeout: float = SCAN_TIMEOUT) -> bool:
    """Проверяет открыт ли порт."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        result = s.connect_ex((ip, port))
        s.close()
        return result == 0
    except Exception:
        return False


def discover_camera() -> str | None:
    """
    Находит камеру в локальной сети.
    1. Сначала проверяет последний известный IP
    2. Если не найден — сканирует подсеть по порту 34567 (DVRIP — уникален для Xiongmai).
       Подсеть берётся из CAMERA_SCAN_SUBNET или из IP текущей машины.
    """
    log.info(f"Проверяю известный IP: {KNOWN_IP}...")
    if check_port(KNOWN_IP, DVRIP_PORT, timeout=1.0):
        log.info(f"✓ Камера найдена: {KNOWN_IP}")
        return KNOWN_IP

    local_ip = get_local_ip()
    subnet = resolve_scan_subnet(CAMERA_SCAN_SUBNET, local_ip)
    log.info(f"Камера не на {KNOWN_IP}. Сканирую {subnet}.0/24 (порт {DVRIP_PORT})...")
    state.set_status("scanning")

    def scan_ip(ip: str) -> str | None:
        """Возвращает IP, если на нём открыт DVRIP-порт камеры."""
        return ip if check_port(ip, DVRIP_PORT) else None

    ips = [f"{subnet}.{i}" for i in range(1, 255) if f"{subnet}.{i}" != local_ip]

    with ThreadPoolExecutor(max_workers=50) as executor:
        futures = {executor.submit(scan_ip, ip): ip for ip in ips}
        for future in as_completed(futures):
            result = future.result()
            if result:
                log.info(f"✓ Камера найдена: {result}")
                executor.shutdown(wait=False, cancel_futures=True)
                return result

    log.warning(f"✗ Камера не найдена в {subnet}.0/24")
    return None


# ─── RTSP URL ─────────────────────────────────────────────────────────────────


def build_rtsp_url(ip: str, stream: int = 0) -> str:
    """
    RTSP URL для Xiongmai.
    stream=0 → Main (2304x2592, ~6.6fps)
    stream=1 → Sub  (640x720, быстрее)
    Пароль = DVRIP пароль (проверено тестами).
    """
    return (
        f"rtsp://{ip}:{RTSP_PORT}/"
        f"user={CAMERA_USER}_password={CAMERA_PASS}_channel=0_stream={stream}.sdp"
    )


# ─── Захват: RTSP ─────────────────────────────────────────────────────────────


RTSP_OPEN_TIMEOUT_MSEC = 15000  # Таймаут открытия RTSP-потока


def build_capture_params(read_timeout_sec: int = RTSP_NO_FRAME_TIMEOUT_SEC) -> list[int]:
    """
    Параметры открытия cv2.VideoCapture: таймауты и число потоков декодера.

    Бэкенд FFmpeg принимает таймауты только при открытии — cap.set() после
    открытия игнорируется, и чтение висит до 30 с по умолчанию OpenCV.
    Таймаут чтения равен порогу переподключения, чтобы зависший read()
    не растягивал пропадание картинки.
    """
    read_timeout_msec = max(1, read_timeout_sec) * 1000
    return [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, RTSP_OPEN_TIMEOUT_MSEC,
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, read_timeout_msec,
        # По умолчанию потоков столько же, сколько ядер, и каждый держит свои кадры 2304x2592:
        # на M4 это 580 МБ против 161 МБ с одним потоком при той же частоте кадров.
        cv2.CAP_PROP_N_THREADS, RTSP_DECODE_THREADS,
    ]


def open_rtsp_stream(ip: str, stream: int, label: str, quiet: bool = False):
    """
    Открывает RTSP-поток камеры и читает первый кадр.

    Возвращает кортеж (cap, frame) или None, если поток не открылся или кадр
    не читается. quiet=True — неудачи пишутся в debug (для фоновых проб,
    которые повторяются часами и иначе засоряют лог).
    """
    url = build_rtsp_url(ip, stream)
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, build_capture_params())
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 10)
    fail_log = log.debug if quiet else log.warning

    if not cap.isOpened():
        cap.release()
        fail_log(f"  RTSP {label}: не удалось открыть")
        return None

    ret, frame = cap.read()
    if not ret or frame is None:
        cap.release()
        fail_log(f"  RTSP {label}: открылся, но кадр не читается")
        return None
    return cap, frame


def apply_rtsp_mode(label: str, frame) -> None:
    """Записывает в состояние режим rtsp_<label> и разрешение по первому кадру."""
    h, w = frame.shape[:2]
    state.mode = f"rtsp_{label}"
    state.resolution = f"{w}x{h}"
    log.info(f"✓ RTSP {label} работает: {w}x{h}")


def try_rtsp(ip: str) -> cv2.VideoCapture | None:
    """Пробует подключиться к RTSP. Main-stream первый — максимальное качество."""
    for stream, label in [(0, "main"), (1, "sub")]:
        # Пароль в URL маскируем: логи контейнера живут долго и читаются кем угодно.
        masked_url = build_rtsp_url(ip, stream).replace(
            f"_password={CAMERA_PASS}_", "_password=***_"
        )
        log.info(f"RTSP {label}: {masked_url}")
        opened = open_rtsp_stream(ip, stream, label)
        if opened is not None:
            cap, frame = opened
            apply_rtsp_mode(label, frame)
            return cap

    return None


class MainStreamUpgrader:
    """
    Фоновая проба RTSP main-потока, пока захват идёт в деградированном режиме
    (RTSP sub 640x720 или DVRIP snapshot 640x720).

    Без неё сервер, однажды упав в fallback из-за разового сбоя main-потока,
    оставался в низком качестве сутками: DVRIP-цикл выходит только после 10
    ошибок подряд, а sub-поток — только при потере кадров. Проба идёт в
    отдельном потоке, поэтому текущая картинка не замирает на время таймаутов
    открытия RTSP.
    """

    def __init__(self, ip: str, interval_sec: float, opener=None, clock=time.monotonic):
        """Готовит пробу: первая попытка — через interval_sec после создания."""
        self._ip = ip
        self._interval = interval_sec
        self._opener = opener or (
            lambda addr: open_rtsp_stream(addr, 0, "main", quiet=True)
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._result = None
        self._closed = False
        self._next_try = clock() + interval_sec

    def _probe(self) -> None:
        """Тело фонового потока: пытается открыть main и сохраняет результат."""
        try:
            opened = self._opener(self._ip)
        except Exception as e:
            log.debug(f"Проба RTSP main: ошибка {e}")
            opened = None
        with self._lock:
            if opened is not None and self._closed:
                # Цикл чтения уже завершился — открытый поток никому не нужен.
                opened[0].release()
                return
            self._result = opened

    def poll(self):
        """
        Вызывается из цикла захвата на каждой итерации.

        Возвращает (cap, frame) открытого main-потока, если проба удалась;
        иначе None. Новую пробу запускает не чаще раза в interval_sec.
        """
        if self._interval <= 0:
            return None
        with self._lock:
            if self._result is not None:
                result, self._result = self._result, None
                return result
        if self._thread is not None and self._thread.is_alive():
            return None
        if self._clock() >= self._next_try:
            self._next_try = self._clock() + self._interval
            self._thread = threading.Thread(target=self._probe, daemon=True)
            self._thread.start()
        return None

    def close(self) -> None:
        """Останавливает пробы и освобождает уже открытый, но не забранный поток."""
        with self._lock:
            self._closed = True
            if self._result is not None:
                self._result[0].release()
                self._result = None


# ─── Захват: DVRIP snapshot (fallback) ────────────────────────────────────────


def dvrip_snapshot_loop(ip: str):
    """
    Fallback: получаем кадры через DVRIP cam.snapshot().
    ~4 fps, JPEG ~33KB, 640x720. Работает всегда, когда камера доступна.

    Возвращает (cap, frame) RTSP main-потока, если фоновая проба смогла его
    открыть (тогда захват переключается на main), иначе None.
    """
    if (not HAS_DVRIP) or (DVRIPCam is None):
        log.error("python-dvr не установлен — DVRIP fallback невозможен")
        state.set_status("error", "python-dvr не установлен, RTSP тоже не работает")
        return

    log.info("Fallback: DVRIP snapshot режим")
    cam = DVRIPCam(ip, port=DVRIP_PORT, user=CAMERA_USER, password=CAMERA_PASS)

    if not cam.login():
        log.error("DVRIP: не удалось залогиниться")
        state.set_status("error", "DVRIP логин неуспешен")
        return

    log.info("✓ DVRIP подключено, режим snapshot")
    state.mode = "dvrip_snap"
    state.set_status("streaming")

    fps_counter = 0
    fps_timer = time.time()
    consecutive_errors = 0
    upgrader = MainStreamUpgrader(ip, RTSP_MAIN_RETRY_SEC)

    try:
        while True:
            # Main-поток снова доступен — выходим, чтобы переключиться на него.
            upgraded = upgrader.poll()
            if upgraded is not None:
                log.info("RTSP main снова доступен — выход из DVRIP snapshot")
                return upgraded

            try:
                snap = cam.snapshot()
            except Exception as e:
                log.warning(f"DVRIP snapshot error: {e}")
                consecutive_errors += 1
                if consecutive_errors >= 10:
                    log.error("DVRIP: 10 ошибок подряд — переподключение")
                    state.set_status("error", "DVRIP потерял связь")
                    break
                time.sleep(0.5)
                continue

            if not snap:
                consecutive_errors += 1
                if consecutive_errors >= 10:
                    break
                time.sleep(0.3)
                continue

            consecutive_errors = 0
            state.set_frame(snap)  # snapshot() уже возвращает JPEG

            if not state.resolution:
                try:
                    # JPEG SOF0 marker parsing для определения размера
                    idx = snap.find(b"\xff\xc0")
                    if idx > 0:
                        h = int.from_bytes(snap[idx + 5 : idx + 7], "big")
                        w = int.from_bytes(snap[idx + 7 : idx + 9], "big")
                        state.resolution = f"{w}x{h}"
                        log.info(f"DVRIP разрешение: {state.resolution}")
                except Exception:
                    state.resolution = "?"

            fps_counter += 1
            now = time.time()
            elapsed = now - fps_timer
            if elapsed >= 2.0:
                state.fps = fps_counter / elapsed
                fps_counter = 0
                fps_timer = now
    finally:
        upgrader.close()
        try:
            cam.close()
        except Exception:
            pass
    return None


# ─── Захват: RTSP цикл чтения ────────────────────────────────────────────────


def rtsp_read_loop(
    cap: cv2.VideoCapture,
    remote_source_url: str | None = None,
    upgrader: "MainStreamUpgrader | None" = None,
):
    """
    Читаем кадры из RTSP и кодируем в JPEG для раздачи.

    Если передан upgrader (захват идёт с sub-потока), возвращает (cap, frame)
    main-потока, как только он снова откроется; иначе None при потере потока.
    """
    fps_counter = 0
    fps_timer = time.time()
    frame_interval = 1.0 / MAX_FPS if MAX_FPS > 0 else 0
    last_frame_time = 0
    last_good_frame_time = time.time()
    consecutive_errors = 0
    last_push_check = 0.0

    state.set_status("streaming")
    log.info(f"RTSP read loop started (max_fps={MAX_FPS}, JPEG по запросу)")

    try:
        while True:
            # Sub-поток: при доступности main переключаемся на него.
            if upgrader is not None:
                upgraded = upgrader.poll()
                if upgraded is not None:
                    log.info("RTSP main снова доступен — переключение с sub")
                    return upgraded

            ret, frame = cap.read()

            if not ret or frame is None:
                consecutive_errors += 1
                # Пустые чтения нормальны при медленном потоке.
                # Переподключаем только если слишком долго без единого кадра
                no_frame_sec = time.time() - last_good_frame_time
                if no_frame_sec > RTSP_NO_FRAME_TIMEOUT_SEC:
                    log.warning(
                        f"RTSP: {no_frame_sec:.0f}с без кадров — переподключение"
                    )
                    state.set_status("error", "Потеря RTSP-потока")
                    break
                time.sleep(0.02)
                continue

            consecutive_errors = 0
            last_good_frame_time = time.time()

            now = time.time()

            if should_enable_push(REMOTE_PUSH_URL) and remote_source_url:
                if now - last_push_check >= 3.0:
                    last_push_check = now
                    try:
                        remote_relay.ensure_running(remote_source_url, REMOTE_PUSH_URL)
                    except Exception as push_error:
                        log.warning(f"Remote push monitor failed: {push_error}")

            if now - last_frame_time < frame_interval:
                continue
            last_frame_time = now

            # Полноразмерный JPEG не кодируем: браузеру /stream отдаёт уменьшенный
            # кадр из BGR, а полный JPEG нужен только для /snapshot и Telegram —
            # его лениво кодирует state.get_frame(). Это главная экономия CPU.
            state.set_frame(None, bgr_frame=frame)

            if not state.resolution:
                h, w = frame.shape[:2]
                state.resolution = f"{w}x{h}"
                log.info(f"Разрешение потока: {w}x{h}")

            fps_counter += 1
            elapsed = now - fps_timer
            if elapsed >= 2.0:
                state.fps = fps_counter / elapsed
                fps_counter = 0
                fps_timer = now
    finally:
        if upgrader is not None:
            upgrader.close()
        cap.release()
    return None


# ─── Главный цикл захвата ─────────────────────────────────────────────────────


def run_rtsp_session(camera_ip: str, cap: cv2.VideoCapture) -> cv2.VideoCapture | None:
    """
    Запускает remote push (если включён) и цикл чтения уже открытого RTSP.

    Возвращает открытый main-поток, если сессия шла с sub и main снова
    стал доступен; иначе None (поток потерян — нужен полный переконнект).
    """
    remote_source_rtsp_url = None
    if should_enable_push(REMOTE_PUSH_URL):
        stream_idx = 1 if REMOTE_PUSH_STREAM_INDEX == 1 else 0
        remote_source_rtsp_url = build_rtsp_url(camera_ip, stream_idx)
        try:
            remote_relay.ensure_running(remote_source_rtsp_url, REMOTE_PUSH_URL)
            log.info(f"Remote push enabled -> {REMOTE_PUSH_URL}")
        except FileNotFoundError:
            log.error(
                f"Remote push: ffmpeg not found ('{FFMPEG_BIN}'). Install ffmpeg or set FFMPEG_BIN"
            )
        except Exception as push_error:
            log.warning(f"Remote push start failed: {push_error}")

    # Пробуем вернуться на main только когда сейчас читаем sub.
    upgrader = (
        MainStreamUpgrader(camera_ip, RTSP_MAIN_RETRY_SEC)
        if state.mode == "rtsp_sub"
        else None
    )
    upgraded = rtsp_read_loop(
        cap, remote_source_url=remote_source_rtsp_url, upgrader=upgrader
    )
    if upgraded is None:
        return None
    main_cap, frame = upgraded
    apply_rtsp_mode("main", frame)
    return main_cap


def capture_loop():
    """
    Самовосстанавливающийся цикл:
    1. Найти камеру
    2. Попробовать RTSP (main → sub)
    3. Если RTSP не работает → fallback на DVRIP snapshot
    4. При любой ошибке → переподключение через 3 сек
    """
    while True:
        try:
            # 1. Найти камеру
            state.set_status("scanning")
            camera_ip = discover_camera()

            if not camera_ip:
                state.set_status("error", "Камера не найдена в сети")
                time.sleep(RECONNECT_DELAY)
                continue

            state.camera_ip = camera_ip
            state.set_status("connecting")
            state.resolution = ""  # Сбросим для нового подключения

            # 2. Попробовать RTSP
            cap = try_rtsp(camera_ip)

            if cap is None:
                # 3. Fallback на DVRIP; возвращает main-поток, если тот ожил
                remote_relay.stop()
                log.warning("RTSP недоступен — переход на DVRIP snapshot")
                upgraded = dvrip_snapshot_loop(camera_ip)
                if upgraded is not None:
                    cap, frame = upgraded
                    apply_rtsp_mode("main", frame)

            # Чтение RTSP; сессия на sub может вернуть открытый main-поток —
            # тогда сразу продолжаем уже с ним, без пересканирования сети.
            while cap is not None:
                cap = run_rtsp_session(camera_ip, cap)

        except Exception as e:
            log.error(f"Критическая ошибка: {e}")
            state.set_status("error", str(e))
            remote_relay.stop()

        log.info(f"Переподключение через {RECONNECT_DELAY} сек...")
        time.sleep(RECONNECT_DELAY)


# ─── Telegram ─────────────────────────────────────────────────────────────────


def send_telegram(text: str, photo_bytes: bytes | None = None):
    """Отправляет сообщение (и фото) в Telegram. Не падает при ошибках."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        send_telegram_payload(
            bot_token=TELEGRAM_BOT_TOKEN,
            chat_id=TELEGRAM_CHAT_ID,
            text=text,
            photo_bytes=photo_bytes,
            ssl_verify=TELEGRAM_SSL_VERIFY,
            ca_bundle=TELEGRAM_CA_BUNDLE,
            as_document=False,
        )
        log.info(f"Telegram: отправлено")
    except Exception as e:
        log.warning(f"Telegram ошибка: {e}")


# ─── Yellow-box Telegram alerts ───────────────────────────────────────────────


# Монитор животных (если запущен) — его счётчики отдаются в /status
_animal_monitor: "AnimalFrameMonitor | None" = None


def get_latest_frame_snapshot() -> FrameSnapshot | None:
    """Возвращает последний кадр камеры для фоновых детекторов (рамка, животные)."""
    with state.lock:
        if state.frame is None and state.frame_bgr is None:
            return None

        # Берём JPEG, BGR и номер кадра под одним lock, чтобы монитор не смешивал кадры.
        return FrameSnapshot(
            frame_count=state.frame_count,
            jpeg_bytes=state.frame,
            bgr_frame=state.frame_bgr,
        )


def should_enable_yellow_box_alerts() -> bool:
    """Проверяет, можно ли запускать yellow-box Telegram alerts."""
    return bool(
        YELLOW_BOX_ALERT_ENABLED
        and TELEGRAM_BOT_TOKEN
        and TELEGRAM_CHAT_ID
    )


def parse_class_thresholds(value: str) -> dict[str, float]:
    """Разбирает пороги по классам из строки вида "bird:0.35,dog:0.6"."""
    result: dict[str, float] = {}
    for item in value.split(","):
        if ":" not in item:
            continue
        name, threshold = item.split(":", 1)
        try:
            result[name.strip().lower()] = float(threshold)
        except ValueError:
            log.warning(f"ANIMAL_CLASS_MIN_CONFIDENCE: пропущено некорректное значение {item!r}")
    return result


def start_alerts():
    """
    Запускает общую Telegram-очередь и включённые мониторы тревог.

    Жёлтая рамка камеры и YOLO-детекция животных шлют фото в одну очередь
    с общим rate-limit, чтобы вместе не превысить лимиты Telegram.
    """
    if not (YELLOW_BOX_ALERT_ENABLED or ANIMAL_ALERT_ENABLED):
        return None

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning(
            "Telegram alerts enabled, but TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID are empty"
        )
        return None

    telegram_queue = RateLimitedTelegramQueue(
        send_func=send_telegram,
        rate_per_minute=YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE,
        max_queue_size=YELLOW_BOX_TELEGRAM_QUEUE_SIZE,
        logger=log,
    )
    telegram_queue.start()

    workers = [telegram_queue]
    if YELLOW_BOX_ALERT_ENABLED:
        workers.append(start_yellow_box_alerts(telegram_queue))
    if ANIMAL_ALERT_ENABLED:
        animal_monitor = start_animal_alerts(telegram_queue)
        if animal_monitor is not None:
            workers.append(animal_monitor)
    return workers


def start_animal_alerts(telegram_queue: RateLimitedTelegramQueue):
    """Загружает ONNX-модель и запускает фоновую детекцию животных; None, если модель недоступна."""
    global _animal_monitor

    try:
        classes = parse_classes(ANIMAL_CLASSES)
        if PERSON_ALERT_REGIONS and "person" not in classes:
            classes = (*classes, "person")
    except ValueError as exc:
        log.warning(f"Детекция животных выключена: {exc}")
        return None

    class_thresholds = parse_class_thresholds(ANIMAL_CLASS_MIN_CONFIDENCE)
    class_thresholds.setdefault("person", PERSON_MIN_CONFIDENCE)
    # Детектор отдаёт и слабые находки: они подтверждают тревогу, но не запускают её
    detector_min_confidence = min([ANIMAL_SUPPORT_CONFIDENCE, ANIMAL_MIN_CONFIDENCE, *class_thresholds.values()])
    if ANIMAL_DETECTOR_URL:
        # Точная модель во внешнем нативном сервисе (GPU Mac), здесь только отправка кадра
        detector = RemoteDetector(
            ANIMAL_DETECTOR_URL,
            classes=classes,
            min_confidence=detector_min_confidence,
            logger=log,
        )
    else:
        detector = load_detector_safely(
            logger=log,
            model_path=ANIMAL_MODEL_PATH,
            classes=classes,
            min_confidence=detector_min_confidence,
            regions=ANIMAL_REGIONS,
            num_threads=ANIMAL_THREADS,
        )
    if detector is None:
        return None

    motion_gate = MotionGate(ANIMAL_MOTION_MIN_CHANGED, regions=ANIMAL_REGIONS) if ANIMAL_MOTION_GATE else None
    monitor = AnimalFrameMonitor(
        frame_provider=get_latest_frame_snapshot,
        alert_queue=telegram_queue.enqueue_alert,
        detector=detector.detect,
        check_interval_sec=ANIMAL_CHECK_INTERVAL_SEC,
        confirm_hits=ANIMAL_CONFIRM_HITS,
        confirm_window=ANIMAL_CONFIRM_WINDOW,
        alert_min_interval_sec=ANIMAL_ALERT_MIN_INTERVAL_SEC,
        motion_gate=motion_gate,
        max_idle_sec=ANIMAL_MAX_IDLE_SEC,
        static_filter=(
            StaticObjectFilter(ANIMAL_STATIC_AFTER_SEC, memory_sec=ANIMAL_STATIC_MEMORY_SEC)
            if ANIMAL_STATIC_AFTER_SEC > 0 else None
        ),
        min_confidence=ANIMAL_MIN_CONFIDENCE,
        class_min_confidence=class_thresholds,
        person_rules=GroupRules(
            hits=max(1, PERSON_CONFIRM_HITS),
            window=max(1, PERSON_CONFIRM_HITS, PERSON_CONFIRM_WINDOW),
            min_height=PERSON_MIN_HEIGHT,
        ),
        class_regions={"person": set(PERSON_ALERT_REGIONS)} if PERSON_ALERT_REGIONS else None,
        logger=log,
    )
    monitor.start()
    _animal_monitor = monitor

    log.info(
        "Animal alerts enabled "
        f"(model={ANIMAL_DETECTOR_URL or ANIMAL_MODEL_PATH}, input={detector.input_hw}, classes={','.join(classes)}, "
        f"min_conf={ANIMAL_MIN_CONFIDENCE}/{ANIMAL_SUPPORT_CONFIDENCE}, regions={ANIMAL_REGIONS}, check={ANIMAL_CHECK_INTERVAL_SEC}s, "
        f"confirm={ANIMAL_CONFIRM_HITS}/{ANIMAL_CONFIRM_WINDOW}, motion_gate={ANIMAL_MOTION_GATE}, "
        f"person_regions={','.join(PERSON_ALERT_REGIONS) or '-'})"
    )
    return monitor


def start_yellow_box_alerts(telegram_queue: RateLimitedTelegramQueue):
    """Запускает фоновую yellow-box детекцию с отправкой в общую Telegram-очередь."""
    monitor = YellowBoxFrameMonitor(
        frame_provider=get_latest_frame_snapshot,
        alert_queue=telegram_queue.enqueue_alert,
        check_interval_sec=YELLOW_BOX_CHECK_INTERVAL_SEC,
        alert_min_interval_sec=YELLOW_BOX_ALERT_MIN_INTERVAL_SEC,
        min_confidence=YELLOW_BOX_MIN_CONFIDENCE,
        max_detection_width=YELLOW_BOX_DETECTION_MAX_WIDTH,
        logger=log,
    )
    monitor.start()

    log.info(
        "Yellow box alerts enabled "
        f"(check={YELLOW_BOX_CHECK_INTERVAL_SEC}s, "
        f"rate={YELLOW_BOX_TELEGRAM_RATE_PER_MINUTE}/min, "
        f"queue={YELLOW_BOX_TELEGRAM_QUEUE_SIZE})"
    )
    return monitor


# ─── HTTP маршруты ─────────────────────────────────────────────────────────────


@app.route("/")
def index():
    """Отдаёт основной HTML-интерфейс."""
    return send_from_directory(".", "index.html")


@app.route("/stream")
def stream():
    """
    MJPEG-поток для <img> тега или плеера.

    Параметры: cam=full|top|bottom — режим кадра; size=WxH — растянуть кадр
    ровно под экран клиента (например, для mpv на ноутбуке-мониторе).
    """

    cam_mode = (request.args.get("cam", "full") or "full").lower()
    if cam_mode not in {"full", "top", "bottom"}:
        cam_mode = "full"
    exact_size = parse_stream_size(request.args.get("size"))

    def generate():
        """Генерирует multipart MJPEG-ответ для браузера (уменьшенные кадры)."""
        state.clients += 1
        log.info(f"Клиент подключился (всего: {state.clients})")
        try:
            while True:
                state.frame_event.wait(timeout=2.0)
                # Обрезка и уменьшение уже сделаны на сервере — браузер только показывает JPEG
                out_jpeg = state.get_stream_jpeg(cam_mode, exact_size)
                if out_jpeg is None:
                    continue

                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(out_jpeg)).encode() + b"\r\n"
                    b"\r\n" + out_jpeg + b"\r\n"
                )
        except GeneratorExit:
            pass
        finally:
            state.clients -= 1
            log.info(f"Клиент отключился (всего: {state.clients})")

    return Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Connection": "keep-alive",
        },
    )


@app.route("/snapshot")
def snapshot():
    """Текущий кадр как JPEG."""
    cam_mode = (request.args.get("cam", "full") or "full").lower()
    if cam_mode not in {"full", "top", "bottom"}:
        cam_mode = "full"

    if cam_mode == "full":
        frame_jpeg = state.get_frame()
        if frame_jpeg is None:
            return "Нет кадра", 503
        return Response(
            frame_jpeg, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"}
        )

    # Для половины кадра берём BGR сразу: полный JPEG здесь не нужен
    bgr = state.get_frame_bgr()
    frame_jpeg = None
    if bgr is None:
        frame_jpeg = state.get_frame()
        if frame_jpeg is None:
            return "Нет кадра", 503
        try:
            import numpy as np

            arr = np.frombuffer(frame_jpeg, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            bgr = None

    if bgr is None:
        return Response(
            frame_jpeg, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"}
        )

    # /snapshot отдаёт кадр в полном разрешении — для скачивания и разбора деталей
    jpeg = encode_jpeg(crop_frame(bgr, cam_mode), JPEG_QUALITY)
    if jpeg is None:
        jpeg = frame_jpeg or state.get_frame()
        if jpeg is None:
            return "Нет кадра", 503
    return Response(jpeg, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.route("/status")
def api_status():
    """JSON со статусом камеры."""
    return jsonify(state.to_dict())


# ─── Точка входа ──────────────────────────────────────────────────────────────


def main():
    """Запускает фоновый захват камеры и Flask-сервер."""
    log.info("=" * 50)
    log.info("  Stream Viewer — запуск")
    log.info("=" * 50)

    _alert_workers = start_alerts()

    capture_thread = threading.Thread(target=capture_loop, daemon=True, name="capture")
    capture_thread.start()

    log.info(f"Веб-интерфейс: http://localhost:{WEB_PORT}")
    log.info(
        f"MJPEG поток:   http://localhost:{WEB_PORT}/stream "
        f"(max {STREAM_MAX_WIDTH}x{STREAM_MAX_HEIGHT}, quality={STREAM_JPEG_QUALITY})"
    )
    log.info(f"Снимок:        http://localhost:{WEB_PORT}/snapshot")
    log.info(f"Статус JSON:   http://localhost:{WEB_PORT}/status")
    if should_enable_push(REMOTE_PUSH_URL):
        log.info(
            f"Remote push:   {REMOTE_PUSH_URL} (ffmpeg={FFMPEG_BIN}, codec={REMOTE_PUSH_CODEC}, stream={REMOTE_PUSH_STREAM_INDEX})"
        )

    app.run(host=WEB_HOST, port=WEB_PORT, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
