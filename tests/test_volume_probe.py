"""Mixer probing and lookup must not disturb the device (#194)."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from tunes_player.core.volume import VolumeReadError
from tunes_player.platform.linux import alsa_mixer, volume_ucm
from tunes_player.platform.linux.alsa_mixer import AlsaVolumeControl

_CONTROL = AlsaVolumeControl(card=7, numid=1, scontrol="Speaker", min_val=0, max_val=44)


class VerifyControlTests(unittest.TestCase):
    def _verify(self, reads: list[object]) -> tuple[bool, list[float]]:
        writes: list[float] = []
        with (
            patch.object(alsa_mixer, "_read_normalized_level", side_effect=reads),
            patch.object(
                alsa_mixer,
                "_write_normalized_level",
                side_effect=lambda _card, _control, level: writes.append(
                    round(level, 2)
                ),
            ),
        ):
            return alsa_mixer._verify_control(7, _CONTROL), writes

    def test_probe_goes_down_when_there_is_room(self) -> None:
        self.assertEqual(self._verify([0.4, 0.2]), (True, [0.2, 0.4]))

    def test_nothing_is_written_near_the_bottom(self) -> None:
        for level in (0.0, 0.09):
            self.assertEqual(self._verify([level]), (True, []))

    def test_failed_first_read_writes_nothing(self) -> None:
        self.assertEqual(self._verify([VolumeReadError("x")]), (False, []))

    def test_failed_second_read_restores_the_level(self) -> None:
        self.assertEqual(
            self._verify([0.4, VolumeReadError("x")]), (False, [0.2, 0.4])
        )


class AlsaReadErrorTests(unittest.TestCase):
    def test_amixer_failure_is_not_guessed(self) -> None:
        failure = subprocess.CalledProcessError(1, "amixer")
        with patch.object(alsa_mixer, "_run_amixer", side_effect=failure):
            with self.assertRaises(VolumeReadError):
                alsa_mixer._read_normalized_level(7, _CONTROL)

    def test_missing_control_is_not_guessed(self) -> None:
        with patch.object(
            alsa_mixer, "discover_output_volume_control_for_endpoint", return_value=None
        ):
            with self.assertRaises(VolumeReadError):
                alsa_mixer.alsa_get_level_for_endpoint("alsa:hw:7:0")


class UcmLookupTests(unittest.TestCase):
    def test_lookup_never_sets_anything(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_run(_card_id: str, *args: str) -> str:
            calls.append(args)
            return "Verb HiFi" if args[0] == "dump" else ""

        volume_ucm.clear_ucm_cache()
        self.addCleanup(volume_ucm.clear_ucm_cache)
        with (
            patch.object(volume_ucm.shutil, "which", return_value="/usr/bin/alsaucm"),
            patch.object(volume_ucm, "_run_alsaucm", side_effect=fake_run),
        ):
            volume_ucm.discover_ucm_volume_hint(7)

        self.assertTrue(calls)
        self.assertLessEqual({args[0] for args in calls}, {"dump", "list", "get"})


if __name__ == "__main__":
    unittest.main()
