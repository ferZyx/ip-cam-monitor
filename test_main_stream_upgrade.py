import threading
import unittest
from unittest import mock

import server


class FakeClock:
    """Управляемые часы для проверки расписания проб."""

    def __init__(self):
        """Стартует с нулевого времени."""
        self.now = 0.0

    def __call__(self):
        """Возвращает текущее «время»."""
        return self.now


def wait_probe(upgrader):
    """Дожидается завершения фонового потока пробы."""
    if upgrader._thread is not None:
        upgrader._thread.join(timeout=2)


class MainStreamUpgraderTests(unittest.TestCase):
    """Проверяет фоновую пробу возврата на RTSP main из деградированного режима."""

    def test_no_probe_before_interval(self):
        """До истечения интервала проба не запускается."""
        opener = mock.Mock(return_value=None)
        clock = FakeClock()
        up = server.MainStreamUpgrader("ip", 60, opener=opener, clock=clock)
        clock.now = 59
        self.assertIsNone(up.poll())
        wait_probe(up)
        opener.assert_not_called()

    def test_successful_probe_returns_main_stream(self):
        """Удачная проба отдаёт открытый main-поток на следующем poll()."""
        cap = mock.Mock()
        opener = mock.Mock(return_value=(cap, "frame"))
        clock = FakeClock()
        up = server.MainStreamUpgrader("ip", 60, opener=opener, clock=clock)
        clock.now = 60
        self.assertIsNone(up.poll())  # проба запущена в фоне
        wait_probe(up)
        self.assertEqual(up.poll(), (cap, "frame"))
        opener.assert_called_once_with("ip")

    def test_failed_probe_retries_after_interval(self):
        """Неудачная проба повторяется только через интервал."""
        opener = mock.Mock(return_value=None)
        clock = FakeClock()
        up = server.MainStreamUpgrader("ip", 60, opener=opener, clock=clock)
        clock.now = 60
        up.poll()
        wait_probe(up)
        clock.now = 100
        self.assertIsNone(up.poll())
        wait_probe(up)
        self.assertEqual(opener.call_count, 1)
        clock.now = 120
        up.poll()
        wait_probe(up)
        self.assertEqual(opener.call_count, 2)

    def test_zero_interval_disables_probes(self):
        """RTSP_MAIN_RETRY_SEC=0 отключает пробы."""
        opener = mock.Mock()
        up = server.MainStreamUpgrader("ip", 0, opener=opener, clock=FakeClock())
        self.assertIsNone(up.poll())
        opener.assert_not_called()

    def test_close_releases_unclaimed_stream(self):
        """Открытый, но не забранный поток освобождается при close()."""
        cap = mock.Mock()
        clock = FakeClock()
        up = server.MainStreamUpgrader(
            "ip", 1, opener=mock.Mock(return_value=(cap, "f")), clock=clock
        )
        clock.now = 1
        up.poll()
        wait_probe(up)
        up.close()
        cap.release.assert_called_once()

    def test_probe_finishing_after_close_releases_stream(self):
        """Проба, завершившаяся после close(), сама освобождает поток."""
        cap = mock.Mock()
        gate = threading.Event()

        def slow_opener(_ip):
            """Имитирует долгое открытие RTSP."""
            gate.wait(2)
            return cap, "f"

        clock = FakeClock()
        up = server.MainStreamUpgrader("ip", 1, opener=slow_opener, clock=clock)
        clock.now = 1
        up.poll()
        up.close()
        gate.set()
        wait_probe(up)
        cap.release.assert_called_once()


class RunRtspSessionTests(unittest.TestCase):
    """Проверяет переключение сессии с sub на main."""

    def test_sub_session_switches_to_main(self):
        """Сессия на sub возвращает main-поток и выставляет режим rtsp_main."""
        main_cap = mock.Mock()
        frame = mock.Mock(shape=(2592, 2304, 3))
        server.state.mode = "rtsp_sub"
        with mock.patch.object(server, "should_enable_push", return_value=False), \
                mock.patch.object(server, "rtsp_read_loop", return_value=(main_cap, frame)) as loop:
            result = server.run_rtsp_session("ip", mock.Mock())
        self.assertIs(result, main_cap)
        self.assertIsNotNone(loop.call_args.kwargs["upgrader"])
        self.assertEqual(server.state.mode, "rtsp_main")
        self.assertEqual(server.state.resolution, "2304x2592")

    def test_main_session_has_no_upgrader(self):
        """На main-потоке пробы не запускаются."""
        server.state.mode = "rtsp_main"
        with mock.patch.object(server, "should_enable_push", return_value=False), \
                mock.patch.object(server, "rtsp_read_loop", return_value=None) as loop:
            self.assertIsNone(server.run_rtsp_session("ip", mock.Mock()))
        self.assertIsNone(loop.call_args.kwargs["upgrader"])


if __name__ == "__main__":
    unittest.main()
