import unittest

import cv2
import numpy as np

from server import CameraState, build_stream_jpeg
from yellow_box_alerts import FrameSnapshot, YellowBoxFrameMonitor, snapshot_to_jpeg


def _make_bgr(h: int = 120, w: int = 160, value: int = 90):
    """Создаёт тестовый однотонный BGR-кадр."""
    return np.full((h, w, 3), value, dtype=np.uint8)


def _decode_shape(jpeg_bytes: bytes) -> tuple[int, int]:
    """Декодирует JPEG и возвращает (высота, ширина)."""
    img = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    return img.shape[:2]


class LazyFullJpegTests(unittest.TestCase):
    """Проверяет, что полноразмерный JPEG кодируется только по запросу."""

    def test_rtsp_frame_is_stored_without_jpeg(self):
        """RTSP-кадр хранится только в BGR, JPEG появляется в get_frame()."""
        state = CameraState()
        self.assertFalse(state.has_frame())

        state.set_frame(None, bgr_frame=_make_bgr())

        self.assertTrue(state.has_frame())
        self.assertIsNone(state.frame)
        jpeg = state.get_frame()
        self.assertEqual(_decode_shape(jpeg), (120, 160))

    def test_full_jpeg_is_cached_per_frame(self):
        """Повторный запрос того же кадра не кодирует JPEG заново."""
        state = CameraState()
        state.set_frame(None, bgr_frame=_make_bgr())

        first = state.get_frame()
        self.assertIs(state.get_frame(), first)

        state.set_frame(None, bgr_frame=_make_bgr(value=200))
        self.assertIsNot(state.get_frame(), first)

    def test_dvrip_jpeg_is_returned_as_is(self):
        """Готовый JPEG из DVRIP snapshot отдаётся без перекодирования."""
        state = CameraState()
        state.set_frame(b"dvrip-jpeg")
        self.assertEqual(state.get_frame(), b"dvrip-jpeg")

    def test_stream_jpeg_works_without_full_jpeg(self):
        """MJPEG для браузера строится из BGR, даже если полного JPEG нет."""
        out = build_stream_jpeg(None, _make_bgr(), "full", 0, 0, 80)
        self.assertEqual(_decode_shape(out), (120, 160))

        state = CameraState()
        state.set_frame(None, bgr_frame=_make_bgr())
        self.assertEqual(_decode_shape(state.get_stream_jpeg("top")), (60, 160))


class SnapshotJpegTests(unittest.TestCase):
    """Проверяет кодирование JPEG для Telegram только при тревоге."""

    def test_snapshot_to_jpeg_prefers_ready_jpeg(self):
        """Готовый JPEG возвращается как есть, BGR кодируется при его отсутствии."""
        self.assertEqual(snapshot_to_jpeg(FrameSnapshot(1, b"ready", None)), b"ready")
        encoded = snapshot_to_jpeg(FrameSnapshot(1, None, _make_bgr()))
        self.assertEqual(_decode_shape(encoded), (120, 160))
        self.assertIsNone(snapshot_to_jpeg(FrameSnapshot(1, None, None)))

    def test_yellow_box_alert_encodes_bgr_only_snapshot(self):
        """Тревога по RTSP-кадру без JPEG всё равно уходит с фото."""
        enqueued = []
        monitor = YellowBoxFrameMonitor(
            frame_provider=lambda: FrameSnapshot(1, None, _make_bgr()),
            alert_queue=enqueued.append,
            detector=lambda image, min_confidence: {
                "has_yellow_box": True,
                "confidence": 0.9,
                "boxes": [],
            },
            clock=lambda: 100.0,
            sleeper=lambda seconds: None,
        )

        self.assertTrue(monitor.run_once())
        self.assertEqual(_decode_shape(enqueued[0].photo_bytes), (120, 160))


if __name__ == "__main__":
    unittest.main()
