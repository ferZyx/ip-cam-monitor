import unittest

import numpy as np

from animal_detector import (
    COCO_NAMES,
    Detection,
    YoloOnnxDetector,
    draw_detections,
    letterbox,
    parse_classes,
    parse_yolo_output,
    split_regions,
)

CAT = COCO_NAMES.index("cat")
BIRD = COCO_NAMES.index("bird")
BOAT = COCO_NAMES.index("boat")


def raw_output(boxes):
    """Собирает raw-выход YOLO (1, 84, N) из списка (cx, cy, w, h, class_id, score)."""
    out = np.zeros((1, 4 + len(COCO_NAMES), max(1, len(boxes))), dtype=np.float32)
    for i, (cx, cy, w, h, cls, score) in enumerate(boxes):
        out[0, :4, i] = (cx, cy, w, h)
        out[0, 4 + cls, i] = score
    return out


class FakeInput:
    """Описание входа модели как у onnxruntime."""

    def __init__(self, shape):
        """Запоминает имя и форму входа."""
        self.name = "images"
        self.shape = shape


class FakeSession:
    """Сессия onnxruntime, возвращающая заранее заданный выход и запоминающая входы."""

    def __init__(self, output, shape=(1, 3, 384, 640)):
        """output — массив, который вернёт run()."""
        self.output = output
        self.shape = list(shape)
        self.calls = []

    def get_inputs(self):
        """Возвращает описание единственного входа."""
        return [FakeInput(self.shape)]

    def run(self, _names, feeds):
        """Запоминает вход и возвращает заданный выход."""
        self.calls.append(feeds["images"])
        return [self.output]


class ParseYoloOutputTests(unittest.TestCase):
    """Проверяет разбор выхода YOLO в обоих форматах."""

    def test_raw_output_applies_threshold_classes_and_nms(self):
        """Низкая уверенность и чужие классы отбрасываются, дубликаты схлопываются NMS."""
        out = raw_output([
            (100, 100, 40, 40, CAT, 0.9),
            (102, 101, 40, 40, CAT, 0.8),  # дубликат того же кота
            (300, 200, 30, 30, BIRD, 0.2),  # ниже порога
            (500, 300, 50, 50, BOAT, 0.95),  # класс не в списке
        ])
        found = parse_yolo_output(out, 0.3, [CAT, BIRD])
        self.assertEqual(len(found), 1)
        cls, conf, x1, y1, x2, y2 = found[0]
        self.assertEqual(cls, CAT)
        self.assertAlmostEqual(conf, 0.9, places=5)
        self.assertEqual((x1, y1, x2, y2), (80, 80, 120, 120))

    def test_raw_output_keeps_overlapping_boxes_of_different_classes(self):
        """NMS идёт по классам: кот и птица в одном месте не подавляют друг друга."""
        out = raw_output([(100, 100, 40, 40, CAT, 0.9), (100, 100, 40, 40, BIRD, 0.7)])
        self.assertEqual(len(parse_yolo_output(out, 0.3, [CAT, BIRD])), 2)

    def test_end2end_output(self):
        """Формат (1, K, 6) фильтруется только по порогу и классам."""
        out = np.array([[[10, 20, 50, 60, 0.8, CAT], [0, 0, 5, 5, 0.9, BOAT], [0, 0, 0, 0, 0.0, 0]]], dtype=np.float32)
        self.assertEqual(parse_yolo_output(out, 0.3, [CAT]), [(CAT, 0.800000011920929, 10.0, 20.0, 50.0, 60.0)])


class DetectorTests(unittest.TestCase):
    """Проверяет детектор на поддельной сессии onnxruntime."""

    def test_boxes_are_mapped_back_to_full_frame_for_each_half(self):
        """Бокс из входа 640x384 пересчитывается в координаты полного кадра 2304x2592."""
        # Половина 2304x1296 → масштаб 640/2304, по высоте 360 + поля по 12 пикселей
        session = FakeSession(raw_output([(320, 192, 64, 36, CAT, 0.9)]))
        detector = YoloOnnxDetector("unused.onnx", classes=["cat"], min_confidence=0.5, session=session)
        frame = np.zeros((2592, 2304, 3), dtype=np.uint8)

        found = detector.detect(frame)

        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[0].shape, (1, 3, 384, 640))
        self.assertEqual([d.region for d in found], ["top", "bottom"])
        top, bottom = found
        self.assertEqual(top.box, (1036, 583, 1267, 712))
        self.assertEqual(bottom.box, (1036, 583 + 1296, 1267, 712 + 1296))
        self.assertEqual(top.ru_name, "кошка")

    def test_per_class_threshold(self):
        """Для птиц можно задать свой, более низкий порог."""
        session = FakeSession(raw_output([(100, 100, 20, 20, BIRD, 0.35), (400, 100, 40, 40, CAT, 0.35)]))
        detector = YoloOnnxDetector(
            "unused.onnx", classes=["cat", "bird"], min_confidence=0.5,
            class_min_confidence={"bird": 0.3}, regions="full", session=session,
        )
        found = detector.detect(np.zeros((384, 640, 3), dtype=np.uint8))
        self.assertEqual([d.class_name for d in found], ["bird"])


class HelpersTests(unittest.TestCase):
    """Проверяет вспомогательные функции детектора."""

    def test_letterbox_keeps_aspect(self):
        """Половина кадра 2304x1296 вписывается в 640x384 с полями сверху и снизу."""
        out, scale, pad = letterbox(np.zeros((1296, 2304, 3), dtype=np.uint8), (384, 640))
        self.assertEqual(out.shape, (384, 640, 3))
        self.assertAlmostEqual(scale, 640 / 2304)
        self.assertEqual(pad, (0, 12))

    def test_split_regions(self):
        """halves делит кадр по высоте, full оставляет целиком."""
        self.assertEqual(split_regions(2592, "halves"), [("top", 0, 1296), ("bottom", 1296, 2592)])
        self.assertEqual(split_regions(2592, "full"), [("full", 0, 2592)])

    def test_parse_classes(self):
        """Классы разбираются из строки, неизвестные дают ошибку."""
        self.assertEqual(parse_classes(" Cat, bird ,cat"), ("cat", "bird"))
        with self.assertRaises(ValueError):
            parse_classes("cat,unicorn")

    def test_draw_detections_does_not_modify_source(self):
        """Рамки рисуются на копии кадра."""
        frame = np.zeros((200, 300, 3), dtype=np.uint8)
        out = draw_detections(frame, [Detection("cat", 0.9, (10, 10, 100, 100), "full")])
        self.assertEqual(int(frame.sum()), 0)
        self.assertGreater(int(out.sum()), 0)


if __name__ == "__main__":
    unittest.main()
