"""
Анализ результатов yolo_day_scan.py.

Шаги:
  events  — объединяет детекции животных всех моделей в «события» (одна половина
            кадра, подряд идущие опорные кадры) и рисует листы вырезок для ручной
            разметки: experiments/output/analysis/<run>/sheets/*.jpg;
  static  — ищет «вечные» детекции на одном месте (шина, пень, камень);
  eval    — по ручной разметке labels.json моделирует серверную логику
            (порог, подтверждение N из M, пауза, детектор движения) для каждой
            модели и считает пойманные события и ложные тревоги.

Запуск: experiments/output/venv-yolo/bin/python experiments/yolo_day_analyze.py events|static|eval
"""

import argparse
import json
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "experiments" / "output"
FRAME_W, FRAME_H = 2304, 2592
HALF_H = FRAME_H // 2

# COCO id → имя для интересующих классов
ANIMALS = {14: "bird", 15: "cat", 16: "dog", 17: "horse", 18: "sheep", 19: "cow", 21: "bear"}
PERSON = 0
TEACHER = "26x_1280"


def load_rows(run: str) -> list[dict]:
    """Читает все JSONL прогона и добавляет к строкам абсолютное время кадра."""
    rows = []
    for path in sorted((OUT / "scan" / run).glob("*.jsonl")):
        file_rows = [json.loads(line) for line in path.open()]
        if not file_rows:
            continue
        nk = max(r["k"] for r in file_rows) + 1
        date, name = file_rows[0]["date"], file_rows[0]["file"]
        begin_s, end_s = name.split(".h265")[0].split("-")
        begin = datetime.strptime(f"{date} {begin_s}", "%Y-%m-%d %H.%M.%S")
        end = datetime.strptime(f"{date} {end_s}", "%Y-%m-%d %H.%M.%S")
        if end <= begin:
            end += timedelta(days=1)
        step = (end - begin).total_seconds() / nk
        for r in file_rows:
            r["t"] = (begin + timedelta(seconds=r["k"] * step)).timestamp()
            rows.append(r)
    rows.sort(key=lambda r: (r["half"], r["t"]))
    return rows


def animal_dets(row: dict, model: str, min_conf: float, classes=ANIMALS) -> list:
    """Детекции нужных классов модели в строке с уверенностью не ниже min_conf."""
    return [d for d in row["dets"].get(model, []) if d[0] in classes and d[1] >= min_conf]


def build_events(rows: list[dict], min_conf: float = 0.25, max_gap_sec: float = 30.0) -> list[dict]:
    """Склеивает детекции животных любой модели в события по половине кадра и времени."""
    events = []
    current = {0: None, 1: None}
    for r in rows:
        hits = []
        for model in r["dets"]:
            for d in animal_dets(r, model, min_conf):
                hits.append({"model": model, "cls": ANIMALS[d[0]], "conf": d[1], "box": d[2:6]})
        if not hits:
            continue
        ev = current[r["half"]]
        if ev is None or r["t"] - ev["t_end"] > max_gap_sec:
            ev = {"half": r["half"], "t_start": r["t"], "t_end": r["t"], "frames": [], "hits": []}
            events.append(ev)
            current[r["half"]] = ev
        ev["t_end"] = r["t"]
        ev["frames"].append({"date": r["date"], "file": r["file"], "k": r["k"], "t": r["t"]})
        for h in hits:
            h["t"] = r["t"]
            ev["hits"].append(h)
    for i, ev in enumerate(events):
        ev["id"] = f"e{i:04d}"
        best = max(ev["hits"], key=lambda h: h["conf"])
        ev["best"] = best
        ev["models"] = sorted({h["model"] for h in ev["hits"]})
        ev["classes"] = sorted({h["cls"] for h in ev["hits"]})
        ev["max_conf_by_model"] = {
            m: max(h["conf"] for h in ev["hits"] if h["model"] == m) for m in ev["models"]
        }
    return events


def decode_keyframes(date: str, name: str, wanted: set[int], every: int = 0) -> dict[int, np.ndarray]:
    """
    Декодирует нужные кадры файла записи.

    every=0 — k это номер опорного кадра (yolo_day_scan); every=N — номер каждого N-го
    кадра (плотные прогоны 1 кадр/с).
    """
    path = OUT / "sd_records" / date / name
    if every:
        args = ["-threads", "4", "-f", "hevc", "-i", str(path), "-vf", f"select=not(mod(n\\,{every}))"]
    else:
        args = ["-f", "hevc", "-skip_frame", "nokey", "-i", str(path)]
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", *args, "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
        stdout=subprocess.PIPE,
    )
    size = FRAME_W * FRAME_H * 3
    found = {}
    k = 0
    while len(found) < len(wanted):
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        if k in wanted:
            found[k] = np.frombuffer(buf, np.uint8).reshape(FRAME_H, FRAME_W, 3).copy()
        k += 1
    proc.kill()
    proc.wait()
    return found


def crop_with_context(half_img: np.ndarray, box, size: int = 320) -> np.ndarray:
    """Вырезает объект с запасом контекста и рисует рамку, результат size x size."""
    x1, y1, x2, y2 = box
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    side = max(x2 - x1, y2 - y1) * 2.5 + 80
    sx1, sy1 = int(max(0, cx - side / 2)), int(max(0, cy - side / 2))
    sx2, sy2 = int(min(half_img.shape[1], cx + side / 2)), int(min(half_img.shape[0], cy + side / 2))
    img = half_img.copy()
    cv2.rectangle(img, (int(x1), int(y1)), (int(x2), int(y2)), (0, 0, 255), 2)
    crop = img[sy1:sy2, sx1:sx2]
    h, w = crop.shape[:2]
    scale = size / max(h, w)
    crop = cv2.resize(crop, (max(1, int(w * scale)), max(1, int(h * scale))))
    canvas = np.zeros((size, size, 3), np.uint8)
    canvas[: crop.shape[0], : crop.shape[1]] = crop
    return canvas


def cmd_events(run: str) -> None:
    """Строит события и листы вырезок для разметки."""
    rows = load_rows(run)
    events = build_events(rows)
    out_dir = OUT / "analysis" / run
    (out_dir / "sheets").mkdir(parents=True, exist_ok=True)
    (out_dir / "events.json").write_text(json.dumps(events, indent=1))
    print(f"Кадров: {len(rows) // 2}, событий: {len(events)}")

    # Для каждого события — лучший кадр (по максимуму уверенности любой модели)
    by_file = defaultdict(set)
    for ev in events:
        bt = ev["best"]["t"]
        fr = min(ev["frames"], key=lambda f: abs(f["t"] - bt))
        ev["_frame"] = fr
        by_file[(fr["date"], fr["file"])].add(fr["k"])
    tiles = {}
    for (date, name), ks in by_file.items():
        frames = decode_keyframes(date, name, ks, every=12 if run.startswith("dense") else 0)
        for ev in events:
            fr = ev["_frame"]
            if (fr["date"], fr["file"]) != (date, name) or fr["k"] not in frames:
                continue
            half = frames[fr["k"]][ev["half"] * HALF_H : (ev["half"] + 1) * HALF_H]
            tile = crop_with_context(half, ev["best"]["box"])
            label1 = f"{ev['id']} {datetime.fromtimestamp(ev['t_start']).strftime('%H:%M:%S')} {'top' if ev['half'] == 0 else 'bot'}"
            label2 = f"{ev['best']['cls']} {ev['best']['conf']:.2f} {ev['best']['model']} n={len(ev['frames'])}"
            for i, text in enumerate((label1, label2)):
                cv2.putText(tile, text, (4, 16 + i * 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 0), 3, cv2.LINE_AA)
                cv2.putText(tile, text, (4, 16 + i * 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1, cv2.LINE_AA)
            tiles[ev["id"]] = tile

    # Листы 4x4
    ids = [ev["id"] for ev in events if ev["id"] in tiles]
    for s in range(0, len(ids), 16):
        chunk = ids[s : s + 16]
        sheet = np.zeros((4 * 320, 4 * 320, 3), np.uint8)
        for i, eid in enumerate(chunk):
            r, c = divmod(i, 4)
            sheet[r * 320 : (r + 1) * 320, c * 320 : (c + 1) * 320] = tiles[eid]
        cv2.imwrite(str(out_dir / "sheets" / f"sheet_{s // 16:03d}.jpg"), sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
    print(f"Листов: {(len(ids) + 15) // 16} → {out_dir / 'sheets'}")


def cmd_static(run: str) -> None:
    """Ищет места, где модели «видят» животное почти постоянно (статичные объекты)."""
    rows = load_rows(run)
    cells = defaultdict(int)
    total = defaultdict(int)
    for r in rows:
        total[r["half"]] += 1
        for model in r["dets"]:
            for d in animal_dets(r, model, 0.25):
                cx, cy = (d[2] + d[4]) / 2, (d[3] + d[5]) / 2
                cells[(model, r["half"], ANIMALS[d[0]], int(cx // 96), int(cy // 96))] += 1
    print("Места с детекцией в >2% кадров (кандидаты в статичные ложные срабатывания):")
    for key, n in sorted(cells.items(), key=lambda kv: -kv[1]):
        share = n / total[key[1]]
        if share < 0.02:
            break
        print(f"  {key}: {n} кадров ({share:.1%})")


def simulate(rows, model, thresholds, confirm_hits, confirm_window, cooldown_sec, motion_min=None, static_after=300.0,
             max_idle_sec=15.0):
    """
    Моделирует серверный AnimalFrameMonitor на последовательности кадров каждой половины.

    Та же логика, что в animal_alerts.py: пропуск сети без движения, фильтр статичных
    объектов, подтверждение по месту (boxes_near) и пауза по классу.
    Возвращает список тревог (время, половина, классы) и число запусков сети.
    """
    import sys
    sys.path.insert(0, str(ROOT))
    from animal_alerts import StaticObjectFilter, boxes_near
    from animal_detector import Detection

    alerts = []
    inferences = 0
    for half in (0, 1):
        history = []
        last_alert = {}
        static = StaticObjectFilter(static_after) if static_after else None
        last_inference = None
        for r in (x for x in rows if x["half"] == half):
            recent = history[-confirm_window:]
            # Как MotionGate + max_idle_sec: без движения сеть не запускается, кроме контрольной проверки
            idle_due = last_inference is None or r["t"] - last_inference >= max_idle_sec
            if (motion_min is not None and r.get("changed") is not None and r["changed"] < motion_min
                    and not any(recent) and not idle_due):
                history.append(())
                continue
            last_inference = r["t"]
            inferences += 1
            dets = [
                Detection(ANIMALS[d[0]], d[1], tuple(d[2:6]), str(half))
                for d in r["dets"].get(model, [])
                if d[0] in ANIMALS and d[1] >= thresholds.get(ANIMALS[d[0]], thresholds["default"])
            ]
            if static is not None and dets:
                dets = static.update(dets, r["t"])
            history.append(tuple(dets))
            window = history[-confirm_window:]
            # Как в AnimalFrameMonitor: подтверждение по месту без учёта класса, общая пауза
            confirmed = [d.class_name for d in dets
                         if sum(any(boxes_near(p.box, d.box) for p in past) for past in window) >= confirm_hits]
            ready = confirmed if confirmed and ("any" not in last_alert or r["t"] - last_alert["any"] >= cooldown_sec) else []
            if ready:
                last_alert["any"] = r["t"]
                alerts.append({"t": r["t"], "half": half, "classes": ready})
    return alerts, inferences


def cmd_eval(run: str) -> None:
    """Считает качество конфигураций по ручной разметке событий."""
    out_dir = OUT / "analysis" / run
    events = {e["id"]: e for e in json.loads((out_dir / "events.json").read_text())}
    labels = json.loads((out_dir / "labels.json").read_text())
    rows = load_rows(run)
    real = {eid: lab for eid, lab in labels.items() if lab not in ("fp", "?")}
    hours = (max(r["t"] for r in rows) - min(r["t"] for r in rows)) / 3600
    print(f"Часов: {hours:.1f}, размечено событий: {len(labels)}, реальных животных: {len(real)}")

    def event_of(alert):
        """Находит размеченное событие, в которое попала тревога."""
        for eid, ev in events.items():
            if ev["half"] == alert["half"] and ev["t_start"] - 1 <= alert["t"] <= ev["t_end"] + 1:
                return eid
        return None

    models = sorted({m for r in rows[:50] for m in r["dets"]})
    print(f"{'модель':10} {'порог':>5} {'подтв':>5} {'движ':>6} | {'поймано':>8} {'ложных':>6} {'сеть %':>6}")
    for model in models:
        for thr in (0.25, 0.35, 0.45, 0.55):
            for hits, window in ((1, 1), (2, 3)):
                for motion in (None, 0.002):
                    alerts, inf = simulate(rows, model, {"default": thr}, hits, window, 120, motion)
                    caught, false = set(), 0
                    for a in alerts:
                        eid = event_of(a)
                        if eid in real:
                            caught.add(eid)
                        else:
                            false += 1
                    print(f"{model:10} {thr:5.2f} {hits}/{window:<3} {str(motion):>6} | "
                          f"{len(caught):3}/{len(real):<4} {false:6} {inf / len(rows) * 100:6.0f}")


def main() -> None:
    """Точка входа: выбор подкоманды."""
    parser = argparse.ArgumentParser()
    parser.add_argument("cmd", choices=["events", "static", "eval"])
    parser.add_argument("--run", default="day1")
    args = parser.parse_args()
    {"events": cmd_events, "static": cmd_static, "eval": cmd_eval}[args.cmd](args.run)


if __name__ == "__main__":
    main()
