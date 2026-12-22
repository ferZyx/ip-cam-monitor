import unittest

import cv2
import numpy as np

from animal_alerts import (
    AnimalFrameMonitor,
    GroupRules,
    MotionGate,
    StaticObjectFilter,
    box_iou,
    format_animal_alert_text,
)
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

    def test_scattered_detections_do_not_confirm(self):
        """«Птицы» в разных концах кадра (снежинки в ИК) не подтверждают друг друга."""
        enqueued, clock = [], [100.0]
        flakes = [[Detection("bird", 0.6, (x, 50, x + 30, 80), "top")] for x in (10, 400, 900, 1500, 2000)]
        monitor = make_monitor(flakes, clock, enqueued)
        for _ in range(5):
            self.assertFalse(monitor.run_once())
        self.assertEqual(enqueued, [])

    def test_moving_animal_confirms(self):
        """Кот, сместившийся на полкорпуса, подтверждается."""
        enqueued, clock = [], [100.0]
        steps = [[Detection("cat", 0.7, (100 + i * 30, 100, 160 + i * 30, 160), "top")] for i in range(2)]
        monitor = make_monitor(steps, clock, enqueued)
        self.assertFalse(monitor.run_once())
        self.assertTrue(monitor.run_once())

    def test_weak_detections_support_but_do_not_trigger(self):
        """Слабая находка рядом подтверждает сильную, но сама тревогу не запускает."""
        enqueued, clock = [], [100.0]
        weak = Detection("cat", 0.15, CAT.box, "top")
        monitor = make_monitor([[weak], [weak], [weak], [CAT]], clock, enqueued, min_confidence=0.25)
        self.assertFalse(monitor.run_once())
        self.assertFalse(monitor.run_once())
        self.assertFalse(monitor.run_once())
        self.assertTrue(monitor.run_once())

    def test_person_only_in_allowed_region_and_own_cooldown(self):
        """Человек учитывается только на верхней камере и не попадает под паузу кошки."""
        enqueued, clock = [], [100.0]
        person_top = Detection("person", 0.8, (500, 100, 560, 260), "top")
        person_bottom = Detection("person", 0.9, (500, 1500, 560, 1660), "bottom")
        monitor = make_monitor(
            [[CAT, person_bottom], [CAT, person_bottom], [person_top], [person_top]],
            clock, enqueued, class_regions={"person": {"top"}},
        )
        results = []
        for _ in range(4):
            results.append(monitor.run_once())
            clock[0] += 1
        self.assertEqual(results, [False, True, False, True])
        self.assertNotIn("человек", enqueued[0].text)
        self.assertTrue(enqueued[1].text.startswith("🚶 Обнаружено: человек"))

    def test_person_does_not_confirm_animal(self):
        """Человек и кошка в одном месте не подтверждают друг друга."""
        enqueued, clock = [], [100.0]
        person_here = Detection("person", 0.8, CAT.box, "top")
        monitor = make_monitor([[person_here], [CAT]], clock, enqueued)
        self.assertFalse(monitor.run_once())
        self.assertFalse(monitor.run_once())

    def test_person_needs_stricter_rules(self):
        """Человеку нужны 3 подтверждения подряд и порог выше, животному хватает двух."""
        enqueued, clock = [], [100.0]
        person = Detection("person", 0.6, (100, 20, 130, 90), "top")
        weak = Detection("person", 0.35, person.box, "top")
        rules = {"person_rules": GroupRules(3, 3), "min_confidence": 0.25, "class_min_confidence": {"person": 0.4}}
        monitor = make_monitor([[person], [person], [], [person], [person], [person]], clock, enqueued, **rules)
        self.assertEqual([monitor.run_once() for _ in range(6)], [False] * 5 + [True])

        monitor = make_monitor([[weak]] * 4, clock, enqueued, **rules)
        self.assertFalse(any([monitor.run_once() for _ in range(4)]))

    def test_tiny_person_is_ignored(self):
        """Ворона вдали, похожая на человека, отсеивается по высоте; животных это не касается."""
        enqueued, clock = [], [100.0]
        rules = GroupRules(3, 3, min_height=0.05)  # половина кадра 120 px → минимум 6 px
        crow = Detection("person", 0.9, (10, 10, 14, 15), "top")
        monitor = make_monitor([[crow]] * 4, clock, enqueued, person_rules=rules)
        self.assertFalse(any([monitor.run_once() for _ in range(4)]))
        small_cat = Detection("cat", 0.9, crow.box, "top")
        monitor = make_monitor([[small_cat]] * 2, clock, enqueued, person_rules=rules)
        self.assertTrue([monitor.run_once() for _ in range(2)][-1])

    def test_unreliable_class_is_reported_as_animal(self):
        """Медведь во дворе — это «животное», а если рядом голосовала кошка, то кошка."""
        enqueued, clock = [], [100.0]
        bear = Detection("bear", 0.3, CAT.box, "top")
        monitor = make_monitor([[bear], [bear]], clock, enqueued)
        monitor.run_once()
        self.assertTrue(monitor.run_once())
        self.assertIn("Обнаружено: животное", enqueued[0].text)
        self.assertNotIn("медведь", enqueued[0].text)

        monitor = make_monitor([[CAT], [bear]], clock, enqueued)
        monitor.run_once()
        self.assertTrue(monitor.run_once())
        self.assertIn("Обнаружено: кошка", enqueued[1].text)

    def test_animal_matching_yellow_box_is_a_person(self):
        """«Медведь» в жёлтой рамке камеры тревоги не даёт, кошка у ног человека — даёт."""
        enqueued, clock = [], [100.0]
        yellow = lambda image: {"boxes": [[100, 100, 40, 110]]}  # noqa: E731
        bear = Detection("bear", 0.4, (102, 104, 138, 208), "bottom")
        monitor = make_monitor([[bear]] * 3, clock, enqueued, yellow_box_detector=yellow)
        self.assertFalse(any([monitor.run_once() for _ in range(3)]))
        self.assertGreater(monitor.stats["people_as_animals"], 0)

        cat = Detection("cat", 0.6, (110, 185, 135, 208), "bottom")
        monitor = make_monitor([[cat]] * 2, clock, enqueued, yellow_box_detector=yellow)
        self.assertTrue([monitor.run_once() for _ in range(2)][-1])

    def test_animal_where_person_was_seen_is_a_person(self):
        """Рамка камеры мигнула, но модель только что видела тут человека — тревоги о животном нет."""
        enqueued, clock = [], [100.0]
        box = (102, 130, 138, 230)
        person, bear = Detection("person", 0.6, box, "bottom"), Detection("bear", 0.45, box, "bottom")
        monitor = make_monitor([[person], [bear], [bear]], clock, enqueued, class_regions={"person": {"top"}})
        self.assertFalse(any([monitor.run_once() for _ in range(3)]))

        # Слабое сомнение модели «может, человек» уверенную собаку не глушит
        doubt, dog = Detection("person", 0.15, box, "bottom"), Detection("dog", 0.8, box, "bottom")
        monitor = make_monitor([[doubt, dog], [doubt, dog]], clock, enqueued, class_regions={"person": {"top"}})
        self.assertTrue([monitor.run_once() for _ in range(2)][-1])

    def test_cooldown_is_shared_between_classes(self):
        """После тревоги о коте пауза действует на все классы, потом тревога снова возможна."""
        enqueued, clock = [], [100.0]
        monitor = make_monitor([[CAT], [CAT], [CAT, BIRD], [CAT, BIRD]], clock, enqueued, alert_min_interval_sec=60)
        results = []
        for _ in range(4):
            results.append(monitor.run_once())
            clock[0] += 1
        self.assertEqual(results, [False, True, False, False])

        clock[0] += 120
        monitor._detector = lambda image: [CAT]
        self.assertTrue(monitor.run_once())

    def test_class_flicker_confirms_with_voted_label(self):
        """Кошка, которую модель в одном кадре назвала собакой, подтверждается как кошка."""
        enqueued, clock = [], [100.0]
        dog_same_place = Detection("dog", 0.3, CAT.box, "top")
        monitor = make_monitor([[CAT], [dog_same_place]], clock, enqueued)
        self.assertFalse(monitor.run_once())
        self.assertTrue(monitor.run_once())
        self.assertTrue(enqueued[0].text.startswith("🐾 Обнаружено: кошка"))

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


class StaticObjectFilterTests(unittest.TestCase):
    """Проверяет отсев «вечных» детекций на одном месте."""

    def test_object_in_same_place_becomes_static(self):
        """Пень, который модель считает собакой, перестаёт проходить через 5 минут."""
        filt = StaticObjectFilter(static_after_sec=300)
        stump = Detection("dog", 0.6, (100, 100, 200, 180), "top")
        self.assertEqual(filt.update([stump], 0), [stump])
        self.assertEqual(filt.update([stump], 299), [stump])
        self.assertEqual(filt.update([stump], 301), [])

    def test_moving_animal_is_never_static(self):
        """Кот, который ходит по двору, всё время проходит фильтр."""
        filt = StaticObjectFilter(static_after_sec=10)
        for t in range(0, 60, 2):
            cat = Detection("cat", 0.8, (t * 20, 100, t * 20 + 60, 160), "top")
            self.assertEqual(filt.update([cat], t), [cat])

    def test_forgotten_object_starts_over(self):
        """После долгого отсутствия объект на том же месте снова считается новым."""
        filt = StaticObjectFilter(static_after_sec=300, forget_after_sec=600)
        stump = Detection("dog", 0.6, (100, 100, 200, 180), "top")
        filt.update([stump], 0)
        self.assertEqual(filt.update([stump], 400), [])
        self.assertEqual(filt.update([stump], 1100), [stump])

    def test_scene_object_is_remembered_after_long_gap(self):
        """Шина, виденная много минут, молчит и через часы, как бы модель её ни назвала."""
        filt = StaticObjectFilter(static_after_sec=300, memory_sec=86400, static_minutes=10)
        tyre = Detection("bird", 0.5, (100, 100, 200, 140), "bottom")
        for t in range(0, 700, 30):
            filt.update([tyre], t)
        self.assertEqual(filt.update([Detection("bear", 0.5, tyre.box, "bottom")], 20000), [])
        # Дольше memory_sec не видели — место снова обычное
        self.assertEqual(filt.update([tyre], 20000 + 86401), [tyre])

    def test_short_visits_do_not_mute_place(self):
        """Кошка, приседавшая у двери несколько раз за день, не выключает там тревоги."""
        filt = StaticObjectFilter()
        cat = Detection("cat", 0.8, (100, 100, 160, 160), "bottom")
        for visit in range(5):
            self.assertEqual(filt.update([cat], visit * 3600), [cat])

    def test_passing_animal_does_not_reset_scene_object(self):
        """Кошка, прошедшая вплотную к шине, не сбивает память о шине."""
        filt = StaticObjectFilter(static_after_sec=300)
        tyre = Detection("bird", 0.5, (100, 100, 200, 140), "bottom")
        filt.update([tyre], 0)
        filt.update([Detection("cat", 0.8, (120, 90, 220, 140), "bottom")], 200)
        self.assertEqual(filt.update([tyre], 301), [])

    def test_monitor_does_not_alert_on_static_object_again(self):
        """Статичный объект даёт одну тревогу, а не по одной на каждый cooldown."""
        enqueued, clock = [], [0.0]
        stump = Detection("dog", 0.6, (100, 100, 200, 180), "top")
        monitor = make_monitor(
            [[stump]] * 1000, clock, enqueued, alert_min_interval_sec=120,
            static_filter=StaticObjectFilter(static_after_sec=300),
        )
        for _ in range(900):
            monitor.run_once()
            clock[0] += 1
        self.assertEqual(len(enqueued), 3)  # 1 с, 121 с, 241 с — дальше объект статичный
        self.assertGreater(monitor.stats["static_objects"], 0)

    def test_box_iou(self):
        """IoU одинаковых боксов 1, непересекающихся 0."""
        self.assertEqual(box_iou((0, 0, 10, 10), (0, 0, 10, 10)), 1.0)
        self.assertEqual(box_iou((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)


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

    def test_text_lists_all_detections(self):
        """В заголовке все найденные классы, ниже находки с камерой."""
        text = format_animal_alert_text([CAT, BIRD])
        self.assertTrue(text.startswith("🐾 Обнаружено: кошка, птица"))
        self.assertIn("кошка 0.82 (верхняя камера)", text)
        self.assertIn("птица 0.55 (нижняя камера)", text)


if __name__ == "__main__":
    unittest.main()
