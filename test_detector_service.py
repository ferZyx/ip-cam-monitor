import io
import json
import unittest

import cv2
import numpy as np

from animal_detector import Detection, RemoteDetector, detections_from_json, detections_to_json
from detector_service import create_app, filter_detections

CAT = Detection("cat", 0.8, (100, 200, 160, 260), "bottom")
BIRD = Detection("bird", 0.3, (10, 20, 30, 40), "top")
BOAT = Detection("boat", 0.9, (0, 0, 50, 50), "top")


class FakeDetector:
    """Детектор, возвращающий заданные находки и запоминающий размер кадра."""

    input_hw = (736, 1280)

    def __init__(self, found):
        """found — список Detection, который вернёт detect()."""
        self.found = found
        self.shapes = []

    def detect(self, image):
        """Запоминает размер кадра и возвращает заданные находки."""
        self.shapes.append(image.shape)
        return list(self.found)


class FakeResponse(io.BytesIO):
    """Ответ urlopen с поддержкой with."""

    def __enter__(self):
        """Возвращает себя."""
        return self

    def __exit__(self, *args):
        """Ничего не делает."""
        return False


def jpeg(h, w):
    """Кодирует пустой кадр h x w в JPEG."""
    return cv2.imencode(".jpg", np.zeros((h, w, 3), np.uint8))[1].tobytes()


class DetectorServiceTests(unittest.TestCase):
    """Проверяет HTTP-сервис детекции."""

    def test_detect_filters_by_request_params(self):
        """Сервис отдаёт только запрошенные классы с порогами клиента."""
        detector = FakeDetector([CAT, BIRD, BOAT])
        client = create_app(detector).test_client()
        params = {"classes": ["cat", "bird"], "min_confidence": 0.5, "class_min_confidence": {"bird": 0.25}}
        resp = client.post("/detect", data=jpeg(1440, 1280), headers={"X-Detect-Params": json.dumps(params)})

        self.assertEqual(resp.status_code, 200)
        names = [d["class_name"] for d in resp.get_json()["detections"]]
        self.assertEqual(names, ["cat", "bird"])
        self.assertEqual(detector.shapes, [(1440, 1280, 3)])

    def test_bad_image_and_health(self):
        """Битый JPEG — 400, /health считает запросы."""
        client = create_app(FakeDetector([])).test_client()
        self.assertEqual(client.post("/detect", data=b"nope").status_code, 400)
        health = client.get("/health").get_json()
        self.assertEqual(health["errors"], 1)

    def test_filter_detections_without_class_list(self):
        """Пустой список классов — без фильтра по классам."""
        self.assertEqual(filter_detections([CAT, BOAT], None, 0.5, {}), [CAT, BOAT])


class RemoteDetectorTests(unittest.TestCase):
    """Проверяет клиента сервиса детекции в контейнере."""

    def test_frame_is_downscaled_and_boxes_scaled_back(self):
        """Кадр 2304x2592 уходит как 1280x1440, боксы возвращаются в масштабе 1.8."""
        sent = []

        def opener(req, timeout):
            """Подменяет urlopen: проверяет запрос и отвечает одной детекцией."""
            sent.append(req)
            payload = {"detections": detections_to_json([Detection("cat", 0.7, (100, 100, 150, 140), "bottom")])}
            return FakeResponse(json.dumps(payload).encode())

        remote = RemoteDetector("http://svc/detect", classes=["cat"], opener=opener)
        found = remote.detect(np.zeros((2592, 2304, 3), np.uint8))

        image = cv2.imdecode(np.frombuffer(sent[0].data, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (1440, 1280, 3))
        self.assertEqual(json.loads(sent[0].headers["X-detect-params"])["classes"], ["cat"])
        self.assertEqual(found, [Detection("cat", 0.7, (180, 180, 270, 252), "bottom")])

    def test_service_down_returns_empty(self):
        """Недоступный сервис не роняет монитор."""

        def opener(req, timeout):
            """Имитирует отказ соединения."""
            raise OSError("connection refused")

        remote = RemoteDetector("http://svc/detect", opener=opener)
        self.assertEqual(remote.detect(np.zeros((100, 100, 3), np.uint8)), [])

    def test_json_roundtrip(self):
        """Детекции переживают сериализацию."""
        self.assertEqual(detections_from_json(detections_to_json([CAT, BIRD])), [CAT, BIRD])


if __name__ == "__main__":
    unittest.main()
