"""
Сверка серверного ONNX-детектора (animal_detector.py) с ultralytics и замер
задержки onnxruntime на CPU при разном числе потоков.

Запуск: experiments/output/venv-yolo/bin/python experiments/onnx_parity_bench.py
"""

import subprocess
import sys
import time
from pathlib import Path

import numpy as np
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from animal_detector import COCO_NAMES, YoloOnnxDetector  # noqa: E402

MODELS = ROOT / "experiments" / "output" / "models"
W, H = 2304, 2592


def load_frames(path: Path, count: int) -> list[np.ndarray]:
    """Декодирует первые count опорных кадров файла записи."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "hevc", "-skip_frame", "nokey", "-i", str(path), "-vsync", "0",
         "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        capture_output=True, check=True,
    ).stdout
    return list(np.frombuffer(raw, np.uint8).reshape(-1, H, W, 3))


def iou(a, b) -> float:
    """IoU двух боксов x1, y1, x2, y2."""
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def main() -> None:
    """Сравнивает детекции и печатает задержки."""
    files = sorted((ROOT / "experiments" / "output" / "sd_records").glob("*/*.h265"))
    frames = load_frames(files[len(files) // 2], 4) + load_frames(files[0], 2)

    for onnx_name, pt_name, imgsz in [
        ("yolo11n_384x640.onnx", "yolo11n.pt", (384, 640)),
        ("yolo26n_384x640.onnx", "yolo26n.pt", (384, 640)),
        ("yolo26n_e2e_384x640.onnx", "yolo26n.pt", (384, 640)),
    ]:
        det = YoloOnnxDetector(str(MODELS / onnx_name), classes=COCO_NAMES, min_confidence=0.25, num_threads=4)
        ref = YOLO(str(MODELS / pt_name))
        matched = total_ref = total_onnx = 0
        for frame in frames:
            ours = det.detect(frame)
            total_onnx += len(ours)
            for y0, half in ((0, frame[: H // 2]), (H // 2, frame[H // 2 :])):
                res = ref.predict(half, imgsz=640, conf=0.25, device="cpu", verbose=False)[0]
                for c, box in zip(res.boxes.cls.tolist(), res.boxes.xyxy.tolist()):
                    total_ref += 1
                    box = [box[0], box[1] + y0, box[2], box[3] + y0]
                    if any(d.class_name == COCO_NAMES[int(c)] and iou(d.box, box) > 0.8 for d in ours):
                        matched += 1
        print(f"{onnx_name}: ultralytics={total_ref}, onnx={total_onnx}, совпало={matched}")

    # Задержка на одну половину кадра (letterbox + сеть + разбор)
    half = frames[0][: H // 2]
    for onnx_name in ["yolo11n_384x640.onnx", "yolo26n_384x640.onnx", "yolo26n_e2e_384x640.onnx",
                      "yolo11s_384x640.onnx", "yolo26s_384x640.onnx", "yolo11n_544x960.onnx", "yolo26n_544x960.onnx"]:
        line = []
        for threads in (1, 2, 4):
            det = YoloOnnxDetector(str(MODELS / onnx_name), num_threads=threads, regions="full")
            for _ in range(3):
                det.detect_region(half)
            t = time.perf_counter()
            n = 20
            for _ in range(n):
                det.detect_region(half)
            line.append(f"{threads}п: {(time.perf_counter() - t) / n * 1000:.1f} мс")
        print(f"{onnx_name}: " + ", ".join(line))


if __name__ == "__main__":
    main()
