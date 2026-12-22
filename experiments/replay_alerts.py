"""
Проверка логики тревог на записях с SD-карты: что пришло бы в Telegram.

  scan   — прогоняет скачанные файлы (dvrip_download_day.py) через прод-модель 1 кадр/с и
           сохраняет находки, движение и жёлтые рамки: experiments/output/scan/replay/*.jsonl;
  replay — проигрывает сохранённое через настоящий AnimalFrameMonitor и печатает тревоги.
           --code DIR берёт animal_alerts.py и остальные модули из другой папки
           (например, из прошлого коммита), чтобы сравнить старую и новую логику.

Запуск: .venv/bin/python experiments/replay_alerts.py scan [--shard 0/3] | replay [--code DIR]
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "experiments" / "output"
SCAN_DIR = OUT / "scan" / "replay"
FRAME_W, FRAME_H, SEND_W = 2304, 2592, 1280
EVERY = 12  # каждый 12-й кадр записи 12.5 fps — около 1 кадра/с, как в проде


def scan(shard: str = "0/1") -> None:
    """Прогоняет необработанные файлы через модель и детектор рамки; shard k/n — каждый n-й файл."""
    import yellow_box_detector as yellow
    from animal_alerts import MotionGate
    from animal_detector import DEFAULT_ANIMAL_CLASSES, YoloOnnxDetector
    from hq_dense_scan import iter_frames

    # Рамки сохраняем без отсева по высоте: отсев применяет replay
    yellow.MIN_BOX_HEIGHT = 0
    SCAN_DIR.mkdir(parents=True, exist_ok=True)
    pending = [(p, SCAN_DIR / f"{p.parent.name}_{p.stem}.jsonl") for p in sorted((OUT / "sd_records").glob("*/*.h265"))]
    pending = [(p, target) for p, target in pending if not target.exists()]
    shard_k, shard_n = (int(x) for x in shard.split("/"))
    pending = pending[shard_k::shard_n]
    if not pending:
        return
    model = YoloOnnxDetector(str(ROOT / "models" / "animals_hq.mlpackage"),
                             classes=(*DEFAULT_ANIMAL_CLASSES, "person"), min_confidence=0.1)
    scale = FRAME_W / SEND_W
    for path, target in pending:
        started, gate, rows = time.time(), MotionGate(min_changed_fraction=0.001), []
        for frame in iter_frames(path, EVERY):
            # Предобработка как у RemoteDetector: 1280 px и JPEG q92
            small = cv2.resize(frame, (SEND_W, round(FRAME_H / scale)), interpolation=cv2.INTER_AREA)
            small = cv2.imdecode(cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 92])[1], cv2.IMREAD_COLOR)
            rows.append({
                "motion": bool(gate.has_motion(frame)),
                "dets": [[d.class_name, d.confidence, [round(v * scale) for v in d.box], d.region]
                         for d in model.detect(small)],
                "yellow": yellow.detect_yellow_box_in_image(frame)["boxes"],
            })
        target.write_text("\n".join(json.dumps(r) for r in rows))
        print(f"{target.stem}: {len(rows)} кадров за {time.time() - started:.0f} с", flush=True)


def load_rows() -> list[dict]:
    """Читает результаты scan по порядку времени и добавляет время каждого кадра."""
    rows = []
    for path in sorted(SCAN_DIR.glob("*.jsonl")):
        date, span = path.stem.split("_")
        begin = datetime.strptime(f"{date} {span.split('-')[0]}", "%Y-%m-%d %H.%M.%S")
        for k, line in enumerate(path.read_text().splitlines()):
            rows.append({**json.loads(line), "t": begin + timedelta(seconds=k * EVERY / 12.5)})
    return rows


def replay() -> None:
    """Печатает тревоги, которые отправил бы монитор на сохранённых находках."""
    import animal_alerts as alerts
    import yellow_box_detector as yellow
    from animal_detector import Detection
    from yellow_box_alerts import FrameSnapshot

    rows = load_rows()
    blank = np.zeros((FRAME_H, FRAME_W, 3), np.uint8)
    current: dict = {}
    min_height = getattr(yellow, "MIN_BOX_HEIGHT", 0) * FRAME_W / 640

    class RecordedMotion:
        """Отдаёт движение, посчитанное на записи."""

        def has_motion(self, _image) -> bool:
            """Движение в текущем кадре записи."""
            return current["motion"]

    def yellow_boxes() -> list:
        """Жёлтые рамки текущего кадра, прошедшие порог высоты."""
        return [b for b in current["yellow"] if b[3] >= min_height]

    options: dict = {"class_min_confidence": {}}
    if hasattr(alerts, "GroupRules"):
        # Значения по умолчанию из server.py
        options = {
            "class_min_confidence": {"person": 0.4},
            "person_rules": alerts.GroupRules(hits=3, window=3, min_height=0.05),
            "yellow_box_detector": lambda _image: {"boxes": yellow_boxes()},
        }
    sent: list = []
    counter = iter(range(1, len(rows) + 1))
    monitor = alerts.AnimalFrameMonitor(
        frame_provider=lambda: FrameSnapshot(next(counter), None, blank),
        alert_queue=sent.append,
        detector=lambda _image: [Detection(c, conf, tuple(box), region) for c, conf, box, region in current["dets"]],
        clock=lambda: current["t"].timestamp(),
        motion_gate=RecordedMotion(),
        static_filter=alerts.StaticObjectFilter(300),
        min_confidence=0.25,
        class_regions={"person": {"top"}},
        logger=logging.getLogger("replay"),
        **options,
    )
    yellow_frames = 0
    for row in rows:
        current = row
        yellow_frames += bool(yellow_boxes())
        if monitor.run_once():
            print(f"{row['t']:%m-%d %H:%M:%S}  {sent[-1].text.splitlines()[1:]}")
    print(f"Кадров: {len(rows)}, тревог: {len(sent)}, кадров с жёлтой рамкой: {yellow_frames}")


def main() -> None:
    """Разбирает аргументы и запускает нужный шаг."""
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=("scan", "replay"))
    parser.add_argument("--code", default=str(ROOT), help="Папка с модулями тревог")
    parser.add_argument("--shard", default="0/1", help="k/n — доля файлов для параллельных процессов scan")
    args = parser.parse_args()
    sys.path.insert(0, args.code)
    if args.step == "scan":
        scan(args.shard)
    else:
        replay()


if __name__ == "__main__":
    main()
