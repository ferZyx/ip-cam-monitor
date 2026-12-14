"""
Экспорт YOLO-модели в ONNX для серверной детекции животных (models/animals.onnx).

Вход фиксированный 384x640: половина кадра камеры 2304x1296 вписывается в него
почти без полей, поэтому сеть считает на ~40% меньше пикселей, чем при 640x640.

Запуск (окружение с ultralytics, например experiments/output/venv-yolo):
  experiments/output/venv-yolo/bin/python experiments/export_animal_model.py --weights yolo11n.pt
"""

import argparse
import shutil
from pathlib import Path

from ultralytics import YOLO

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    """Экспортирует веса в ONNX с фиксированным входом и кладёт в models/."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--weights", default="yolo11n.pt", help="Файл весов или имя модели ultralytics")
    parser.add_argument("--height", type=int, default=384)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--out", default=str(ROOT / "models" / "animals.onnx"))
    args = parser.parse_args()

    weights = Path(args.weights)
    if not weights.exists() and (ROOT / "experiments" / "output" / "models" / weights.name).exists():
        weights = ROOT / "experiments" / "output" / "models" / weights.name
    exported = YOLO(str(weights)).export(
        format="onnx", imgsz=(args.height, args.width), simplify=True, dynamic=False, opset=17,
    )
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(exported, args.out)
    print(f"Модель сохранена: {args.out}")


if __name__ == "__main__":
    main()
