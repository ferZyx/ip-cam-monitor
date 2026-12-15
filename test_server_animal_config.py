import unittest
from unittest import mock

import server


class ServerAnimalConfigTests(unittest.TestCase):
    """Проверяет конфигурацию детекции животных на сервере."""

    def test_parse_class_thresholds(self):
        """Пороги по классам разбираются из строки, мусор пропускается."""
        self.assertEqual(
            server.parse_class_thresholds("bird:0.35, Dog:0.6,bad,cat:x"),
            {"bird": 0.35, "dog": 0.6},
        )
        self.assertEqual(server.parse_class_thresholds(""), {})

    def test_missing_model_does_not_break_server(self):
        """Без файла модели монитор не запускается, сервер работает дальше."""
        queue = mock.Mock()
        # ANIMAL_DETECTOR_URL обнуляем: тест не должен зависеть от локального .env
        with mock.patch.object(server, "ANIMAL_MODEL_PATH", "/nonexistent/model.onnx"), \
                mock.patch.object(server, "ANIMAL_DETECTOR_URL", ""):
            self.assertIsNone(server.start_animal_alerts(queue))

    def test_remote_detector_is_used_when_url_set(self):
        """С ANIMAL_DETECTOR_URL монитор работает через сервис, без локальной модели."""
        queue = mock.Mock()
        with mock.patch.object(server, "ANIMAL_DETECTOR_URL", "http://127.0.0.1:1/detect"), \
                mock.patch.object(server.AnimalFrameMonitor, "start") as start:
            monitor = server.start_animal_alerts(queue)
        self.assertIsNotNone(monitor)
        start.assert_called_once()
        self.assertIsInstance(monitor._detector.__self__, server.RemoteDetector)

    def test_person_regions_add_person_class(self):
        """PERSON_ALERT_REGIONS добавляет класс person и ограничивает его областями."""
        with mock.patch.object(server, "ANIMAL_DETECTOR_URL", "http://127.0.0.1:1/detect"), \
                mock.patch.object(server, "PERSON_ALERT_REGIONS", ["top"]), \
                mock.patch.object(server.AnimalFrameMonitor, "start"):
            monitor = server.start_animal_alerts(mock.Mock())
        self.assertIn("person", monitor._detector.__self__.classes)
        self.assertEqual(monitor._class_regions, {"person": {"top"}})

    def test_unknown_class_disables_detection(self):
        """Опечатка в ANIMAL_CLASSES выключает детекцию с предупреждением, а не роняет сервер."""
        with mock.patch.object(server, "ANIMAL_CLASSES", "cat,unicorn"):
            self.assertIsNone(server.start_animal_alerts(mock.Mock()))


if __name__ == "__main__":
    unittest.main()
