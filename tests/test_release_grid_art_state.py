"""Tests for which release grid tiles request covers, and when (#199)."""

from __future__ import annotations

import unittest
from collections.abc import Callable
from unittest.mock import patch

from tunes_player.core.art import local_art_uri
from tunes_player.core.models import Release, Source
from tunes_player.ui.gtk import views
from tunes_player.ui.gtk.art import ART_PRIORITY_PREFETCH, ART_PRIORITY_VISIBLE
from tunes_player.ui.gtk.release_grid import RELEASE_TILE_MAX_EDGE


class _FakeLoader:
    def __init__(self) -> None:
        self.requests: list[tuple[object, int, int]] = []
        self.pending: dict[object, Callable[[bool], None]] = {}
        self.cancelled: list[object] = []
        self.priorities: dict[object, int] = {}

    def set_picture(self, picture, art_uri, *, pixel_size, priority, on_done) -> None:
        self.requests.append((picture, pixel_size, priority))
        self.pending[picture] = on_done
        self.priorities[picture] = priority

    def set_priority(self, picture, priority) -> None:
        self.priorities[picture] = priority

    def cancel(self, picture) -> None:
        self.cancelled.append(picture)
        self.pending.pop(picture, None)

    def finish(self, loaded: bool = True) -> None:
        pending, self.pending = self.pending, {}
        for on_done in pending.values():
            on_done(loaded)


class ReleaseGridArtStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.loader = _FakeLoader()
        self.grid = views.ReleaseTileGrid(inner_width_fn=lambda: 800)
        for index in range(60):
            release_id = f"local:album:{index}"
            self.grid.append_release(
                Release(
                    id=release_id,
                    title=f"Album {index}",
                    artist_name="Artist",
                    source=Source.LOCAL,
                    art_uri=local_art_uri(release_id),
                ),
                on_activate=lambda: None,
                on_play=lambda: None,
                art_loader=self.loader,
            )
        self.grid.relayout(800)
        self.addCleanup(self.grid.cancel_art)

    def _picture(self, index: int) -> object:
        return views._find_art_picture(self.grid._cards[index])

    def _sync(self, scroll_y: float = 0.0, height: float = 400.0) -> None:
        self.grid.sync_visible_art(scroll_y, height)

    def test_visible_tiles_are_requested_first_at_one_size(self) -> None:
        self._sync()

        priorities = [priority for _picture, _size, priority in self.loader.requests]
        self.assertIn(ART_PRIORITY_PREFETCH, priorities)
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(priorities[0], ART_PRIORITY_VISIBLE)
        self.assertEqual(
            {size for _picture, size, _priority in self.loader.requests},
            {RELEASE_TILE_MAX_EDGE},
        )

    def test_pending_and_loaded_tiles_are_not_requested_again(self) -> None:
        self._sync()
        count = len(self.loader.requests)
        self._sync()
        self.loader.finish()
        self._sync()
        self.grid.relayout(700)
        self._sync()

        pictures = [picture for picture, _size, _priority in self.loader.requests]
        self.assertEqual(len(pictures), len(set(pictures)))
        self.assertGreaterEqual(len(pictures), count)

    def test_tiles_scrolled_out_of_view_are_cancelled(self) -> None:
        self._sync()
        first = self._picture(0)

        self._sync(scroll_y=2000.0)

        self.assertIn(first, self.loader.cancelled)
        self.assertNotIn(first, self.loader.pending)
        self.loader.requests.clear()
        self._sync()
        self.assertIn(first, [picture for picture, _size, _priority in self.loader.requests])

    def test_taller_viewport_requests_the_new_tiles(self) -> None:
        self._sync(height=200.0)
        count = len(self.loader.requests)

        self._sync(height=900.0)

        self.assertGreater(len(self.loader.requests), count)

    def test_failed_tile_is_retried_only_after_cooldown(self) -> None:
        with patch.object(views.time, "monotonic", return_value=1000.0) as clock:
            self._sync()
            self.loader.finish(loaded=False)
            self.loader.requests.clear()

            self._sync()
            self.assertEqual(self.loader.requests, [])

            clock.return_value += views._ART_RETRY_COOLDOWN_SEC
            self._sync()
            self.assertTrue(self.loader.requests)

    def test_retry_timer_makes_failed_tiles_loadable(self) -> None:
        self._sync()
        self.loader.finish(loaded=False)
        self.assertTrue(self.grid._art_retry_id)
        views.GLib.source_remove(self.grid._art_retry_id)
        self.loader.requests.clear()

        self.grid._retry_failed_art()
        self._sync()

        self.assertTrue(self.loader.requests)

    def test_cancel_art_drops_pending_requests_and_retry_timer(self) -> None:
        self._sync()
        failed = next(iter(self.loader.pending))
        self.loader.pending.pop(failed)(False)
        pending = set(self.loader.pending)

        self.grid.cancel_art()

        self.assertTrue(pending <= set(self.loader.cancelled))
        self.assertEqual(self.grid._art_retry_id, 0)
        self.loader.requests.clear()
        self._sync()
        self.assertIn(failed, [picture for picture, _size, _priority in self.loader.requests])

    def test_art_update_asks_again_for_local_tiles(self) -> None:
        self._sync()
        self.loader.finish()
        self.loader.requests.clear()
        release_id = "local:album:0"

        self.grid.refresh_card_art_uris({release_id: local_art_uri(release_id)})
        self._sync()

        self.assertEqual([picture for picture, _s, _p in self.loader.requests], [self._picture(0)])


if __name__ == "__main__":
    unittest.main()
