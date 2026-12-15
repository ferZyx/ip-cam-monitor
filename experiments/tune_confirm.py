"""
Подбор подтверждения тревог на плотном суточном прогоне прод-модели (dense_hq).

Тревогу запускает детекция >= t_high, а подтвердить её могут детекции >= t_low
рядом с тем же местом в confirm_hits из confirm_window проверок. Оценка по
«появлениям» животных (размеченные события, склеенные с разрывом до 5 минут).

Запуск: experiments/output/venv-yolo/bin/python experiments/tune_confirm.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments"))

from animal_alerts import StaticObjectFilter, boxes_near  # noqa: E402
from animal_detector import Detection  # noqa: E402
from yolo_day_analyze import ANIMALS, OUT, load_rows  # noqa: E402


def simulate(rows, t_high, t_low, hits, window, cooldown=120.0, motion_min=0.001, max_idle=15.0, static_after=300.0):
    """Моделирует монитор с двумя порогами; возвращает тревоги и долю запусков сети."""
    alerts, inferences = [], 0
    last_alert = None
    per_half = {0: [], 1: []}
    for r in rows:
        per_half[r["half"]].append(r)
    states = {h: {"history": [], "last_inf": None, "static": StaticObjectFilter(static_after)} for h in (0, 1)}
    # Общая пауза на обе камеры: идём по времени
    for r in sorted(rows, key=lambda x: x["t"]):
        st = states[r["half"]]
        recent = st["history"][-window:]
        idle_due = st["last_inf"] is None or r["t"] - st["last_inf"] >= max_idle
        if (motion_min is not None and r.get("changed") is not None and r["changed"] < motion_min
                and not any(recent) and not idle_due):
            st["history"].append(())
            continue
        st["last_inf"] = r["t"]
        inferences += 1
        dets = [Detection(ANIMALS[d[0]], d[1], tuple(d[2:6]), str(r["half"]))
                for d in r["dets"]["hq"] if d[0] in ANIMALS and d[1] >= t_low]
        if dets:
            dets = st["static"].update(dets, r["t"])
        st["history"].append(tuple(dets))
        win = st["history"][-window:]
        confirmed = [d for d in dets if d.confidence >= t_high
                     and sum(any(boxes_near(p.box, d.box) for p in past) for past in win) >= hits]
        if confirmed and (last_alert is None or r["t"] - last_alert >= cooldown):
            last_alert = r["t"]
            alerts.append({"t": r["t"], "half": r["half"]})
    return alerts, inferences / len(rows)


def main() -> None:
    """Перебирает параметры и печатает пойманные появления и ложные тревоги."""
    d = OUT / "analysis" / "dense_hq"
    events = {e["id"]: e for e in json.loads((d / "events.json").read_text())}
    labels = json.loads((d / "labels.json").read_text())
    real = sorted((e for eid, e in events.items() if labels.get(eid) != "fp"), key=lambda e: e["t_start"])
    # Появления: реальные события обеих камер с разрывом не больше 5 минут
    episodes = []
    for e in real:
        if episodes and e["t_start"] - episodes[-1]["t_end"] <= 300:
            episodes[-1]["t_end"] = max(episodes[-1]["t_end"], e["t_end"])
            episodes[-1]["ids"].append(e["id"])
        else:
            episodes.append({"t_start": e["t_start"], "t_end": e["t_end"], "ids": [e["id"]]})
    rows = load_rows("dense_hq")
    hours = (rows[-1]["t"] - rows[0]["t"]) / 3600 if rows else 0
    print(f"Часов: {hours:.1f}, появлений животных: {len(episodes)}")
    print("t_high t_low подтв  движ   | появл. ложных сеть%")
    for t_high in (0.25, 0.3):
        for t_low in (0.1, 0.15, 0.2, 0.25):
            for hits, window in ((1, 1), (2, 3), (2, 5), (3, 5)):
                if hits == 1 and t_low != t_high:
                    continue
                for motion in (0.001, None):
                    alerts, share = simulate(rows, t_high, t_low, hits, window, motion_min=motion)
                    caught = {i for i, ep in enumerate(episodes)
                              for a in alerts if ep["t_start"] - 5 <= a["t"] <= ep["t_end"] + 5}
                    false = sum(1 for a in alerts if not any(ep["t_start"] - 5 <= a["t"] <= ep["t_end"] + 5 for ep in episodes))
                    print(f"{t_high:5.2f} {t_low:5.2f} {hits}/{window:<3} {str(motion):6} | {len(caught):3}/{len(episodes)} {false:5} {share * 100:5.0f}")


if __name__ == "__main__":
    main()
