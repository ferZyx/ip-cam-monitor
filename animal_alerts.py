"""
Фоновый монитор животных: берёт последний кадр камеры, ищет животных
YOLO-детектором и ставит тревогу (фото с рамками) в общую Telegram-очередь.

Ложные срабатывания гасятся несколькими механизмами:
  1. подтверждение — животное должно найтись в confirm_hits из последних
     confirm_window проверок рядом с тем же местом (один случайный кадр и
     снежинки в ИК-подсветке, каждый раз в новом месте, тревогу не вызывают).
     Класс при подтверждении не важен: модель путает кошку с собакой между
     кадрами, поэтому подпись выбирается голосованием по всем подтверждениям.
     Тревогу запускает детекция не слабее min_confidence, а подтверждать её могут
     и более слабые детекции рядом (порог детектора) — гистерезис по уверенности;
  2. пауза между тревогами — общая для всех животных (одна кошка не даст серию
     сообщений) и отдельная для людей. Люди и животные подтверждаются раздельно,
     у людей свои, более строгие правила (GroupRules): метель и птицы похожи на людей;
  3. фильтр статичных объектов — то, что «животное» стоит на одном месте дольше
     static_after_sec (пень, шина, камень), больше тревог не вызывает;
  4. «животное», совпавшее с жёлтой рамкой камеры, — это человек: о нём сообщает
     монитор жёлтой рамки, поэтому тревога о животном не нужна. Рамка мигает, поэтому
     человеком считается и находка там, где модель только что увереннее видела человека;
  5. опциональный детектор движения — сеть не запускается на статичной сцене,
     что экономит CPU (раз в max_idle_sec проверка выполняется всё равно).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Sequence

import cv2
import numpy as np

try:
    from animal_detector import Detection, draw_detections, split_regions
    from yellow_box_alerts import FrameSnapshot, TelegramAlert, decode_jpeg
    from yellow_box_detector import detect_yellow_box_in_image
except ModuleNotFoundError:
    from stream_viewer.animal_detector import Detection, draw_detections, split_regions  # type: ignore
    from stream_viewer.yellow_box_alerts import FrameSnapshot, TelegramAlert, decode_jpeg  # type: ignore
    from stream_viewer.yellow_box_detector import detect_yellow_box_in_image  # type: ignore

REGION_RU = {"top": "верхняя камера", "bottom": "нижняя камера", "full": "кадр"}

# Классы, названию которых можно верить. Медведем, коровой и т.п. модель называет
# собак, кошек и людей, поэтому в тревоге такие находки — просто «животное».
TRUSTED_CLASSES = frozenset({"person", "bird", "cat", "dog"})
# Перекрытие с жёлтой рамкой камеры или с человеком, при котором «животное» — это он
SAME_OBJECT_IOU = 0.5
# За сколько последних проверок помнить людей для сравнения с «животными»
RECENT_CHECKS = 5


@dataclass(frozen=True)
class GroupRules:
    """Правила подтверждения группы: hits из window проверок и минимальная высота бокса.

    min_height — доля высоты области (камеры); 0 — без ограничения.
    """

    hits: int
    window: int
    min_height: float = 0.0


class MotionGate:
    """Дешёвый детектор движения по уменьшенным серым кадрам каждой области."""

    def __init__(self, min_changed_fraction: float = 0.001, pixel_threshold: int = 25, regions: str = "halves"):
        """min_changed_fraction — доля пикселей, изменившихся сильнее pixel_threshold."""
        self.min_changed_fraction = float(min_changed_fraction)
        self.pixel_threshold = int(pixel_threshold)
        self.regions = regions
        self._prev: dict[str, np.ndarray] = {}

    def has_motion(self, bgr: np.ndarray) -> bool:
        """Сравнивает кадр с предыдущим; True, если хоть в одной области есть движение."""
        moved = False
        for name, y0, y1 in split_regions(bgr.shape[0], self.regions):
            small = cv2.resize(bgr[y0:y1], (288, 162), interpolation=cv2.INTER_AREA)
            gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (3, 3), 0)
            prev = self._prev.get(name)
            self._prev[name] = gray
            if prev is None:
                moved = True
                continue
            changed = (cv2.absdiff(prev, gray) > self.pixel_threshold).mean()
            if changed >= self.min_changed_fraction:
                moved = True
        return moved


def box_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """IoU двух боксов (x1, y1, x2, y2)."""
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


class StaticObjectFilter:
    """
    Отсеивает детекции, которые долго стоят на одном месте.

    Запоминает места (боксы), где что-то находили; класс не важен — шину модель зовёт
    то птицей, то медведем. Два уровня памяти:
      - место, где находка держится дольше static_after_sec, тревог не даёт, но после
        перерыва forget_after_sec отсчёт начинается заново (кошка могла вернуться);
      - место, где находка была хотя бы в static_minutes разных минутах, — предмет сцены
        (шина, дрова): оно молчит, пока его не перестанут видеть на memory_sec.
    """

    def __init__(
        self,
        static_after_sec: float = 300.0,
        forget_after_sec: float = 600.0,
        iou_threshold: float = 0.5,
        memory_sec: float = 86400.0,
        static_minutes: int = 10,
    ):
        """Создаёт пустой фильтр с порогами по времени и перекрытию."""
        self.static_after_sec = float(static_after_sec)
        self.forget_after_sec = float(forget_after_sec)
        self.iou_threshold = float(iou_threshold)
        self.memory_sec = max(float(memory_sec), self.forget_after_sec)
        self.static_minutes = max(2, int(static_minutes))
        self._places: list[dict] = []

    def _keep(self, place: dict, now: float) -> bool:
        """Решает, помнить ли место: увиденные в одну минуту (идущее животное) забываются быстро."""
        limit = self.memory_sec if place["minutes"] > 1 else self.forget_after_sec
        return now - place["last_seen"] <= limit

    def update(self, detections: Sequence[Detection], now: float) -> list[Detection]:
        """Обновляет известные места и возвращает только нестатичные детекции."""
        self._places = [p for p in self._places if self._keep(p, now)]
        minute = int(now // 60)
        moving: list[Detection] = []
        for det in detections:
            # Место не сдвигается вслед за объектом: ушедшее животное заводит новое,
            # а прошедшая мимо шины кошка не сбивает память о шине
            place = max(self._places, key=lambda p: box_iou(p["box"], det.box), default=None)
            if place is None or box_iou(place["box"], det.box) < self.iou_threshold:
                place = {"box": det.box, "first_seen": now, "last_seen": now, "minute": minute, "minutes": 1}
                self._places.append(place)
            permanent = place["minutes"] >= self.static_minutes
            if not permanent and now - place["last_seen"] > self.forget_after_sec:
                place["first_seen"] = now
            place["last_seen"] = now
            if place["minute"] != minute:
                place["minute"] = minute
                place["minutes"] += 1
            if not permanent and now - place["first_seen"] < self.static_after_sec:
                moving.append(det)
        return moving


def boxes_near(a: Sequence[float], b: Sequence[float], factor: float = 1.5) -> bool:
    """
    Проверяет, что два бокса — вероятно, один и тот же объект в соседних проверках.

    Центры должны отстоять не дальше factor × наибольшей стороны боксов: животное за
    секунду смещается на порядок своего размера, а снежинки вспыхивают где попало.
    """
    if box_iou(a, b) > 0:
        return True
    acx, acy = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
    bcx, bcy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    size = max(a[2] - a[0], a[3] - a[1], b[2] - b[0], b[3] - b[1])
    return ((acx - bcx) ** 2 + (acy - bcy) ** 2) ** 0.5 <= factor * size


def alert_group(class_name: str) -> str:
    """Группа тревог класса: люди и животные подтверждаются и ставятся на паузу раздельно."""
    return "person" if class_name == "person" else "animal"


def public_class(class_name: str) -> str:
    """Имя класса для тревоги: ненадёжные классы COCO показываются как «животное»."""
    return class_name if class_name in TRUSTED_CLASSES else "animal"


def inside_yellow_box(det: Detection, yellow_boxes: Sequence[Sequence[float]]) -> bool:
    """True, если находка совпала с жёлтой рамкой [x, y, w, h], которой камера обводит человека."""
    return any(box_iou(det.box, (x, y, x + w, y + h)) >= SAME_OBJECT_IOU for x, y, w, h in yellow_boxes)


def format_animal_alert_text(detections: Sequence[Detection]) -> str:
    """Формирует подпись Telegram: кто найден, с какой уверенностью и на какой камере."""
    lines = [f"• {d.ru_name} {d.confidence:.2f} ({REGION_RU.get(d.region, d.region)})" for d in detections]
    names = ", ".join(dict.fromkeys(d.ru_name for d in detections))
    groups = {alert_group(d.class_name) for d in detections}
    icon = "".join(i for g, i in (("animal", "🐾"), ("person", "🚶")) if g in groups)
    return f"{icon} Обнаружено: {names}\n" + "\n".join(lines)


class AnimalFrameMonitor:
    """Фоновый поток: последний кадр → YOLO → подтверждение → Telegram-тревога."""

    def __init__(
        self,
        frame_provider: Callable[[], FrameSnapshot | None],
        alert_queue: Callable[[TelegramAlert], object],
        detector: Callable[[np.ndarray], list[Detection]],
        check_interval_sec: float = 1.0,
        confirm_hits: int = 2,
        confirm_window: int = 3,
        alert_min_interval_sec: float = 120.0,
        motion_gate: MotionGate | None = None,
        max_idle_sec: float = 15.0,
        static_filter: StaticObjectFilter | None = None,
        min_confidence: float = 0.0,
        class_min_confidence: dict[str, float] | None = None,
        class_regions: dict[str, set[str]] | None = None,
        person_rules: GroupRules | None = None,
        yellow_box_detector: Callable[[np.ndarray], dict] | None = detect_yellow_box_in_image,
        photo_quality: int = 85,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        logger: logging.Logger | None = None,
    ):
        """
        Создаёт монитор; detector — функция кадр → список Detection.

        min_confidence / class_min_confidence — порог детекции, запускающей тревогу;
        детекции слабее (но прошедшие порог детектора) только подтверждают соседей.
        class_regions — в каких областях кадра учитывать класс, например
        {"person": {"top"}}: людей на нижней камере уже обводит сама камера.
        person_rules — свои правила подтверждения людей (по умолчанию как у животных);
        yellow_box_detector — поиск жёлтой рамки камеры, None выключает эту проверку.
        """
        self._frame_provider = frame_provider
        self._alert_queue = alert_queue
        self._detector = detector
        self._check_interval_sec = max(0.1, float(check_interval_sec))
        hits = max(1, int(confirm_hits))
        animal_rules = GroupRules(hits, max(hits, int(confirm_window)))
        self._rules = {"animal": animal_rules, "person": person_rules or animal_rules}
        self._yellow_box_detector = yellow_box_detector
        self._alert_min_interval_sec = max(0.0, float(alert_min_interval_sec))
        self._motion_gate = motion_gate
        self._max_idle_sec = float(max_idle_sec)
        self._static_filter = static_filter
        self._min_confidence = float(min_confidence)
        self._class_min_confidence = dict(class_min_confidence or {})
        self._class_regions = {k: set(v) for k, v in (class_regions or {}).items()}
        self._photo_quality = int(photo_quality)
        self._clock = clock
        self._sleeper = sleeper
        self._logger = logger or logging.getLogger(__name__)
        # История последних проверок: детекции каждой проверки (пусто — ничего или пропуск)
        self._history: deque[tuple[Detection, ...]] = deque(
            maxlen=max(r.window for r in self._rules.values())
        )
        # Все находки последних проверок до отсева по областям: люди с нижней камеры
        # тревог не дают, но помогают не принять человека за животное
        self._recent: deque[tuple[Detection, ...]] = deque(maxlen=RECENT_CHECKS)
        # Время последней тревоги по группам (animal / person)
        self._last_alert_at: dict[str, float] = {}
        self._last_frame_count: int | None = None
        self._last_detect_at: float | None = None
        self.stats = {"checks": 0, "inferences": 0, "skipped_static": 0, "static_objects": 0,
                      "people_as_animals": 0, "alerts": 0}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, name: str = "animal_monitor") -> None:
        """Запускает фоновый поток мониторинга."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.run_forever, daemon=True, name=name)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Останавливает фоновый поток мониторинга."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def run_forever(self) -> None:
        """Проверяет кадры до остановки, выдерживая интервал от старта проверки."""
        while not self._stop_event.is_set():
            started_at = self._clock()
            try:
                self.run_once()
            except Exception as exc:
                self._logger.warning(f"Animal monitor error: {exc}")
            elapsed = self._clock() - started_at
            self._sleeper(max(0.0, self._check_interval_sec - elapsed))

    def _need_inference(self, image: np.ndarray, now: float) -> bool:
        """Решает, запускать ли сеть: есть движение, недавно были животные или давно не проверяли."""
        if self._motion_gate is None:
            return True
        moved = self._motion_gate.has_motion(image)
        if moved:
            return True
        # Пока объект в кадре (недавние находки), проверяем без оглядки на движение
        if any(self._history):
            return True
        return self._last_detect_at is None or now - self._last_detect_at >= self._max_idle_sec

    def _confirm(self, det: Detection) -> Detection | None:
        """
        Подтверждает детекцию по истории проверок.

        Считает проверки окна, где рядом с det был объект той же группы (животное или
        человек). Если их не меньше
        hits правил группы — возвращает det с классом, набравшим наибольшую суммарную
        уверенность рядом (кошка 0.8 + собака 0.3 → кошка), иначе None.
        """
        rules = self._rules[alert_group(det.class_name)]
        votes: dict[str, float] = {}
        hits = 0
        for past in list(self._history)[-rules.window:]:
            near = [
                p for p in past
                if alert_group(p.class_name) == alert_group(det.class_name) and boxes_near(p.box, det.box)
            ]
            if near:
                hits += 1
            for p in near:
                votes[p.class_name] = votes.get(p.class_name, 0.0) + p.confidence
        if hits < rules.hits:
            return None
        best = max(votes, key=votes.get) if votes else det.class_name
        return Detection(public_class(best), det.confidence, det.box, det.region)

    def _tall_enough(self, det: Detection, frame_height: int) -> bool:
        """Проверяет минимальную высоту бокса: ворона вдали похожа на человека, но слишком мала."""
        min_height = self._rules[alert_group(det.class_name)].min_height
        region_height = frame_height if det.region == "full" else frame_height / 2
        return det.box[3] - det.box[1] >= min_height * region_height

    def _was_person(self, det: Detection) -> bool:
        """True, если в последних проверках на месте det человек был виден увереннее животного."""
        best = {"animal": det.confidence, "person": 0.0}
        for past in self._recent:
            for p in past:
                if box_iou(p.box, det.box) >= SAME_OBJECT_IOU:
                    group = alert_group(p.class_name)
                    best[group] = max(best[group], p.confidence)
        return best["person"] > best["animal"]

    def _drop_people(self, image: np.ndarray, confirmed: list[Detection]) -> list[Detection]:
        """Убирает «животных», которые на самом деле люди: по жёлтой рамке и недавним находкам."""
        animals = [c for c in confirmed if alert_group(c.class_name) == "animal" and not self._was_person(c)]
        if animals and self._yellow_box_detector is not None:
            boxes = self._yellow_box_detector(image).get("boxes", [])
            animals = [c for c in animals if not inside_yellow_box(c, boxes)]
        kept = [c for c in confirmed if alert_group(c.class_name) == "person" or c in animals]
        self.stats["people_as_animals"] += len(confirmed) - len(kept)
        return kept

    def run_once(self) -> bool:
        """Проверяет один новый кадр; True, если тревога поставлена в очередь."""
        snapshot = self._frame_provider()
        if snapshot is None or snapshot.frame_count == self._last_frame_count:
            return False
        self._last_frame_count = snapshot.frame_count

        image = snapshot.bgr_frame if snapshot.bgr_frame is not None else decode_jpeg(snapshot.jpeg_bytes)
        if image is None:
            return False
        self.stats["checks"] += 1

        now = self._clock()
        if not self._need_inference(image, now):
            self.stats["skipped_static"] += 1
            self._history.append(())
            return False

        self._last_detect_at = now
        self.stats["inferences"] += 1
        # Рост проверяем сразу: мелкая «ворона-человек» не должна глушить тревогу о птице
        detections = [d for d in self._detector(image) if self._tall_enough(d, image.shape[0])]
        self._recent.append(tuple(detections))
        if self._class_regions:
            # Класс учитывается только в разрешённых областях (люди — только верхняя камера)
            detections = [
                d for d in detections
                if d.class_name not in self._class_regions or d.region in self._class_regions[d.class_name]
            ]
        if self._static_filter is not None and detections:
            moving = self._static_filter.update(detections, now)
            self.stats["static_objects"] += len(detections) - len(moving)
            detections = moving
        self._history.append(tuple(detections))
        if not detections:
            return False

        # Подтверждение: животное рядом с тем же местом в confirm_hits из последних
        # confirm_window проверок (текущая проверка тоже считается)
        triggers = [
            d for d in detections
            if d.confidence >= self._class_min_confidence.get(d.class_name, self._min_confidence)
        ]
        confirmed = [c for c in (self._confirm(d) for d in triggers) if c is not None]
        # Пауза действует по группе: кошка не глушит тревогу о человеке и наоборот
        confirmed = [
            c for c in confirmed
            if now - self._last_alert_at.get(alert_group(c.class_name), float("-inf")) >= self._alert_min_interval_sec
        ]
        # Поиск рамки — только перед самой отправкой, чтобы не считать его каждую секунду
        if confirmed:
            confirmed = self._drop_people(image, confirmed)
        if not confirmed:
            return False

        photo = draw_detections(image, confirmed)
        ok, encoded = cv2.imencode(".jpg", photo, [cv2.IMWRITE_JPEG_QUALITY, self._photo_quality])
        if not ok:
            return False
        alert = TelegramAlert(text=format_animal_alert_text(confirmed), photo_bytes=encoded.tobytes())
        if self._alert_queue(alert) is False:
            return False
        for c in confirmed:
            self._last_alert_at[alert_group(c.class_name)] = now
        self.stats["alerts"] += 1
        self._logger.info(f"Animal alert: {', '.join(d.class_name for d in confirmed)}")
        return True
