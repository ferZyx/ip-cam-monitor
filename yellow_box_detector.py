import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np


# Рамка камеры рисуется чистым насыщенным жёлтым (OpenCV H≈30, S≈170-230, V≈225-255).
# Блёклые зелёно-жёлтые объекты сцены (стёкла на солнце, сухая трава) имеют H≈35-40,
# S≈100-115 и отсекаются уже на уровне маски.
YELLOW_LOWER = np.array([22, 115, 150], dtype=np.uint8)
YELLOW_UPPER = np.array([36, 255, 255], dtype=np.uint8)
DEFAULT_MIN_CONFIDENCE = 0.5

# Минимальная доля длины стороны, закрашенная жёлтым: рамка рисуется сплошной линией.
MIN_SIDE_COVERAGE = 0.9
# Максимальная заполненность полосы сразу внутри/снаружи линии: линия рамки тонкая.
MAX_RING_DENSITY = 0.3
# Максимальная заполненность середины рамки (внутри может быть жёлтый предмет).
MAX_INNER_DENSITY = 0.35
# Медианный оттенок и насыщенность пикселей линии для чистого жёлтого цвета.
MIN_LINE_HUE = 25
MAX_LINE_HUE = 34
MIN_LINE_SATURATION = 140
# Минимальный размер короткой стороны рамки в пикселях кадра.
MIN_BOX_SIDE = 12
# Минимальная высота рамки на 640-кадре. Камера обводит людей: у реальных рамок высота
# от 55 px, а освещённые солнцем доски крыльца дают «рамки» 13-14 px.
MIN_BOX_HEIGHT = 35
# Детектор откалиброван под кадр шириной 640 px (толщина линии рамки 1-2 px).
# Более крупные кадры уменьшаются до этой ширины, координаты возвращаются в исходном масштабе.
WORKING_WIDTH = 640
# Допустимые пропорции рамки (ширина / высота).
MIN_ASPECT_RATIO = 0.15
MAX_ASPECT_RATIO = 6.0


def load_image(image_path):
    """Загружает изображение с диска и возвращает ошибку для плохого файла."""
    path = Path(image_path)
    if not path.exists():
        raise FileNotFoundError(f"Файл не найден: {path}")

    image = cv2.imread(str(path))
    if image is None:
        raise ValueError(f"Не удалось прочитать изображение: {path}")
    return image


def build_yellow_mask(image):
    """Строит бинарную маску пикселей чистого насыщенного жёлтого цвета."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, YELLOW_LOWER, YELLOW_UPPER)

    # Закрываем разрывы в 1-2 пикселя, которые даёт JPEG-сжатие тонкой линии.
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)


def count_mask_ratio(mask):
    """Возвращает долю ненулевых пикселей в маске."""
    if mask.size == 0:
        return 0.0
    return float(cv2.countNonZero(mask)) / float(mask.size)


def line_coverage(band, axis):
    """Считает долю длины стороны, где в полосе есть хотя бы один жёлтый пиксель.

    axis=0 — горизонтальная сторона (проверяем столбцы),
    axis=1 — вертикальная сторона (проверяем строки).
    """
    if band.size == 0:
        return 0.0
    filled = np.any(band > 0, axis=axis)
    return float(np.count_nonzero(filled)) / float(filled.size)


def side_bands(mask_roi, band):
    """Возвращает полосы толщиной band вдоль четырёх сторон прямоугольника."""
    height, width = mask_roi.shape[:2]
    return {
        "top": (mask_roi[:band, :], 0),
        "bottom": (mask_roi[height - band :, :], 0),
        "left": (mask_roi[:, :band], 1),
        "right": (mask_roi[:, width - band :], 1),
    }


def inner_ring_densities(mask_roi, band):
    """Считает заполненность полос сразу внутри каждой стороны рамки.

    У настоящей рамки линия тонкая, поэтому за ней сразу начинается фон.
    У сплошного жёлтого пятна эти полосы тоже жёлтые.
    """
    height, width = mask_roi.shape[:2]
    inner_top, inner_bottom = band, height - band
    inner_left, inner_right = band, width - band
    depth = band
    return [
        count_mask_ratio(mask_roi[inner_top : inner_top + depth, inner_left:inner_right]),
        count_mask_ratio(
            mask_roi[inner_bottom - depth : inner_bottom, inner_left:inner_right]
        ),
        count_mask_ratio(mask_roi[inner_top:inner_bottom, inner_left : inner_left + depth]),
        count_mask_ratio(
            mask_roi[inner_top:inner_bottom, inner_right - depth : inner_right]
        ),
    ]


def outer_ring_densities(mask, rect, band):
    """Считает заполненность полос сразу снаружи каждой стороны рамки.

    Отсекает толстые жёлтые обводки и края жёлтых пятен: у них внутренний
    край похож на тонкую рамку, но снаружи тоже жёлтое. Часть полосы,
    выходящая за кадр, просто не учитывается.
    """
    x, y, width, height = rect
    image_height, image_width = mask.shape[:2]
    # Явно обрезаем координаты: отрицательные индексы numpy взяли бы пиксели с другого края.
    top, bottom = max(0, y - band), min(image_height, y + height + band)
    left, right = max(0, x - band), min(image_width, x + width + band)
    return [
        count_mask_ratio(mask[top:y, x : x + width]),
        count_mask_ratio(mask[y + height : bottom, x : x + width]),
        count_mask_ratio(mask[y : y + height, left:x]),
        count_mask_ratio(mask[y : y + height, x + width : right]),
    ]


def line_color_ok(hsv_roi, line_mask):
    """Проверяет, что пиксели линии — именно чистый жёлтый, а не блёклый оттенок."""
    pixels = hsv_roi[line_mask > 0]
    if pixels.size == 0:
        return False, 0.0
    hue = float(np.median(pixels[:, 0]))
    saturation = float(np.median(pixels[:, 1]))
    if not (MIN_LINE_HUE <= hue <= MAX_LINE_HUE):
        return False, 0.0
    if saturation < MIN_LINE_SATURATION:
        return False, 0.0
    # Чем насыщеннее линия, тем выше уверенность (насыщение 140 → 0, 200+ → 1).
    return True, min(max((saturation - MIN_LINE_SATURATION) / 60.0, 0.0), 1.0)


def score_rectangle_candidate(mask, hsv, rect):
    """Оценивает, является ли прямоугольник рамкой из четырёх ровных жёлтых линий.

    Возвращает уверенность 0..1; 0 — кандидат не прошёл одну из жёстких проверок.
    """
    x, y, width, height = rect
    image_height, image_width = mask.shape[:2]
    if x < 0 or y < 0 or x + width > image_width or y + height > image_height:
        return 0.0
    if min(width, height) < MIN_BOX_SIDE or height < MIN_BOX_HEIGHT:
        return 0.0
    if width * height > image_width * image_height * 0.5:
        return 0.0

    aspect_ratio = width / float(height)
    if aspect_ratio < MIN_ASPECT_RATIO or aspect_ratio > MAX_ASPECT_RATIO:
        return 0.0

    mask_roi = mask[y : y + height, x : x + width]
    # Толщина полосы, в которой ищем линию стороны: 3 px на 640-кадре,
    # чуть больше для крупных рамок и кадров высокого разрешения.
    band = max(3, int(round(min(width, height) * 0.06)))
    if min(width, height) <= band * 4:
        return 0.0

    # 1. Каждая из четырёх сторон должна быть почти сплошной прямой линией.
    # Тонкая полоса не даст высокое покрытие для кривой, наклонной или рваной линии.
    coverages = [
        line_coverage(strip, axis) for strip, axis in side_bands(mask_roi, band).values()
    ]
    if min(coverages) < MIN_SIDE_COVERAGE:
        return 0.0

    # Маска только пикселей линии — для проверки её цвета.
    line_mask = np.zeros_like(mask_roi)
    line_mask[:band, :] = mask_roi[:band, :]
    line_mask[-band:, :] = mask_roi[-band:, :]
    line_mask[:, :band] = mask_roi[:, :band]
    line_mask[:, -band:] = mask_roi[:, -band:]

    # 2. Линия тонкая: по обе стороны от неё — фон. Жёлтый предмет у человека
    # (пакет, куртка) может касаться линии изнутри или снаружи, поэтому
    # с каждой стороны линии достаточно двух чистых полос из четырёх.
    inner_rings = sorted(inner_ring_densities(mask_roi, band))
    outer_rings = sorted(outer_ring_densities(mask, rect, band))
    if inner_rings[1] > MAX_RING_DENSITY or outer_rings[1] > MAX_RING_DENSITY:
        return 0.0

    # 3. Середина рамки не залита жёлтым (это отсекает сплошные жёлтые объекты).
    inner = mask_roi[band * 2 : height - band * 2, band * 2 : width - band * 2]
    inner_density = count_mask_ratio(inner)
    if inner_density > MAX_INNER_DENSITY:
        return 0.0

    # 4. Цвет линии — чистый насыщенный жёлтый, как у оверлея камеры.
    hsv_roi = hsv[y : y + height, x : x + width]
    color_ok, color_score = line_color_ok(hsv_roi, line_mask)
    if not color_ok:
        return 0.0

    coverage_score = (min(coverages) - MIN_SIDE_COVERAGE) / (1.0 - MIN_SIDE_COVERAGE)
    hollow_score = 1.0 - min(inner_density / MAX_INNER_DENSITY, 1.0)
    return 0.5 + 0.25 * coverage_score + 0.15 * hollow_score + 0.1 * color_score


def candidate_rects(mask):
    """Возвращает прямоугольники-кандидаты из внешних контуров и «дыр» маски.

    Внутренний контур (дыра) нужен, когда рамка слилась с жёлтым предметом
    снаружи: тогда внешний bounding box шире рамки, а дыра совпадает с её внутренностью.
    """
    contours, _ = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    rects = set()
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        if min(width, height) < MIN_BOX_SIDE // 2:
            continue
        # Подстраиваем границы на пару пикселей: у дыры bbox лежит внутри линии.
        for grow in (0, 1, 2, 3):
            rects.add((x - grow, y - grow, width + grow * 2, height + grow * 2))
    return rects


def boxes_overlap(first, second):
    """Считает IoU двух прямоугольников [x, y, w, h]."""
    ax, ay, aw, ah = first
    bx, by, bw, bh = second
    left, top = max(ax, bx), max(ay, by)
    right, bottom = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if right <= left or bottom <= top:
        return 0.0
    intersection = (right - left) * (bottom - top)
    return intersection / float(aw * ah + bw * bh - intersection)


def find_yellow_box_candidates(mask, hsv, min_confidence=DEFAULT_MIN_CONFIDENCE):
    """Ищет жёлтые прямоугольные рамки в маске и убирает дубли одной рамки."""
    scored = []
    for rect in candidate_rects(mask):
        confidence = score_rectangle_candidate(mask, hsv, rect)
        if confidence >= min_confidence:
            scored.append((confidence, rect))

    # Один и тот же контур даёт несколько близких кандидатов — оставляем лучший.
    scored.sort(key=lambda item: item[0], reverse=True)
    candidates = []
    for confidence, rect in scored:
        if any(boxes_overlap(rect, item["box"]) > 0.5 for item in candidates):
            continue
        candidates.append(
            {
                "box": [int(value) for value in rect],
                "confidence": round(float(confidence), 3),
            }
        )
    return candidates


def make_result(candidates):
    """Формирует стабильный результат для API и CLI."""
    confidence = candidates[0]["confidence"] if candidates else 0.0
    return {
        "has_yellow_box": bool(candidates),
        "confidence": confidence,
        "boxes": [candidate["box"] for candidate in candidates],
    }


def to_working_scale(image):
    """Уменьшает кадр до рабочей ширины и возвращает коэффициент обратного масштаба."""
    height, width = image.shape[:2]
    if width <= WORKING_WIDTH:
        return image, 1.0
    scale = WORKING_WIDTH / float(width)
    size = (WORKING_WIDTH, max(1, int(round(height * scale))))
    return cv2.resize(image, size, interpolation=cv2.INTER_AREA), 1.0 / scale


def run_detection(image, min_confidence):
    """Общий pipeline детекции для изображения из файла и из памяти."""
    # Пороги толщины линии и полос заданы в пикселях 640-кадра, поэтому
    # кадр полного разрешения (2304x2592) сначала приводим к этой ширине.
    working, back_scale = to_working_scale(image)
    mask = build_yellow_mask(working)
    hsv = cv2.cvtColor(working, cv2.COLOR_BGR2HSV)
    candidates = find_yellow_box_candidates(mask, hsv, min_confidence=min_confidence)
    if back_scale != 1.0:
        for candidate in candidates:
            candidate["box"] = [int(round(value * back_scale)) for value in candidate["box"]]
    return make_result(candidates)


def detect_yellow_box(image_path, min_confidence=DEFAULT_MIN_CONFIDENCE):
    """Проверяет, есть ли на изображении жёлтая прямоугольная рамка."""
    try:
        image = load_image(image_path)
    except (OSError, ValueError) as exc:
        return {
            "has_yellow_box": False,
            "confidence": 0.0,
            "boxes": [],
            "error": str(exc),
        }

    return run_detection(image, min_confidence)


def detect_yellow_box_in_image(image, min_confidence=DEFAULT_MIN_CONFIDENCE):
    """Проверяет BGR-изображение из памяти без записи кадра на диск."""
    if image is None or getattr(image, "size", 0) == 0:
        return {
            "has_yellow_box": False,
            "confidence": 0.0,
            "boxes": [],
            "error": "Пустое изображение",
        }

    return run_detection(image, min_confidence)


def parse_args(argv):
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description="Определяет, есть ли на изображении жёлтая рамка камеры.",
    )
    parser.add_argument("image_path", help="Путь к JPG/PNG/другому изображению")
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=DEFAULT_MIN_CONFIDENCE,
        help="Минимальная уверенность для положительного результата",
    )
    return parser.parse_args(argv)


def main(argv=None):
    """Запускает CLI-режим детектора жёлтой рамки."""
    args = parse_args(argv)
    result = detect_yellow_box(
        args.image_path,
        min_confidence=args.min_confidence,
    )
    print(json.dumps(result, ensure_ascii=False))
    return 2 if "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
