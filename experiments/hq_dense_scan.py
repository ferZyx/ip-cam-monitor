"""
Плотный прогон суточной записи 1 кадр/с ровно той моделью и предобработкой,
что будет работать в проде: кадр → 1280 px → JPEG q92 → detector_service
(yolo26x CoreML на Neural Engine, по половинам).

Пишет все детекции (conf >= 0.1, все классы COCO) в координатах полного кадра
и метрику движения серверного MotionGate. Формат JSONL как у yolo_day_scan.py,
модель под ключом "hq" — анализ тем же yolo_day_analyze.py (--run dense_hq).

Запуск (проектное окружение .venv с coremltools):
  .venv/bin/python experiments/hq_dense_scan.py --wait
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from animal_detector import COCO_NAMES, YoloOnnxDetector  # noqa: E402

OUT = ROOT / "experiments" / "output"
FRAME_W, FRAME_H = 2304, 2592
SEND_W = 1280


def iter_frames(path: Path, every: int):
    """Декодирует файл целиком и отдаёт каждый every-й кадр с его номером."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-threads", "4", "-f", "hevc", "-i", str(path),
         "-vf", f"select=not(mod(n\\,{every}))", "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE,
    )
    size = FRAME_W * FRAME_H * 3
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            yield np.frombuffer(buf, np.uint8).reshape(FRAME_H, FRAME_W, 3)
    finally:
        proc.stdout.close()
        proc.wait()


def in_windows(path: Path, windows: list[str] | None) -> bool:
    """Проверяет, что файл записи начинается внутри одного из окон 'YYYY-MM-DD_HH.MM-HH.MM'."""
    if not windows:
        return True
    start = path.stem.split("-")[0][:5]  # HH.MM
    for w in windows:
        date, span = w.split("_")
        lo, hi = span.split("-")
        if path.parent.name == date and lo <= start < hi:
            return True
    return False


def main() -> None:
    """Прогоняет все скачанные файлы через прод-модель с частотой ~1 кадр/с."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", default="dense_hq")
    parser.add_argument("--model", default=str(ROOT / "models" / "animals_hq.mlpackage"))
    parser.add_argument("--every", type=int, default=12)
    parser.add_argument("--wait", action="store_true", help="Ждать новые файлы, пока идёт скачивание")
    parser.add_argument("--only", nargs="*", default=None,
                        help="Окна 'YYYY-MM-DD_HH.MM-HH.MM': обрабатывать только файлы, начинающиеся внутри них")
    args = parser.parse_args()

    out_dir = OUT / "scan" / args.run
    out_dir.mkdir(parents=True, exist_ok=True)
    detector = YoloOnnxDetector(args.model, classes=COCO_NAMES, min_confidence=0.1, regions="halves")
    scale = FRAME_W / SEND_W

    started = time.time()
    while True:
        pending = [p for p in sorted((OUT / "sd_records").glob("*/*.h265"))
                   if not (out_dir / f"{p.parent.name}_{p.stem}.jsonl").exists() and in_windows(p, args.only)]
        if not pending:
            downloading = subprocess.run(["pgrep", "-f", "dvrip_download_day"], capture_output=True).returncode == 0
            if args.wait and downloading:
                time.sleep(30)
                continue
            break
        path = pending[0]
        out_path = out_dir / f"{path.parent.name}_{path.stem}.jsonl"
        t0 = time.time()
        prev = [None, None]
        n = 0
        with open(out_path.with_suffix(".part"), "w") as fh:
            for k, frame in enumerate(iter_frames(path, args.every)):
                rows = []
                for h in range(2):
                    half = frame[h * FRAME_H // 2 : (h + 1) * FRAME_H // 2]
                    # Та же метрика, что у серверного MotionGate
                    small = cv2.resize(half, (288, 162), interpolation=cv2.INTER_AREA)
                    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (3, 3), 0)
                    changed = None if prev[h] is None else float((cv2.absdiff(prev[h], gray) > 25).mean())
                    prev[h] = gray
                    rows.append({"file": path.name, "date": path.parent.name, "k": k, "half": h,
                                 "changed": changed, "dets": {"hq": []}})
                # Предобработка как у RemoteDetector: 1280 px и JPEG q92
                small = cv2.resize(frame, (SEND_W, round(FRAME_H / scale)), interpolation=cv2.INTER_AREA)
                small = cv2.imdecode(cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 92])[1], cv2.IMREAD_COLOR)
                for d in detector.detect(small):
                    h = 0 if d.region == "top" else 1
                    x1, y1, x2, y2 = (v * scale for v in d.box)
                    # Боксы в координатах своей половины полного кадра (как в yolo_day_scan)
                    y_off = h * FRAME_H // 2
                    rows[h]["dets"]["hq"].append([COCO_NAMES.index(d.class_name), d.confidence,
                                                  round(x1, 1), round(y1 - y_off, 1), round(x2, 1), round(y2 - y_off, 1)])
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
                n += 1
        out_path.with_suffix(".part").rename(out_path)
        print(f"{path.parent.name}/{path.name}: {n} кадров за {time.time() - t0:.0f} с "
              f"({(time.time() - started) / 60:.0f} мин)", flush=True)


if __name__ == "__main__":
    main()
