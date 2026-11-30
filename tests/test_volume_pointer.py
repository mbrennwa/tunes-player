"""The sliders know how long the pointer is held (#194)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from tunes_player.ui.gtk import now_playing
from tunes_player.ui.gtk.now_playing import NowPlayingBar


class PointerHoldTests(unittest.TestCase):
    def test_only_press_and_release_events_change_the_hold(self) -> None:
        calls: list[str] = []
        with patch.object(now_playing.Gtk, "EventControllerLegacy") as controller:
            NowPlayingBar._attach_pointer_hold(
                MagicMock(),
                MagicMock(),
                lambda: calls.append("down"),
                lambda: calls.append("up"),
            )
        on_event = controller.return_value.connect.call_args.args[1]
        kinds = now_playing.Gdk.EventType

        for kind in (kinds.BUTTON_PRESS, kinds.MOTION_NOTIFY, kinds.BUTTON_RELEASE):
            current = controller.return_value.get_current_event.return_value
            current.get_event_type.return_value = kind
            # PyGObject passes None as the signal's event argument.
            self.assertFalse(on_event(controller.return_value, None))

        self.assertEqual(calls, ["down", "up"])


class HiddenVolumeSliderTests(unittest.TestCase):
    def _sync(self, *, volume_mode: str, dragging: bool) -> MagicMock:
        bar = MagicMock()
        bar._volume_dragging = dragging
        state = bar._service.get_playback_state.return_value
        state.current_track = None
        state.volume_mode = volume_mode
        state.volume = 0.5
        state.muted = False
        NowPlayingBar._sync_from_service(bar, "volume_changed")
        return bar

    def test_hiding_a_held_slider_ends_the_drag(self) -> None:
        bar = self._sync(volume_mode="fixed", dragging=True)

        bar._finish_volume_gesture.assert_called_once_with(notify=False)

    def test_a_visible_held_slider_keeps_the_drag(self) -> None:
        bar = self._sync(volume_mode="network", dragging=True)

        bar._finish_volume_gesture.assert_not_called()


class SeekWhileHeldTests(unittest.TestCase):
    def _bar(self, *, seeking: bool) -> MagicMock:
        bar = MagicMock()
        bar._updating_progress = False
        bar._seeking = seeking
        bar._held_seek_sec = None
        bar._pending_seek = None
        bar._playback_duration.return_value = 200.0
        bar._clamp_seek_position.side_effect = lambda position, _duration: position
        return bar

    def _move(self, bar: MagicMock, value: float) -> bool:
        return NowPlayingBar._on_progress_change_value(bar, None, None, value)

    def test_held_slider_schedules_the_seek(self) -> None:
        bar = self._bar(seeking=True)

        self.assertTrue(self._move(bar, 0.5))

        bar._apply_seek.assert_not_called()
        self.assertEqual(bar._pending_seek, 100.0)
        bar._schedule_seek_apply.assert_called_once_with()

    def test_repeated_position_is_not_sought_again(self) -> None:
        bar = self._bar(seeking=True)
        self._move(bar, 0.5)
        NowPlayingBar._apply_pending_seek(bar)

        self._move(bar, 0.5)
        NowPlayingBar._apply_pending_seek(bar)
        NowPlayingBar._end_seek_drag(bar)

        bar._apply_seek.assert_called_once_with(100.0)
        self.assertFalse(bar._seeking)

    def test_release_applies_the_last_position(self) -> None:
        bar = self._bar(seeking=True)
        self._move(bar, 0.25)
        self._move(bar, 0.5)

        NowPlayingBar._end_seek_drag(bar)

        bar._apply_seek.assert_called_once_with(100.0)

    def test_scroll_or_key_seeks_at_once(self) -> None:
        bar = self._bar(seeking=False)

        self._move(bar, 0.5)

        bar._apply_seek.assert_called_once_with(100.0)


if __name__ == "__main__":
    unittest.main()
