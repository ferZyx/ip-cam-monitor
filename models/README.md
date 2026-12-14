# Модели детекции животных

Сервер ищет ONNX-модель по пути `ANIMAL_MODEL_PATH` (по умолчанию `models/animals.onnx`).
Файлы `*.onnx` в git не хранятся: модель экспортируется локально скриптом
`experiments/export_animal_model.py` (нужен `ultralytics`, только для экспорта —
серверу хватает `onnxruntime`).

```bash
python -m venv experiments/output/venv-yolo
experiments/output/venv-yolo/bin/pip install ultralytics onnx onnxslim
experiments/output/venv-yolo/bin/python experiments/export_animal_model.py --weights yolo11n.pt
```

Docker-образ копирует папку `models/` целиком, поэтому модель нужно экспортировать до `docker compose build`.
Веса YOLO от Ultralytics распространяются под лицензией AGPL-3.0.
