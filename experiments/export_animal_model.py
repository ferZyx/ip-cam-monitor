"""
Экспорт YOLO-модели для детекции животных:
  --format onnx   → models/animals.onnx — лёгкая модель для CPU в Docker;
  --format coreml → models/animals_hq.mlpackage — точная модель (yolo26x, вход 736x1280)
                    для нативного сервиса на Neural Engine Mac (detector_service.py).
CoreML-экспорт требует torch<=2.5 и coremltools (отдельное окружение, см. models/README.md).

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
    parser.add_argument("--format", choices=["onnx", "coreml"], default="onnx")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    if args.out is None:
        args.out = str(ROOT / "models" / ("animals_hq.mlpackage" if args.format == "coreml" else "animals.onnx"))

    weights = Path(args.weights)
    if not weights.exists() and (ROOT / "experiments" / "output" / "models" / weights.name).exists():
        weights = ROOT / "experiments" / "output" / "models" / weights.name
    model = YOLO(str(weights))
    if args.format == "coreml":
        # fp16 — формат Neural Engine; raw-голова (без nms) точнее end2end на мелких объектах
        exported = model.export(format="coreml", imgsz=(args.height, args.width), half=True)
    else:
        exported = model.export(format="onnx", imgsz=(args.height, args.width), simplify=True, dynamic=False, opset=17)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    if Path(exported).is_dir():
        shutil.rmtree(args.out, ignore_errors=True)
        shutil.copytree(exported, args.out)
    else:
        shutil.copy(exported, args.out)
    print(f"Модель сохранена: {args.out}")


if __name__ == "__main__":
    main()
