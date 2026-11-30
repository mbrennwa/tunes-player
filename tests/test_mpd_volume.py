"""Network MPD volume: the idle connection and the controller (#190)."""

from __future__ import annotations

import threading
import time
import unittest

from tests.fake_mpd import FakeMpdServer
from tunes_player.core.playback.mpd_client import (
    MpdConnectionError,
    MpdIdleConnection,
    parse_status_volume,
    probe_mpd,
)
from tunes_player.core.playback.mpd_volume import RemoteMpdVolume


def wait_for(predicate, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class StatusVolumeTests(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(parse_status_volume({"volume": "42"}), 42)
        self.assertIsNone(parse_status_volume({"volume": "-1"}))
        self.assertIsNone(parse_status_volume({}))
        self.assertIsNone(parse_status_volume({"volume": "n/a"}))


class IdleConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeMpdServer()
        self.addCleanup(self.server.close)
        self.conn = MpdIdleConnection(self.server.host, self.server.port)
        self.addCleanup(self.conn.release)
        self.conn.connect()

    def _idle_in_thread(self) -> tuple[threading.Thread, list[object]]:
        result: list[object] = []

        def run() -> None:
            try:
                result.append(self.conn.idle(("mixer",), timeout=10))
            except MpdConnectionError as exc:
                result.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        wait_for(lambda: self.server.commands_named("idle"))
        return thread, result

    def test_idle_returns_on_a_change(self) -> None:
        self.server.volume = 40
        thread, result = self._idle_in_thread()

        self.server.set_volume(30)
        thread.join(3)

        self.assertEqual(result, [["mixer"]])

    def test_wake_interrupts_and_keeps_the_connection(self) -> None:
        thread, result = self._idle_in_thread()

        self.conn.wake()
        thread.join(3)

        self.assertEqual(result, [[]])
        self.assertEqual(self.conn.command_dict("status")["volume"], "-1")

    def test_close_interrupts_promptly(self) -> None:
        thread, result = self._idle_in_thread()
        start = time.monotonic()

        self.conn.close()
        thread.join(3)

        self.assertLess(time.monotonic() - start, 1.0)
        self.assertIsInstance(result[0], MpdConnectionError)

    def test_a_lost_connection_is_not_retried(self) -> None:
        self.server.volume = 40
        self.server.drop_connections()
        wait_for(lambda: self.server.connection_count() == 0)

        with self.assertRaises(MpdConnectionError):
            self.conn.command("setvol", 10)
            self.conn.command("status")

        self.assertEqual(self.server.commands_named("setvol"), [])
        self.assertEqual(self.server.volume, 40)

    def test_stray_noidle_is_harmless(self) -> None:
        self.conn._send("noidle")
        self.assertIn("state", self.conn.command_dict("status"))

    def test_probe_reports_volume_control(self) -> None:
        self.assertEqual(
            probe_mpd(self.server.host, self.server.port)[1], False
        )
        self.server.volume = 50
        self.assertEqual(
            probe_mpd(self.server.host, self.server.port), ("0.23.12", True)
        )


class RemoteMpdVolumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeMpdServer()
        self.addCleanup(self.server.close)
        self.updates: list[tuple[bool, float | None]] = []

    def _start(
        self, *, volume: int | None = 40, before_start=None, **options
    ) -> RemoteMpdVolume:
        self.server.volume = volume
        controller = RemoteMpdVolume(
            self.server.host,
            self.server.port,
            on_update=lambda available, level, _revision: self.updates.append(
                (available, level)
            ),
            retry_delays_sec=(0.05,),
            **options,
        )
        self.addCleanup(controller.close, wait=2.0)
        if before_start is not None:
            before_start(controller)
        controller.start()
        expected = (volume is not None, None if volume is None else volume / 100)
        self.assertTrue(wait_for(lambda: expected in self.updates), self.updates)
        self._wait_idle()
        return controller

    def _wait_idle(self) -> None:
        count = len(self.server.commands_named("idle"))
        wait_for(lambda: len(self.server.commands_named("idle")) > count, 1.0)

    def test_reports_the_level_without_writing(self) -> None:
        self._start()
        self.assertEqual(self.updates, [(True, 0.4)])
        self.assertEqual(self.server.commands_named("setvol"), [])

    def test_no_mixer_is_unavailable(self) -> None:
        self._start(volume=None)
        self.assertEqual(self.updates, [(False, None)])

    def test_level_set_before_the_first_status_is_dropped(self) -> None:
        self._start(before_start=lambda c: c.set_target(0.9))
        time.sleep(0.2)
        self.assertEqual(self.server.commands_named("setvol"), [])

    def test_change_made_elsewhere_is_reported(self) -> None:
        self._start()
        self.server.set_volume(25)
        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.25)))

    def test_own_write_is_not_reported_back(self) -> None:
        controller = self._start()
        controller.set_target(0.3712)
        self.assertTrue(wait_for(lambda: self.server.volume == 37))
        time.sleep(0.2)
        self.assertEqual(self.updates, [(True, 0.4)])

    def test_rapid_changes_coalesce(self) -> None:
        controller = self._start()
        for step in range(1, 51):
            controller.set_target(step / 100)
            time.sleep(0.002)
        self.assertTrue(wait_for(lambda: self.server.volume == 50))
        self.assertLess(len(self.server.commands_named("setvol")), 20)

    def test_change_during_a_drag_is_reported_after_release(self) -> None:
        controller = self._start()
        controller.begin_gesture()
        controller.set_target(0.5)
        self.assertTrue(wait_for(lambda: self.server.volume == 50))
        self.server.set_volume(10)
        time.sleep(0.2)
        self.assertNotIn((True, 0.1), self.updates)

        controller.end_gesture()

        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.1)))
        self.assertEqual(self.server.volume, 10)

    def test_refused_write_reports_the_real_level(self) -> None:
        controller = self._start()
        self.server.reject_setvol = True
        controller.set_target(0.2)
        self.assertTrue(wait_for(lambda: self.server.commands_named("setvol")))
        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.4)))
        self.assertEqual(len(self.updates), 2)

        self.server.reject_setvol = False
        controller.set_target(0.3)
        self.assertTrue(wait_for(lambda: self.server.volume == 30))

    def test_availability_changes_at_runtime(self) -> None:
        self._start(volume=None)
        self.server.set_volume(30)
        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.3)))
        self.server.set_volume(None)
        self.assertTrue(wait_for(lambda: self.updates[-1] == (False, None)))

    def test_lost_connection_reports_and_recovers_without_writing(self) -> None:
        self._start()
        self.server.drop_connections()

        self.assertTrue(wait_for(lambda: (False, None) in self.updates))
        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.4)))
        self.assertEqual(self.server.commands_named("setvol"), [])

    def test_grabbing_again_at_once_does_not_busy_loop(self) -> None:
        controller = self._start()
        controller.begin_gesture()
        controller.end_gesture()
        controller.begin_gesture()
        time.sleep(0.1)
        before = len(self.server.commands_named("status"))

        time.sleep(0.2)

        self.assertEqual(len(self.server.commands_named("status")), before)

    def test_level_is_reported_again_after_a_drag(self) -> None:
        controller = self._start()
        controller.begin_gesture()

        controller.end_gesture()

        # The listener may have dropped an update that the drag made stale.
        self.assertTrue(wait_for(lambda: self.updates == [(True, 0.4)] * 2))

    def test_a_pending_level_is_not_replayed_after_a_disconnect(self) -> None:
        controller = self._start(min_write_interval_sec=0.5)
        controller.set_target(0.3)
        self.assertTrue(wait_for(lambda: self.server.volume == 30))
        controller.set_target(0.6)  # held back by the write interval

        self.server.drop_connections()

        self.assertTrue(wait_for(lambda: (False, None) in self.updates))
        self.assertTrue(wait_for(lambda: self.updates[-1] == (True, 0.3)))
        time.sleep(0.2)
        self.assertEqual(self.server.commands_named("setvol"), ['setvol "30"'])
        self.assertEqual(self.server.volume, 30)

    def test_refused_status_backs_off(self) -> None:
        self.server.reject_status = True
        controller = RemoteMpdVolume(
            self.server.host,
            self.server.port,
            on_update=lambda *_args: None,
            retry_delays_sec=(0.05, 10.0),
        )
        self.addCleanup(controller.close, wait=2.0)
        controller.start()

        time.sleep(0.5)

        self.assertEqual(len(self.server.commands_named("status")), 2)

    def test_close_returns_promptly_while_idle(self) -> None:
        controller = self._start()
        start = time.monotonic()
        controller.close(wait=2.0)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertFalse(controller._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
