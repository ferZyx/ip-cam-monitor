"""
Нативный сервис детекции для Mac: держит точную YOLO-модель на GPU/Neural Engine
(CoreML) и отвечает контейнеру на POST /detect.

Зачем: Docker на macOS не видит GPU/Neural Engine, а точная модель (yolo26x на 1280)
на CPU стоит ~1 с на половину кадра. Через CoreML на Neural Engine та же модель
считается за ~65 мс, а CPU тратит ~7 мс. Контейнер шлёт уменьшенный до 1280 px кадр JPEG-ом
(animal_detector.RemoteDetector) и получает список детекций.

Запуск (нативно, не в Docker):
  python detector_service.py
Переменные окружения (.env):
  DETECTOR_MODEL_PATH   — модель: .mlpackage (CoreML, Neural Engine — основной вариант)
                          или .onnx (по умолчанию models/animals_hq.mlpackage)
  DETECTOR_HOST / DETECTOR_PORT — адрес (по умолчанию 127.0.0.1:5051)
  DETECTOR_ACCELERATOR  — для .onnx: coreml (GPU через onnxruntime) или cpu;
                          для .mlpackage: ne (Neural Engine, по умолчанию) или gpu
  DETECTOR_REGIONS      — halves | full
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

import cv2
import numpy as np
from flask import Flask, Response, jsonify, request

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

try:
    from animal_detector import COCO_NAMES, YoloOnnxDetector, detections_to_json
except ModuleNotFoundError:
    from stream_viewer.animal_detector import COCO_NAMES, YoloOnnxDetector, detections_to_json  # type: ignore

log = logging.getLogger("detector_service")

# Минимальный порог сети: финальный отбор по классам и порогам делает запрос клиента
NET_MIN_CONFIDENCE = 0.1


def filter_detections(detections, classes, min_confidence: float, class_min_confidence: dict[str, float]):
    """Оставляет детекции нужных классов с уверенностью не ниже порога класса."""
    allowed = set(classes) if classes else None
    return [
        d for d in detections
        if (allowed is None or d.class_name in allowed)
        and d.confidence >= class_min_confidence.get(d.class_name, min_confidence)
    ]


def create_app(detector) -> Flask:
    """Создаёт Flask-приложение сервиса вокруг готового детектора."""
    app = Flask(__name__)
    lock = threading.Lock()
    stats = {"requests": 0, "errors": 0, "total_ms": 0.0}

    @app.post("/detect")
    def detect():
        """Принимает JPEG-кадр, возвращает детекции в его координатах."""
        image = cv2.imdecode(np.frombuffer(request.get_data(), np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            stats["errors"] += 1
            return jsonify({"error": "bad image"}), 400
        try:
            params = json.loads(request.headers.get("X-Detect-Params", "{}"))
        except ValueError:
            params = {}
        started = time.perf_counter()
        # Одна сессия модели на процесс: запросы считаются по очереди
        with lock:
            found = detector.detect(image)
        elapsed_ms = (time.perf_counter() - started) * 1000
        stats["requests"] += 1
        stats["total_ms"] += elapsed_ms
        found = filter_detections(
            found,
            params.get("classes"),
            float(params.get("min_confidence", 0.4)),
            {str(k): float(v) for k, v in (params.get("class_min_confidence") or {}).items()},
        )
        return jsonify({"detections": detections_to_json(found), "ms": round(elapsed_ms, 1)})

    @app.get("/health")
    def health():
        """Статус сервиса: модель, вход сети и средняя задержка."""
        avg = stats["total_ms"] / stats["requests"] if stats["requests"] else None
        return jsonify({
            "status": "ok",
            "input": list(detector.input_hw),
            "requests": stats["requests"],
            "errors": stats["errors"],
            "avg_ms": round(avg, 1) if avg else None,
        })

    @app.get("/")
    def root():
        """Подсказка по API."""
        return Response("POST /detect (image/jpeg), GET /health\n", mimetype="text/plain")

    return app


def main() -> None:
    """Загружает модель и запускает HTTP-сервис."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    model_path = os.getenv("DETECTOR_MODEL_PATH", "models/animals_hq.mlpackage")
    default_accel = "ne" if model_path.rstrip("/").endswith(".mlpackage") else "coreml"
    accelerator = os.getenv("DETECTOR_ACCELERATOR", default_accel).strip().lower()
    regions = os.getenv("DETECTOR_REGIONS", "halves").strip().lower()
    host = os.getenv("DETECTOR_HOST", "127.0.0.1")
    port = int(os.getenv("DETECTOR_PORT", "5051"))

    detector = YoloOnnxDetector(
        model_path,
        classes=COCO_NAMES,
        min_confidence=NET_MIN_CONFIDENCE,
        regions=regions,
        num_threads=1,
        accelerator=accelerator,
    )
    # Прогрев: первая инференция CoreML компилирует граф
    detector.detect(np.zeros((1440, 1280, 3), np.uint8))
    log.info(f"Detector service: model={model_path}, input={detector.input_hw}, accelerator={accelerator}, "
             f"http://{host}:{port}")
    create_app(detector).run(host=host, port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
