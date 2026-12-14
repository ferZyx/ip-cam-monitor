"""
Плотный прогон записей 1 кадр/с — та же частота, с которой сервер проверяет кадры.

Нужен, чтобы честно смоделировать серверную логику (подтверждение N из M
проверок, детектор движения) — опорных кадров раз в ~3 с для этого мало.
Сохраняет детекции лёгких моделей (conf >= 0.1) и метрику движения между
соседними проверками в JSONL, формат как у yolo_day_scan.py.

Запуск: experiments/output/venv-yolo/bin/python experiments/yolo_dense_scan.py --models 11n_640,26n_640
"""

import argparse
import json
import subprocess
import time
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "experiments" / "output"
FRAME_W, FRAME_H = 2304, 2592
SPECS = {
    "11n_640": ("yolo11n.pt", 640),
    "26n_640": ("yolo26n.pt", 640),
    "11s_640": ("yolo11s.pt", 640),
    "26s_640": ("yolo26s.pt", 640),
    "11n_960": ("yolo11n.pt", 960),
    "26n_960": ("yolo26n.pt", 960),
    "26x_1280": ("yolo26x.pt", 1280),
}


def iter_frames_1fps(path: Path, every: int):
    """Декодирует файл целиком и отдаёт каждый every-й кадр (≈1 кадр/с при 12.5 к/с)."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-threads", "4", "-f", "hevc", "-i", str(path),
         "-vf", f"select=not(mod(n\\,{every}))", "-vsync", "0",
         "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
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


def main() -> None:
    """Прогоняет все скачанные файлы с частотой 1 кадр/с через выбранные модели."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", default="dense1")
    parser.add_argument("--models", default="11n_640,26n_640,11s_640,26s_640")
    parser.add_argument("--every", type=int, default=12, help="Каждый N-й кадр (12 ≈ 1 с)")
    parser.add_argument("--limit-files", type=int, default=0, help="Обработать не больше N файлов (0 — все)")
    parser.add_argument("--wait", action="store_true", help="Ждать новые файлы, пока идёт скачивание")
    args = parser.parse_args()

    out_dir = OUT / "scan" / args.run
    out_dir.mkdir(parents=True, exist_ok=True)
    keys = args.models.split(",")
    cache = {}
    models = {}
    for key in keys:
        weights, imgsz = SPECS[key]
        cache.setdefault(weights, YOLO(str(OUT / "models" / weights)))
        models[key] = (cache[weights], imgsz)

    started = time.time()
    done = 0
    while True:
        pending = [p for p in sorted((OUT / "sd_records").glob("*/*.h265"))
                   if not (out_dir / f"{p.parent.name}_{p.stem}.jsonl").exists()]
        if not pending or (args.limit_files and done >= args.limit_files):
            downloading = subprocess.run(["pgrep", "-f", "dvrip_download_day"], capture_output=True).returncode == 0
            if args.wait and downloading and not (args.limit_files and done >= args.limit_files):
                time.sleep(30)
                continue
            break
        path = pending[0]
        out_path = out_dir / f"{path.parent.name}_{path.stem}.jsonl"
        done += 1
        t0 = time.time()
        prev = [None, None]
        n = 0
        with open(out_path.with_suffix(".part"), "w") as fh:
            for k, frame in enumerate(iter_frames_1fps(path, args.every)):
                halves = [frame[: FRAME_H // 2], frame[FRAME_H // 2 :]]
                rows = [{"file": path.name, "date": path.parent.name, "k": k, "half": h, "dets": {}} for h in range(2)]
                for h, img in enumerate(halves):
                    # Та же метрика движения, что у серверного MotionGate
                    small = cv2.resize(img, (288, 162), interpolation=cv2.INTER_AREA)
                    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (3, 3), 0)
                    rows[h]["changed"] = None if prev[h] is None else float((cv2.absdiff(prev[h], gray) > 25).mean())
                    prev[h] = gray
                for key, (model, imgsz) in models.items():
                    for h, res in enumerate(model.predict(halves, imgsz=imgsz, conf=0.1, device="mps", verbose=False)):
                        b = res.boxes
                        rows[h]["dets"][key] = [
                            [int(c), round(float(s), 3), *[round(float(v), 1) for v in xyxy]]
                            for c, s, xyxy in zip(b.cls.tolist(), b.conf.tolist(), b.xyxy.tolist())
                        ]
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
                n += 1
        out_path.with_suffix(".part").rename(out_path)
        print(f"{path.parent.name}/{path.name}: {n} кадров за {time.time() - t0:.0f} с "
              f"({(time.time() - started) / 60:.0f} мин)", flush=True)


if __name__ == "__main__":
    main()
