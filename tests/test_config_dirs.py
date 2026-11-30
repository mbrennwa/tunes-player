"""Where a ConfigManager keeps its files."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from platformdirs import user_cache_dir, user_data_dir, user_state_dir

from tunes_player.core.config import APP_NAME, ConfigManager


class ConfigManagerDirTests(unittest.TestCase):
    def test_default_config_uses_the_user_directories(self) -> None:
        manager = ConfigManager()

        self.assertEqual(manager.data_dir, Path(user_data_dir(APP_NAME)))
        self.assertEqual(manager.state_dir, Path(user_state_dir(APP_NAME)))
        self.assertEqual(manager.cache_dir, Path(user_cache_dir(APP_NAME)))

    def test_config_elsewhere_keeps_everything_beside_it(self) -> None:
        with TemporaryDirectory() as tmp:
            manager = ConfigManager(Path(tmp) / "config.json")

            for path in (
                manager.data_dir,
                manager.database_path,
                manager.state_dir,
                manager.cache_dir,
            ):
                self.assertTrue(path.is_relative_to(tmp), path)


if __name__ == "__main__":
    unittest.main()
