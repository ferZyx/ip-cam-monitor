import unittest

import cv2
import numpy as np

from animal_alerts import AnimalFrameMonitor, MotionGate, format_animal_alert_text
from animal_detector import Detection
from yellow_box_alerts import FrameSnapshot

CAT = Detection("cat", 0.82, (10, 10, 60, 60), "top")
BIRD = Detection("bird", 0.55, (100, 100, 120, 120), "bottom")


class Frames:
    """Поставщик кадров с растущим номером."""

    def __init__(self, image=None):
        """image — кадр, который будет отдаваться каждый раз."""
        self.count = 0
        self.image = image if image is not None else np.full((240, 320, 3), 90, dtype=np.uint8)

    def __call__(self):
        """Возвращает следующий снимок."""
        self.count += 1
        return FrameSnapshot(self.count, None, self.image)


def make_monitor(results, clock, enqueued, **kwargs):
    """Создаёт монитор с детектором, отдающим результаты из списка по очереди."""
    seq = list(results)
    return AnimalFrameMonitor(
        frame_provider=kwargs.pop("frames", Frames()),
        alert_queue=enqueued.append,
        detector=lambda image: seq.pop(0) if seq else [],
        clock=lambda: clock[0],
        sleeper=lambda s: None,
        **kwargs,
    )


class AnimalFrameMonitorTests(unittest.TestCase):
    """Проверяет подтверждение, паузы и отправку тревог о животных."""

    def test_single_detection_is_not_enough(self):
        """Тревога только после 2 находок из 3 проверок."""
        enqueued, clock = [], [100.0]
        monitor = make_monitor([[CAT], [], [CAT]], clock, enqueued)

        self.assertFalse(monitor.run_once())
        self.assertFalse(monitor.run_once())
        self.assertTrue(monitor.run_once())

        self.assertEqual(len(enqueued), 1)
        self.assertIn("кошка", enqueued[0].text)
        photo = cv2.imdecode(np.frombuffer(enqueued[0].photo_bytes, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(photo.shape, (240, 320, 3))

    def test_cooldown_is_per_class(self):
        """Кот после тревоги молчит паузу, но новая птица сообщается сразу."""
        enqueued, clock = [], [100.0]
        monitor = make_monitor(
            [[CAT], [CAT], [CAT], [CAT, BIRD], [CAT, BIRD]], clock, enqueued, alert_min_interval_sec=60
        )
        results = []
        for _ in range(5):
            results.append(monitor.run_once())
            clock[0] += 1
        self.assertEqual(results, [False, True, False, False, True])
        self.assertIn("птица", enqueued[1].text.splitlines()[0])
        self.assertNotIn("кошка", enqueued[1].text.splitlines()[0])

        clock[0] += 120
        monitor._detector = lambda image: [CAT]
        self.assertTrue(monitor.run_once())

    def test_same_frame_is_checked_once(self):
        """Повтор того же номера кадра не запускает детекцию."""
        enqueued, clock = [], [100.0]
        snap = FrameSnapshot(7, None, np.zeros((10, 10, 3), dtype=np.uint8))
        calls = []
        monitor = AnimalFrameMonitor(
            frame_provider=lambda: snap, alert_queue=enqueued.append,
            detector=lambda image: calls.append(1) or [], clock=lambda: clock[0], sleeper=lambda s: None,
        )
        monitor.run_once()
        monitor.run_once()
        self.assertEqual(len(calls), 1)

    def test_motion_gate_skips_static_scene_but_rechecks_periodically(self):
        """На статичной сцене сеть не запускается, кроме контрольной проверки раз в max_idle_sec."""
        enqueued, clock = [], [100.0]
        calls = []
        monitor = AnimalFrameMonitor(
            frame_provider=Frames(), alert_queue=enqueued.append,
            detector=lambda image: calls.append(1) or [],
            motion_gate=MotionGate(), max_idle_sec=10,
            clock=lambda: clock[0], sleeper=lambda s: None,
        )
        for _ in range(12):
            monitor.run_once()
            clock[0] += 1
        # Первая проверка (нет предыдущего кадра) + контрольная через 10 секунд
        self.assertEqual(len(calls), 2)
        self.assertEqual(monitor.stats["skipped_static"], 10)


class MotionGateTests(unittest.TestCase):
    """Проверяет детектор движения."""

    def test_detects_new_object(self):
        """Появление объекта в одной из половин считается движением."""
        gate = MotionGate()
        frame = np.full((480, 640, 3), 80, dtype=np.uint8)
        self.assertTrue(gate.has_motion(frame))  # первый кадр
        self.assertFalse(gate.has_motion(frame.copy()))
        moved = frame.copy()
        cv2.rectangle(moved, (300, 300), (360, 360), (255, 255, 255), -1)
        self.assertTrue(gate.has_motion(moved))


class AlertTextTests(unittest.TestCase):
    """Проверяет подпись тревоги."""

    def test_text_lists_new_classes_and_all_detections(self):
        """В заголовке новые классы, ниже все находки с камерой."""
        text = format_animal_alert_text(["bird"], [CAT, BIRD])
        self.assertTrue(text.startswith("🐾 Обнаружено: птица"))
        self.assertIn("кошка 0.82 (верхняя камера)", text)
        self.assertIn("птица 0.55 (нижняя камера)", text)


if __name__ == "__main__":
    unittest.main()
