"""
Прогон суточных записей с SD-карты через несколько YOLO-моделей.

Каждый опорный кадр (keyframe, раз в ~3 с) делится на две половины (верхняя и
нижняя камеры), и каждая половина прогоняется через лёгкие модели-кандидаты и
тяжёлую эталонную модель. Все детекции с conf >= 0.1 пишутся в JSONL — пороги,
классы и логику подтверждения потом подбирает yolo_day_analyze.py без
повторного прогона.

Файлы обрабатываются по мере скачивания (ждёт новые, пока идёт download).

Запуск (из корня репозитория, окружение experiments/output/venv-yolo):
  experiments/output/venv-yolo/bin/python experiments/yolo_day_scan.py
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "experiments" / "output"
RECORDS = OUT / "sd_records"
MODELS_DIR = OUT / "models"
FRAME_W, FRAME_H = 2304, 2592

# (ключ, файл весов, размер входа). Последняя — эталон для оценки кандидатов.
MODEL_SPECS = [
    ("11n_640", "yolo11n.pt", 640),
    ("26n_640", "yolo26n.pt", 640),
    ("11s_640", "yolo11s.pt", 640),
    ("26s_640", "yolo26s.pt", 640),
    ("11n_960", "yolo11n.pt", 960),
    ("26n_960", "yolo26n.pt", 960),
    ("26x_1280", "yolo26x.pt", 1280),
]


def iter_keyframes(path: Path):
    """Декодирует только опорные кадры H.265-файла и отдаёт их как BGR-массивы."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-f", "hevc", "-skip_frame", "nokey", "-i", str(path),
         "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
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


def motion_score(prev_small, cur_small) -> dict:
    """Считает простую метрику движения между двумя уменьшенными серыми кадрами."""
    if prev_small is None:
        return {"mad": None, "changed": None}
    diff = cv2.absdiff(prev_small, cur_small)
    return {"mad": float(diff.mean()), "changed": float((diff > 25).mean())}


def download_running() -> bool:
    """Проверяет, идёт ли ещё скачивание записей с камеры."""
    return subprocess.run(["pgrep", "-f", "dvrip_download_day"], capture_output=True).returncode == 0


def process_file(path: Path, models: dict, out_path: Path) -> int:
    """Прогоняет все опорные кадры файла через модели и пишет JSONL; возвращает число кадров."""
    tmp = out_path.with_suffix(".part")
    prev = [None, None]
    n = 0
    with open(tmp, "w") as fh:
        for k, frame in enumerate(iter_keyframes(path)):
            halves = [frame[: FRAME_H // 2], frame[FRAME_H // 2 :]]
            rows = [{"file": path.name, "date": path.parent.name, "k": k, "half": h, "dets": {}} for h in range(2)]
            for h, img in enumerate(halves):
                small = cv2.cvtColor(cv2.resize(img, (288, 162), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
                rows[h].update(motion_score(prev[h], small))
                rows[h]["gray"] = bool(np.abs(img[::16, ::16, 0].astype(int) - img[::16, ::16, 2]).mean() < 3)
                prev[h] = small
            for key, (model, imgsz) in models.items():
                results = model.predict(halves, imgsz=imgsz, conf=0.1, device="mps", verbose=False)
                for h, res in enumerate(results):
                    boxes = res.boxes
                    rows[h]["dets"][key] = [
                        [int(c), round(float(s), 3), *[round(float(v), 1) for v in xyxy]]
                        for c, s, xyxy in zip(boxes.cls.tolist(), boxes.conf.tolist(), boxes.xyxy.tolist())
                    ]
            for row in rows:
                fh.write(json.dumps(row) + "\n")
            n += 1
    tmp.rename(out_path)
    return n


def main() -> None:
    """Обрабатывает все скачанные файлы, дожидаясь новых, пока идёт скачивание."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", default="day1")
    parser.add_argument("--once", action="store_true", help="Не ждать новых файлов")
    args = parser.parse_args()

    out_dir = OUT / "scan" / args.run
    out_dir.mkdir(parents=True, exist_ok=True)
    weights = {}
    models = {}
    for key, wname, imgsz in MODEL_SPECS:
        if wname not in weights:
            weights[wname] = YOLO(str(MODELS_DIR / wname))
        models[key] = (weights[wname], imgsz)
    (out_dir / "meta.json").write_text(json.dumps({"models": MODEL_SPECS, "names": weights["yolo11n.pt"].names}))

    started = time.time()
    total_frames = 0
    while True:
        pending = [p for p in sorted(RECORDS.glob("*/*.h265"))
                   if not (out_dir / f"{p.parent.name}_{p.stem}.jsonl").exists()]
        if not pending:
            if args.once or not download_running():
                break
            time.sleep(30)
            continue
        path = pending[0]
        t0 = time.time()
        n = process_file(path, models, out_dir / f"{path.parent.name}_{path.stem}.jsonl")
        total_frames += n
        print(f"{path.parent.name}/{path.name}: {n} кадров за {time.time() - t0:.0f} с "
              f"(всего {total_frames}, {(time.time() - started) / 60:.0f} мин)", flush=True)


if __name__ == "__main__":
    sys.exit(main())
