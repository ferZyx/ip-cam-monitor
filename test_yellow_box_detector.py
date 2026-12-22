import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from yellow_box_detector import detect_yellow_box, detect_yellow_box_in_image


# Цвет оверлея камеры в BGR (чистый жёлтый, HSV H≈30, S≈220).
CAMERA_YELLOW = (30, 230, 245)
# Блёклый зелёно-жёлтый оттенок стекла на солнце из ложного срабатывания (H≈38, S≈110).
DULL_YELLOW = (130, 200, 180)


def make_scene(width=320, height=240):
    """Создает простую тестовую сцену без желтой рамки."""
    image = np.full((height, width, 3), (80, 120, 90), dtype=np.uint8)
    cv2.line(image, (0, height // 2), (width, height // 2), (140, 140, 140), 2)
    return image


def write_image(directory, image):
    """Сохраняет тестовое изображение во временную папку."""
    path = Path(directory) / "scene.jpg"
    self_check = cv2.imwrite(str(path), image)
    if not self_check:
        raise RuntimeError("Не удалось записать тестовое изображение")
    return path


def jpeg_roundtrip(image, quality=80):
    """Пропускает кадр через JPEG, как это делает камера и Telegram."""
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError("Не удалось закодировать JPEG")
    return cv2.imdecode(encoded, cv2.IMREAD_COLOR)


def draw_camera_box(image, top_left=(120, 60), bottom_right=(160, 170), thickness=2):
    """Рисует тонкую жёлтую рамку, как камера обводит человека."""
    cv2.rectangle(image, top_left, bottom_right, CAMERA_YELLOW, thickness)
    return image


class YellowBoxDetectorTests(unittest.TestCase):
    """Проверяет распознавание желтой прямоугольной рамки."""

    def test_detects_yellow_outline_rectangle(self):
        """Находит желтую рамку на изображении."""
        with tempfile.TemporaryDirectory() as directory:
            image = make_scene()
            cv2.rectangle(image, (85, 45), (180, 190), (0, 255, 255), 5)

            result = detect_yellow_box(write_image(directory, image))

        self.assertTrue(result["has_yellow_box"])
        self.assertGreater(result["confidence"], 0.5)
        self.assertGreaterEqual(len(result["boxes"]), 1)

    def test_detects_yellow_outline_rectangle_from_memory(self):
        """Находит жёлтую рамку без записи изображения на диск."""
        image = make_scene()
        cv2.rectangle(image, (85, 45), (180, 190), (0, 255, 255), 5)

        result = detect_yellow_box_in_image(image)

        self.assertTrue(result["has_yellow_box"])
        self.assertGreater(result["confidence"], 0.5)

    def test_detects_thin_camera_box_after_jpeg(self):
        """Находит тонкую рамку камеры после JPEG-сжатия и даёт верные координаты."""
        image = jpeg_roundtrip(draw_camera_box(make_scene()))

        result = detect_yellow_box_in_image(image)

        self.assertTrue(result["has_yellow_box"])
        self.assertEqual(len(result["boxes"]), 1)
        x, y, width, height = result["boxes"][0]
        self.assertLessEqual(abs(x - 119), 3)
        self.assertLessEqual(abs(y - 59), 3)
        self.assertLessEqual(abs(width - 43), 4)
        self.assertLessEqual(abs(height - 113), 4)

    def test_detects_box_with_yellow_object_inside(self):
        """Находит рамку, если человек внутри держит жёлтый пакет у края рамки."""
        image = draw_camera_box(make_scene())
        cv2.rectangle(image, (122, 130), (134, 168), CAMERA_YELLOW, -1)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertTrue(result["has_yellow_box"])

    def test_detects_box_touching_yellow_object_outside(self):
        """Находит рамку, даже если к ней снаружи примыкает жёлтый предмет."""
        image = draw_camera_box(make_scene())
        cv2.rectangle(image, (150, 171), (200, 200), CAMERA_YELLOW, -1)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertTrue(result["has_yellow_box"])

    def test_rejects_image_without_yellow_pixels(self):
        """Не находит рамку на изображении без желтого цвета."""
        with tempfile.TemporaryDirectory() as directory:
            result = detect_yellow_box(write_image(directory, make_scene()))

        self.assertFalse(result["has_yellow_box"])
        self.assertEqual(result["boxes"], [])

    def test_rejects_solid_yellow_object(self):
        """Не принимает сплошной желтый объект за рамку."""
        with tempfile.TemporaryDirectory() as directory:
            image = make_scene()
            cv2.rectangle(image, (80, 50), (180, 190), (0, 255, 255), -1)

            result = detect_yellow_box(write_image(directory, image))

        self.assertFalse(result["has_yellow_box"])
        self.assertEqual(result["boxes"], [])

    def test_rejects_dull_yellow_window_grid(self):
        """Не принимает блёклое жёлто-зелёное окно с переплётом за рамку камеры."""
        image = make_scene()
        cv2.rectangle(image, (60, 60), (110, 120), DULL_YELLOW, -1)
        cv2.line(image, (85, 60), (85, 120), (40, 110, 40), 3)
        cv2.line(image, (60, 90), (110, 90), (40, 110, 40), 3)
        cv2.rectangle(image, (130, 60), (170, 110), DULL_YELLOW, 2)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])

    def test_rejects_small_sunlit_square(self):
        """Не принимает мелкий жёлтый квадрат (доски крыльца на солнце), но берёт рамку от 35 px."""
        small = draw_camera_box(make_scene(640, 720), (60, 440), (80, 465))
        person = draw_camera_box(make_scene(640, 720), (60, 440), (80, 490))

        self.assertFalse(detect_yellow_box_in_image(small)["has_yellow_box"])
        self.assertTrue(detect_yellow_box_in_image(person)["has_yellow_box"])

    def test_rejects_rectangle_with_missing_side(self):
        """Не принимает фигуру, у которой нет одной из четырёх сторон."""
        image = make_scene()
        cv2.line(image, (120, 60), (160, 60), CAMERA_YELLOW, 2)
        cv2.line(image, (120, 60), (120, 170), CAMERA_YELLOW, 2)
        cv2.line(image, (160, 60), (160, 170), CAMERA_YELLOW, 2)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])

    def test_rejects_ellipse_outline(self):
        """Не принимает кривой жёлтый контур без ровных линий."""
        image = make_scene()
        cv2.ellipse(image, (140, 115), (25, 55), 0, 0, 360, CAMERA_YELLOW, 2)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])

    def test_rejects_tilted_quadrilateral(self):
        """Не принимает заметно наклонённый четырёхугольник: рамки камеры всегда прямые."""
        image = make_scene()
        points = cv2.boxPoints(((140, 115), (45, 110), 20)).astype(np.int32)
        cv2.polylines(image, [points], True, CAMERA_YELLOW, 2)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])

    def test_rejects_thick_yellow_band_frame(self):
        """Не принимает толстую жёлтую обводку: у рамки камеры линия тонкая."""
        image = make_scene()
        cv2.rectangle(image, (100, 50), (180, 190), CAMERA_YELLOW, 14)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])

    def test_rejects_scattered_yellow_noise(self):
        """Не находит рамку в россыпи жёлтых пятен (сухая трава на солнце)."""
        rng = np.random.default_rng(7)
        image = make_scene()
        for _ in range(120):
            x, y = int(rng.integers(0, 310)), int(rng.integers(0, 230))
            cv2.circle(image, (x, y), int(rng.integers(1, 5)), CAMERA_YELLOW, -1)

        result = detect_yellow_box_in_image(jpeg_roundtrip(image))

        self.assertFalse(result["has_yellow_box"])


if __name__ == "__main__":
    unittest.main()
