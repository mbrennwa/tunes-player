"""Tests for the on-disk cover thumbnail store (#199)."""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tunes_player.core.art_thumbnails import ThumbnailStore


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


class ThumbnailStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "thumbs"

    def test_key_depends_on_uri_size_and_source_version(self) -> None:
        base = ThumbnailStore.key("uri", 200, (".jpg", 1, 10))
        self.assertEqual(base, ThumbnailStore.key("uri", 200, (".jpg", 1, 10)))
        for other in (
            ThumbnailStore.key("other", 200, (".jpg", 1, 10)),
            ThumbnailStore.key("uri", 400, (".jpg", 1, 10)),
            ThumbnailStore.key("uri", 200, (".jpg", 2, 10)),
        ):
            self.assertNotEqual(base, other)

    def test_written_entry_is_found(self) -> None:
        store = ThumbnailStore(self.directory)
        key = store.key("uri", 200)
        self.assertIsNone(store.find(key))

        path = store.write(key, b"data", ".png")

        self.assertEqual(store.find(key), path)
        self.assertEqual(path.read_bytes(), b"data")
        self.assertEqual([child.name for child in self.directory.iterdir()], [path.name])

    def test_unwritable_directory_is_not_an_error(self) -> None:
        blocker = self.directory
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_bytes(b"a file where the directory should be")
        store = ThumbnailStore(blocker)

        self.assertIsNone(store.write(store.key("uri", 200), b"data", ".jpg"))

    def test_prune_removes_least_recently_used(self) -> None:
        store = ThumbnailStore(self.directory, max_bytes=350)
        keys = [store.key(f"uri{index}", 200) for index in range(4)]
        paths = [store.write(key, b"x" * 100, ".jpg") for key in keys[:3]]
        for index, path in enumerate(paths):
            _age(path, 300 - index)
        # Reading the oldest entry makes it the most recently used one.
        self.assertIsNotNone(store.find(keys[0]))

        store.write(keys[3], b"x" * 100, ".jpg")

        self.assertIsNotNone(store.find(keys[0]))
        self.assertIsNone(store.find(keys[1]))
        self.assertIsNotNone(store.find(keys[2]))
        self.assertIsNotNone(store.find(keys[3]))

    def test_limit_counts_entries_from_earlier_runs(self) -> None:
        first = ThumbnailStore(self.directory, max_bytes=250)
        old = first.write(first.key("old", 200), b"x" * 200, ".jpg")
        _age(old, 60)
        second = ThumbnailStore(self.directory, max_bytes=250)

        second.write(second.key("new", 200), b"x" * 100, ".jpg")

        self.assertFalse(old.exists())

    def test_prune_leaves_foreign_files_and_drops_abandoned_temporaries(self) -> None:
        self.directory.mkdir(parents=True)
        foreign = self.directory / "notes.jpg"
        foreign.write_bytes(b"x" * 1000)
        abandoned = self.directory / f".{'a' * 32}.jpg.1.2.tmp"
        abandoned.write_bytes(b"x")
        _age(abandoned, 7200)
        store = ThumbnailStore(self.directory, max_bytes=50)

        store.write(store.key("uri", 200), b"x" * 100, ".jpg")

        self.assertTrue(foreign.exists())
        self.assertFalse(abandoned.exists())


if __name__ == "__main__":
    unittest.main()
