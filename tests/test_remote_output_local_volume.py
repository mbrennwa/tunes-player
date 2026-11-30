"""The local hardware level around a visit to a network output (#190)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from tests.fake_mpd import FakeMpdServer
from tests.test_mpd_volume import wait_for
from tunes_player.core.config import ConfigManager
from tunes_player.core.services import PlayerService
from tunes_player.core.volume import VolumeEndpoint


class _HardwareController:
    """Two local sinks with their own hardware level."""

    uses_device_volume = True

    def __init__(self) -> None:
        self.levels = {"pw:a": 0.5, "pw:b": 0.0}
        self.active = "pw:a"
        self.writes: list[float] = []
        self.write_delay_sec = 0.0

    def available(self) -> bool:
        return True

    def get_level(self) -> float:
        return self.levels[self.active]

    def set_level(self, level: float) -> None:
        time.sleep(self.write_delay_sec)
        self.levels[self.active] = level
        self.writes.append(level)

    def list_endpoints(self) -> list[VolumeEndpoint]:
        return [VolumeEndpoint(id=key, name=key, description=key) for key in self.levels]

    def get_active_endpoint_id(self) -> str:
        return self.active

    def set_active_endpoint(self, endpoint_id: str) -> None:
        self.active = endpoint_id

    def mpv_audio_device(self) -> None:
        return None

    def subscribe(self, listener: object):
        return lambda: None


class LocalVolumeAroundNetworkOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.server = FakeMpdServer()
        self.server.volume = 40
        self.addCleanup(self.server.close)
        config = ConfigManager(Path(tmp.name) / "config.json")
        config.load()
        self.device = _HardwareController()
        self.service = PlayerService(config=config, volume_controller=self.device)
        self.addCleanup(self.service.shutdown)
        remote = self.service.add_remote_output(
            "Den", self.server.host, self.server.port
        )
        assert remote is not None
        self.remote = remote

    def _visit_network(self) -> None:
        self.service.set_output_sink(self.remote.id)
        self.assertTrue(wait_for(lambda: self.service.volume_mode() == "network"))

    def _assert_state(self, volume: float, muted: bool) -> None:
        state = self.service.get_playback_state()
        self.assertEqual(state.volume_mode, "hardware")
        self.assertAlmostEqual(state.volume, volume)
        self.assertEqual(state.muted, muted)

    def _mute(self) -> None:
        self.service.toggle_mute()
        self.service.flush_pending_volume_apply()

    def test_return_reads_the_device_level_without_writing(self) -> None:
        self._visit_network()
        self.device.levels["pw:a"] = 0.3

        self.service.set_output_sink("pw:a")

        self._assert_state(0.3, False)
        self.assertEqual(self.device.writes, [])

    def test_mute_keeps_its_restore_level_on_return(self) -> None:
        for leave in (
            lambda: self.service.set_output_sink("pw:a"),
            lambda: self.service.remove_remote_output(self.remote.id),
        ):
            self._mute()
            self._visit_network()

            leave()

            self._assert_state(0.5, True)
            self._mute()
            self._assert_state(0.5, False)
            self.assertAlmostEqual(self.device.levels["pw:a"], 0.5)

    def test_unmuted_elsewhere_meanwhile_shows_the_device_level(self) -> None:
        self._mute()
        self._visit_network()
        self.device.levels["pw:a"] = 0.2

        self.service.set_output_sink("pw:a")

        self._assert_state(0.2, False)

    def test_another_sink_does_not_inherit_the_mute(self) -> None:
        self._mute()
        self._visit_network()

        self.service.set_output_sink("pw:b")

        self._assert_state(0.0, False)

    def test_a_queued_local_write_stops_at_the_switch(self) -> None:
        self.device.write_delay_sec = 0.02
        self.service.set_volume(1.0)
        self.assertTrue(wait_for(lambda: self.device.writes))

        self._visit_network()
        written = list(self.device.writes)
        time.sleep(0.3)

        self.assertEqual(self.device.writes, written)
        self.assertLess(self.device.levels["pw:a"], 1.0)
        self.assertEqual(self.server.commands_named("setvol"), [])


if __name__ == "__main__":
    unittest.main()
