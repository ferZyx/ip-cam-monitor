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
        with mock.patch.object(server, "ANIMAL_MODEL_PATH", "/nonexistent/model.onnx"):
            self.assertIsNone(server.start_animal_alerts(queue))

    def test_unknown_class_disables_detection(self):
        """Опечатка в ANIMAL_CLASSES выключает детекцию с предупреждением, а не роняет сервер."""
        with mock.patch.object(server, "ANIMAL_CLASSES", "cat,unicorn"):
            self.assertIsNone(server.start_animal_alerts(mock.Mock()))


if __name__ == "__main__":
    unittest.main()
