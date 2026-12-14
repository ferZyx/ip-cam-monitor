# Модели детекции животных

Две модели, обе в git не хранятся (экспортируются локально скриптом `experiments/export_animal_model.py`):

| Файл | Где работает | Модель | Цена |
|---|---|---|---|
| `models/animals_hq.mlpackage` | нативный сервис `detector_service.py` на Mac (Neural Engine) | yolo26x, вход 736x1280 | ~65 мс на половину кадра, ~7 мс CPU |
| `models/animals.onnx` | сервер в Docker, CPU (запасной вариант) | yolo26n, вход 384x640 | ~17 мс на половину кадра CPU |

Точная модель на суточной записи камеры ночью нашла кошку размером ~40x55 px и не дала ложных
срабатываний на снег в ИК-подсветке; лёгкие модели кошку не видят и путают снежинки с птицами.

Экспорт ONNX (любое окружение с ultralytics):

```bash
python -m venv experiments/output/venv-yolo
experiments/output/venv-yolo/bin/pip install ultralytics onnx onnxslim
experiments/output/venv-yolo/bin/python experiments/export_animal_model.py --weights yolo26n.pt
```

Экспорт CoreML (нужен torch 2.5 — с новее coremltools не конвертирует):

```bash
python3.12 -m venv experiments/output/venv-coreml
experiments/output/venv-coreml/bin/pip install "torch==2.5.1" "torchvision==0.20.1" ultralytics "coremltools>=8.1" "numpy<2.3"
experiments/output/venv-coreml/bin/python experiments/export_animal_model.py --format coreml --weights yolo26x.pt --height 736 --width 1280
```

Docker-образ копирует `models/`, кроме `animals_hq.*` (см. `.dockerignore`).
Веса YOLO от Ultralytics распространяются под лицензией AGPL-3.0.
