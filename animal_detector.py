"""
Детектор животных (и других объектов COCO) на YOLO в формате ONNX.

Работает без PyTorch и ultralytics: только onnxruntime + OpenCV + numpy, чтобы
Docker-образ оставался лёгким. Поддерживает оба формата выхода YOLO-экспорта:
  - raw (1, 4 + классы, N): cx, cy, w, h + оценки классов, NMS делаем сами;
  - end2end (1, K, 6): x1, y1, x2, y2, score, class — уже готовые детекции.

Кадр камеры — две склеенные по вертикали картинки (верхняя и нижняя камеры),
поэтому по умолчанию каждая половина детектируется отдельно: так объекты на
входе сети в ~2 раза крупнее, чем при подаче всего кадра целиком.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.request
from dataclasses import asdict, dataclass
from typing import Callable, Iterable, Sequence

import cv2
import numpy as np

COCO_NAMES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
    "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
    "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
    "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
]

# Русские подписи для Telegram
RU_NAMES = {
    "person": "человек",
    "animal": "животное",
    "bird": "птица",
    "cat": "кошка",
    "dog": "собака",
    "horse": "лошадь",
    "sheep": "овца",
    "cow": "корова",
    "bear": "медведь",
    "elephant": "слон",
    "zebra": "зебра",
    "giraffe": "жираф",
}

# Значения по умолчанию: все животные COCO, которые реально могут быть во дворе
DEFAULT_ANIMAL_CLASSES = ("bird", "cat", "dog", "horse", "sheep", "cow", "bear")


@dataclass(frozen=True)
class Detection:
    """Одна найденная сущность в координатах полного кадра."""

    class_name: str
    confidence: float
    box: tuple[int, int, int, int]  # x1, y1, x2, y2
    region: str  # top | bottom | full

    @property
    def ru_name(self) -> str:
        """Русское название класса (или исходное, если перевода нет)."""
        return RU_NAMES.get(self.class_name, self.class_name)


def parse_classes(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Разбирает список классов из строки "cat,dog" и проверяет, что они есть в COCO."""
    if value is None:
        return DEFAULT_ANIMAL_CLASSES
    items = value.split(",") if isinstance(value, str) else list(value)
    names = tuple(dict.fromkeys(i.strip().lower() for i in items if i and i.strip()))
    unknown = [n for n in names if n not in COCO_NAMES]
    if unknown:
        raise ValueError(f"Неизвестные классы COCO: {', '.join(unknown)}")
    return names or DEFAULT_ANIMAL_CLASSES


def split_regions(height: int, mode: str) -> list[tuple[str, int, int]]:
    """Возвращает области кадра для детекции: (имя, y_начала, y_конца)."""
    if mode == "halves" and height >= 2:
        mid = height // 2
        return [("top", 0, mid), ("bottom", mid, height)]
    return [("full", 0, height)]


def letterbox(image: np.ndarray, new_hw: tuple[int, int], color: int = 114):
    """
    Вписывает картинку в new_hw с сохранением пропорций и серыми полями.

    Возвращает (картинка, масштаб, (сдвиг_x, сдвиг_y)) для обратного пересчёта боксов.
    """
    h, w = image.shape[:2]
    new_h, new_w = new_hw
    scale = min(new_w / w, new_h / h)
    resized_w, resized_h = max(1, round(w * scale)), max(1, round(h * scale))
    resized = cv2.resize(image, (resized_w, resized_h), interpolation=cv2.INTER_LINEAR)
    pad_x = (new_w - resized_w) // 2
    pad_y = (new_h - resized_h) // 2
    out = np.full((new_h, new_w, 3), color, dtype=np.uint8)
    out[pad_y : pad_y + resized_h, pad_x : pad_x + resized_w] = resized
    return out, scale, (pad_x, pad_y)


def parse_yolo_output(
    output: np.ndarray,
    min_confidence: float,
    allowed_ids: Sequence[int] | None = None,
    iou_threshold: float = 0.45,
) -> list[tuple[int, float, float, float, float, float]]:
    """
    Превращает выход YOLO в список (class_id, conf, x1, y1, x2, y2) в координатах входа сети.

    Понимает raw-формат (1, 4+nc, N) с последующим NMS и end2end-формат (1, K, 6).
    """
    pred = np.asarray(output)
    if pred.ndim == 3:
        pred = pred[0]
    allowed = None if allowed_ids is None else np.asarray(list(allowed_ids), dtype=np.int64)

    # End2end (YOLO26 / nms=True): строки x1, y1, x2, y2, score, class
    if pred.ndim == 2 and pred.shape[1] == 6 and pred.shape[0] != 6:
        scores = pred[:, 4]
        cls = pred[:, 5].astype(np.int64)
        keep = scores >= min_confidence
        if allowed is not None:
            keep &= np.isin(cls, allowed)
        return [
            (int(c), float(s), float(x1), float(y1), float(x2), float(y2))
            for (x1, y1, x2, y2, s, _), c in zip(pred[keep], cls[keep])
        ]

    # Raw: (4 + nc, N) — транспонируем в (N, 4 + nc). Ось каналов узнаём по числу
    # классов COCO, иначе считаем ей меньшую ось (якорей всегда тысячи)
    channels = 4 + len(COCO_NAMES)
    if pred.shape[0] == channels or (pred.shape[1] != channels and pred.shape[0] < pred.shape[1]):
        pred = pred.T
    boxes_cxcywh = pred[:, :4]
    class_scores = pred[:, 4:]
    if allowed is not None:
        # Классы вне списка не участвуют ни в отборе, ни в NMS
        masked = np.full_like(class_scores, -1.0)
        masked[:, allowed] = class_scores[:, allowed]
        class_scores = masked
    cls = class_scores.argmax(axis=1)
    scores = class_scores[np.arange(len(cls)), cls]
    keep = scores >= min_confidence
    if not keep.any():
        return []
    boxes_cxcywh, cls, scores = boxes_cxcywh[keep], cls[keep], scores[keep]

    cx, cy, bw, bh = boxes_cxcywh.T
    x1, y1 = cx - bw / 2, cy - bh / 2
    # NMS по классам: сдвигаем боксы разных классов, чтобы они не подавляли друг друга
    offset = cls.astype(np.float32) * 4096.0
    rects = np.stack([x1 + offset, y1 + offset, bw, bh], axis=1).tolist()
    idx = cv2.dnn.NMSBoxes(rects, scores.tolist(), min_confidence, iou_threshold)
    idx = np.asarray(idx).reshape(-1)
    return [
        (int(cls[i]), float(scores[i]), float(x1[i]), float(y1[i]), float(x1[i] + bw[i]), float(y1[i] + bh[i]))
        for i in idx
    ]


def create_onnx_session(model_path: str, num_threads: int = 1, accelerator: str = "cpu"):
    """
    Создаёт onnxruntime-сессию с ограничением числа потоков CPU.

    accelerator="coreml" — считать на GPU/Neural Engine Mac через CoreML (только нативно
    на macOS, в Docker недоступно); неподдержанные узлы графа остаются на CPU.
    """
    import onnxruntime as ort  # импорт здесь: без детекции зависимость не нужна

    options = ort.SessionOptions()
    # Мало потоков — детекция не отбирает ядра у захвата и MJPEG-кодирования
    options.intra_op_num_threads = max(1, int(num_threads))
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    providers: list = ["CPUExecutionProvider"]
    if accelerator == "coreml":
        providers = [("CoreMLExecutionProvider", {"MLComputeUnits": "ALL", "ModelFormat": "MLProgram"}), *providers]
    return ort.InferenceSession(model_path, sess_options=options, providers=providers)


class _ModelInput:
    """Описание входа модели в стиле onnxruntime (имя и форма NCHW)."""

    def __init__(self, name: str, shape: list):
        """Запоминает имя и форму входа."""
        self.name = name
        self.shape = shape


class CoreMLSession:
    """
    Обёртка над CoreML-моделью (.mlpackage) с интерфейсом, как у onnxruntime-сессии.

    Считает на Neural Engine Mac (только нативно на macOS): yolo26x на 736x1280
    ~65 мс на кадр при ~7 мс процессорного времени. Вход — RGB-картинка (ImageType).
    """

    def __init__(self, model_path: str, compute_units: str = "CPU_AND_NE"):
        """Загружает модель; compute_units — CPU_AND_NE | CPU_AND_GPU | ALL | CPU_ONLY."""
        import coremltools as ct  # импорт здесь: нужен только нативному сервису на Mac
        from PIL import Image

        self._image_cls = Image
        self.model = ct.models.MLModel(model_path, compute_units=getattr(ct.ComputeUnit, compute_units))
        model_input = self.model.get_spec().description.input[0]
        image_type = model_input.type.imageType
        self._inputs = [_ModelInput(model_input.name, [1, 3, int(image_type.height), int(image_type.width)])]

    def get_inputs(self) -> list[_ModelInput]:
        """Описание входа модели."""
        return self._inputs

    def run_rgb(self, rgb: np.ndarray) -> np.ndarray:
        """Прогоняет RGB-картинку размера входа и возвращает первый выход модели."""
        out = self.model.predict({self._inputs[0].name: self._image_cls.fromarray(np.ascontiguousarray(rgb))})
        return np.asarray(next(iter(out.values())))


def create_session(model_path: str, num_threads: int = 1, accelerator: str = "cpu"):
    """Создаёт сессию по типу файла: .mlpackage — CoreML (Neural Engine), иначе onnxruntime."""
    if str(model_path).rstrip("/").endswith((".mlpackage", ".mlmodel")):
        return CoreMLSession(model_path, "CPU_AND_GPU" if accelerator == "gpu" else "CPU_AND_NE")
    return create_onnx_session(model_path, num_threads, accelerator)


class YoloOnnxDetector:
    """YOLO-детектор на onnxruntime: кадр → список Detection нужных классов."""

    def __init__(
        self,
        model_path: str,
        classes: Sequence[str] = DEFAULT_ANIMAL_CLASSES,
        min_confidence: float = 0.4,
        class_min_confidence: dict[str, float] | None = None,
        regions: str = "halves",
        input_size: tuple[int, int] | None = None,
        num_threads: int = 1,
        accelerator: str = "cpu",
        session=None,
        session_factory: Callable[..., object] = create_session,
    ):
        """
        Загружает модель. input_size=(h, w) нужен только для моделей с динамическим входом.

        class_min_confidence — свои пороги для отдельных классов (например, птицам ниже).
        """
        self.classes = tuple(classes)
        self.allowed_ids = [COCO_NAMES.index(c) for c in self.classes]
        self.class_min_confidence = dict(class_min_confidence or {})
        self.min_confidence = float(min_confidence)
        # Для сети берём минимальный порог из всех, финальный отбор — по классу
        self._net_min_confidence = min([self.min_confidence, *self.class_min_confidence.values()])
        self.regions = regions
        self.session = session if session is not None else session_factory(model_path, num_threads, accelerator)
        model_input = self.session.get_inputs()[0]
        self.input_name = model_input.name
        shape = list(model_input.shape)
        if input_size is not None:
            self.input_hw = (int(input_size[0]), int(input_size[1]))
        elif len(shape) == 4 and isinstance(shape[2], int) and isinstance(shape[3], int):
            self.input_hw = (shape[2], shape[3])
        else:
            self.input_hw = (640, 640)

    def threshold_for(self, class_name: str) -> float:
        """Порог уверенности для класса."""
        return self.class_min_confidence.get(class_name, self.min_confidence)

    def detect_region(self, image: np.ndarray) -> list[tuple[int, float, float, float, float, float]]:
        """Прогоняет одну область через сеть; боксы в координатах этой области."""
        padded, scale, (pad_x, pad_y) = letterbox(image, self.input_hw)
        if hasattr(self.session, "run_rgb"):
            # CoreML принимает картинку целиком, нормализация внутри модели
            output = self.session.run_rgb(padded[:, :, ::-1])
        else:
            # BGR → RGB, HWC → NCHW, 0..1
            blob = np.ascontiguousarray(padded[:, :, ::-1].transpose(2, 0, 1)[None], dtype=np.float32) / 255.0
            output = self.session.run(None, {self.input_name: blob})[0]
        h, w = image.shape[:2]
        found = []
        for cls, conf, x1, y1, x2, y2 in parse_yolo_output(output, self._net_min_confidence, self.allowed_ids):
            # Обратно из координат входа сети в координаты области
            bx1 = min(max((x1 - pad_x) / scale, 0), w)
            by1 = min(max((y1 - pad_y) / scale, 0), h)
            bx2 = min(max((x2 - pad_x) / scale, 0), w)
            by2 = min(max((y2 - pad_y) / scale, 0), h)
            found.append((cls, conf, bx1, by1, bx2, by2))
        return found

    def detect(self, bgr: np.ndarray) -> list[Detection]:
        """Ищет объекты нужных классов во всех областях кадра."""
        if bgr is None:
            return []
        detections: list[Detection] = []
        for region, y0, y1 in split_regions(bgr.shape[0], self.regions):
            for cls, conf, bx1, by1, bx2, by2 in self.detect_region(bgr[y0:y1]):
                name = COCO_NAMES[cls] if cls < len(COCO_NAMES) else str(cls)
                if conf < self.threshold_for(name):
                    continue
                detections.append(
                    Detection(
                        class_name=name,
                        confidence=round(conf, 3),
                        box=(int(bx1), int(by1 + y0), int(bx2), int(by2 + y0)),
                        region=region,
                    )
                )
        detections.sort(key=lambda d: d.confidence, reverse=True)
        return detections


def draw_detections(bgr: np.ndarray, detections: Sequence[Detection]) -> np.ndarray:
    """Рисует рамки и подписи найденных объектов на копии кадра."""
    out = bgr.copy()
    thickness = max(2, out.shape[1] // 400)
    font_scale = max(0.6, out.shape[1] / 1600)
    for det in detections:
        x1, y1, x2, y2 = det.box
        cv2.rectangle(out, (x1, y1), (x2, y2), (0, 0, 255), thickness)
        # Латиница: cv2.putText не умеет кириллицу
        label = f"{det.class_name} {det.confidence:.2f}"
        (tw, th), base = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness)
        ty = max(y1, th + base + 4)
        cv2.rectangle(out, (x1, ty - th - base - 4), (x1 + tw + 4, ty), (0, 0, 255), -1)
        cv2.putText(out, label, (x1 + 2, ty - base - 2), cv2.FONT_HERSHEY_SIMPLEX, font_scale,
                    (255, 255, 255), thickness, cv2.LINE_AA)
    return out


def detections_to_json(detections: Sequence[Detection]) -> list[dict]:
    """Сериализует детекции для HTTP-ответа сервиса детекции."""
    return [asdict(d) for d in detections]


def detections_from_json(items: Sequence[dict], scale: float = 1.0) -> list[Detection]:
    """Восстанавливает детекции из JSON, пересчитывая боксы с коэффициентом scale."""
    return [
        Detection(
            class_name=str(i["class_name"]),
            confidence=float(i["confidence"]),
            box=tuple(int(round(v * scale)) for v in i["box"]),  # type: ignore[arg-type]
            region=str(i["region"]),
        )
        for i in items
    ]


class RemoteDetector:
    """
    Детектор, который отправляет кадр во внешний сервис (detector_service.py).

    Нужен, когда сервер крутится в Docker на Mac: GPU/Neural Engine доступны только
    нативному процессу, а он может держать тяжёлую точную модель почти без нагрузки
    на CPU. Кадр уменьшается до send_width и уходит JPEG-ом; боксы возвращаются в
    координатах исходного кадра. При недоступности сервиса возвращает пустой список.
    """

    def __init__(
        self,
        url: str,
        classes: Sequence[str] = DEFAULT_ANIMAL_CLASSES,
        min_confidence: float = 0.4,
        class_min_confidence: dict[str, float] | None = None,
        send_width: int = 1280,
        timeout_sec: float = 5.0,
        jpeg_quality: int = 92,
        opener: Callable[..., object] = urllib.request.urlopen,
        logger: logging.Logger | None = None,
    ):
        """url — адрес POST /detect сервиса детекции."""
        self.url = url
        self.classes = tuple(classes)
        self.min_confidence = float(min_confidence)
        self.class_min_confidence = dict(class_min_confidence or {})
        self.send_width = int(send_width)
        self.timeout_sec = float(timeout_sec)
        self.jpeg_quality = int(jpeg_quality)
        self._opener = opener
        self._logger = logger or logging.getLogger(__name__)
        self._last_error_log = 0.0
        self.input_hw = ("remote", url)

    def detect(self, bgr: np.ndarray) -> list[Detection]:
        """Отправляет уменьшенный кадр в сервис и возвращает детекции в координатах кадра."""
        if bgr is None:
            return []
        h, w = bgr.shape[:2]
        scale = 1.0
        image = bgr
        if self.send_width > 0 and w > self.send_width:
            scale = w / self.send_width
            image = cv2.resize(bgr, (self.send_width, max(1, round(h / scale))), interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, self.jpeg_quality])
        if not ok:
            return []
        params = json.dumps({
            "classes": list(self.classes),
            "min_confidence": self.min_confidence,
            "class_min_confidence": self.class_min_confidence,
        })
        request = urllib.request.Request(
            self.url, data=encoded.tobytes(), method="POST",
            headers={"Content-Type": "image/jpeg", "X-Detect-Params": params},
        )
        try:
            with self._opener(request, timeout=self.timeout_sec) as response:  # type: ignore[attr-defined]
                payload = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            # Сервис недоступен — не роняем монитор, пишем в лог не чаще раза в минуту
            now = time.monotonic()
            if now - self._last_error_log >= 60:
                self._last_error_log = now
                self._logger.warning(f"Сервис детекции {self.url} недоступен: {exc}")
            return []
        return detections_from_json(payload.get("detections", []), scale)


def load_detector_safely(logger: logging.Logger | None = None, **kwargs) -> YoloOnnxDetector | None:
    """Создаёт детектор; при отсутствии модели или onnxruntime пишет предупреждение и возвращает None."""
    log = logger or logging.getLogger(__name__)
    try:
        return YoloOnnxDetector(**kwargs)
    except ImportError:
        log.warning("Детекция животных выключена: не установлен onnxruntime")
    except Exception as exc:  # битый/отсутствующий файл модели и т.п.
        log.warning(f"Детекция животных выключена: не удалось загрузить модель ({exc})")
    return None
